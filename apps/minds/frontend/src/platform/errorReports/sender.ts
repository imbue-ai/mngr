// Sending one failure to Sentry. The SDK is given nothing that watches the
// page. It is handed an event built here, and what it then hands its
// transport passes a gate: only a report that was asked about a moment before
// gets through, cut to the parts `event.ts` lists. So the page sends Sentry
// nothing until a failure is handed over here to be sent, and nothing the SDK
// adds on its own account leaves.

import {
  BrowserClient,
  Scope,
  defaultStackParser,
  eventFiltersIntegration,
  makeFetchTransport,
} from "@sentry/browser";
import type {
  ErrorEvent as SentryErrorEvent,
  Event as SentryEvent,
} from "@sentry/browser";
import { isJsonObject } from "../result";
import { buildEvent, failureEvent, sendableEvent } from "./event";
import type { ReportProject } from "./platform";
import type { SendFailure, WouldReport } from "./reporter";

/** How long a send waits on Sentry before it is given up. */
export const SEND_TIMEOUT_MS = 10_000;

export const EVENT_ITEM_TYPE = "event";

export type Transport = ReturnType<typeof makeFetchTransport>;
export type Envelope = Parameters<Transport["send"]>[0];
/** An envelope as a gate reads one: its header, and its items, each a
 * header and what it carries. */
export type EnvelopeParts = readonly [
  Readonly<Record<string, unknown>>,
  readonly (readonly [Readonly<Record<string, unknown>>, unknown])[],
];

export interface SenderDeps {
  /** The page's own origin. A failure whose innermost frame is a script of
   * another origin is some other script's, and is not sent. */
  readonly origin: string;
  readonly userAgent: string;
  /** How a request reaches Sentry: the page's own `fetch` when left out. */
  readonly fetch?: typeof fetch;
  /** Changes an event's frames into what the page's source maps say of
   * them. A report whose frames could not be resolved keeps them as the
   * browser gave them. */
  readonly resolveFrames?: (event: SentryEvent) => Promise<void>;
}

export interface FailureSender {
  readonly send: SendFailure;
  /** Whether the SDK's filters keep a failure: they drop one whose
   * innermost frame is another origin's script, and one a browser raises
   * with nothing wrong. */
  readonly wouldReport: WouldReport;
}

/** A failure in the SDK's hands: one to be sent if it may still leave, or
 * one handed over only to learn whether the SDK's filters keep it. */
type UnderWay =
  | {
      readonly kind: "REPORT";
      readonly isStillAllowed: () => Promise<boolean>;
    }
  | { readonly kind: "TRIAL"; readonly kept: () => void };

function escaped(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

export function newEventId(): string {
  return crypto.randomUUID().replaceAll("-", "");
}

/** The header an envelope leaves with, in place of `header`, the one the
 * SDK wrote: nothing else the SDK puts in its own leaves the page. */
export function leavingHeader(
  header: Readonly<Record<string, unknown>>,
  eventId: string,
): Readonly<Record<string, unknown>> {
  const sdk = isJsonObject(header.sdk) ? header.sdk : {};
  return {
    event_id: eventId,
    sent_at: header.sent_at,
    sdk: { name: sdk.name, version: sdk.version },
  };
}

/** `pageFetch`, the page's own `fetch` when left out, as a report travels on
 * it: the request says nothing of the page it comes from, whose address
 * names the account, and carries no cookie, whatever the SDK asks for. */
export function reportFetch(
  pageFetch: typeof fetch = (input, init) => fetch(input, init),
): typeof fetch {
  return (input, init) =>
    pageFetch(input, {
      ...init,
      referrerPolicy: "no-referrer",
      credentials: "omit",
    });
}

/** `envelope` as it may leave: null unless it carries one event and nothing
 * else, and that event is one of `approvedEventIds`. The id is spent. */
function approvedReport(
  envelope: Envelope,
  approvedEventIds: Set<string>,
): Envelope | null {
  const [header, items] = envelope as unknown as EnvelopeParts;
  if (items.length !== 1) return null;
  const [itemHeader, carried] = items[0];
  if (itemHeader.type !== EVENT_ITEM_TYPE || !isJsonObject(carried))
    return null;
  const event = carried as SentryEvent;
  if (
    typeof event.event_id !== "string" ||
    !approvedEventIds.delete(event.event_id)
  )
    return null;
  const report: EnvelopeParts = [
    leavingHeader(header, event.event_id),
    [[{ type: EVENT_ITEM_TYPE }, sendableEvent(event)]],
  ];
  return report as unknown as Envelope;
}

/** `inner`, with a gate before it: the last thing between the SDK and the
 * network. It lets through an event whose id is among `approvedEventIds`,
 * once, cut to what a report may hold, and answers everything else the SDK
 * hands it as sent without sending it. The SDK hands its transport things
 * that never pass `beforeSend`, so the cut cannot be made there. */
export function gatedTransport(
  inner: Transport,
  approvedEventIds: Set<string>,
): Transport {
  return {
    send(envelope) {
      const report = approvedReport(envelope, approvedEventIds);
      return report === null ? Promise.resolve({}) : inner.send(report);
    },
    flush: (timeout) => inner.flush(timeout),
  };
}

export function createSender(deps: SenderDeps): FailureSender {
  // One client for each project, release and tier a report was sent to.
  const clients = new Map<string, BrowserClient>();
  const ownScripts = new RegExp(`^${escaped(deps.origin)}/`);
  const send = reportFetch(deps.fetch);
  // Each failure the SDK has in hand, by its event's id.
  const underWay = new Map<string, UnderWay>();
  const approvedEventIds = new Set<string>();

  /** The SDK's last step before it hands an event to its transport, which
   * only an event its filters kept reaches. */
  async function readyToLeave(
    prepared: SentryEvent,
  ): Promise<SentryErrorEvent | null> {
    const eventId = prepared.event_id ?? "";
    const handed = underWay.get(eventId);
    if (handed === undefined) return null;
    if (handed.kind === "TRIAL") {
      handed.kept();
      return null;
    }
    const { isStillAllowed } = handed;
    try {
      await deps.resolveFrames?.(prepared);
    } catch {
      // The frames stay as the browser gave them.
    }
    try {
      // Asked last: nothing waits between a yes and the request.
      if (!(await isStillAllowed())) return null;
    } catch {
      return null;
    }
    approvedEventIds.add(eventId);
    return { ...prepared, type: undefined };
  }

  function clientFor(project: ReportProject): BrowserClient {
    const key = [project.dsn, project.environment, project.release].join("\n");
    let client = clients.get(key);
    if (client === undefined) {
      client = new BrowserClient({
        dsn: project.dsn,
        environment: project.environment,
        release: project.release,
        // The filter drops what a browser raises with nothing wrong, and a
        // failure of a script that is not the page's own.
        integrations: [eventFiltersIntegration()],
        allowUrls: [ownScripts],
        stackParser: defaultStackParser,
        transport: (options) =>
          gatedTransport(makeFetchTransport(options, send), approvedEventIds),
        sendDefaultPii: false,
        sendClientReports: false,
        beforeSend: readyToLeave,
      });
      client.init();
      clients.set(key, client);
    }
    return client;
  }

  /** Hand `event` to the SDK's client for `project`, and settle once the
   * client is done with it. */
  async function handOver(
    project: ReportProject,
    event: SentryEvent,
    handed: UnderWay,
  ): Promise<void> {
    const eventId = newEventId();
    underWay.set(eventId, handed);
    try {
      const client = clientFor(project);
      client.captureEvent(
        { ...event, event_id: eventId },
        {},
        // A scope of its own, so that nothing set on the page's scopes by
        // anything else is added to a report.
        new Scope(),
      );
      await client.flush(SEND_TIMEOUT_MS);
    } catch {
      // A report that could not be sent is lost, and nothing else changes.
    } finally {
      underWay.delete(eventId);
      approvedEventIds.delete(eventId);
    }
  }

  return {
    send: (failure, destination, isStillAllowed) =>
      handOver(
        destination,
        buildEvent(failure, destination, {
          parseStack: defaultStackParser,
          userAgent: deps.userAgent,
        }),
        { kind: "REPORT", isStillAllowed },
      ),

    async wouldReport(failure, project) {
      let isKept = false;
      await handOver(project, failureEvent(failure, defaultStackParser), {
        kind: "TRIAL",
        kept: () => {
          isKept = true;
        },
      });
      return isKept;
    },
  };
}
