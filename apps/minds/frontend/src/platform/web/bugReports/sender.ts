// Sending one bug report to Sentry from the page. It travels as a report of
// a failure does (`errorReports/sender.ts`): through the SDK's client, which
// is given nothing that watches the page, and past a gate before its
// transport that lets through the report this code built, cut to the parts
// `event.ts` lists, and nothing the SDK adds on its own account.
//
// Unlike a report of a failure, a bug report is sent because someone asked
// for it to be, so nothing is asked about the choice on automatic reports,
// and whoever asked is told how the send ended.

import {
  BrowserClient,
  Scope,
  defaultStackParser,
  makeFetchTransport,
} from "@sentry/browser";
import type { Event as SentryEvent } from "@sentry/browser";
import type { ReportDestination } from "../../errorReports/platform";
import {
  EVENT_ITEM_TYPE,
  leavingHeader,
  newEventId,
  reportFetch,
} from "../../errorReports/sender";
import type {
  Envelope,
  EnvelopeParts,
  Transport,
} from "../../errorReports/sender";
import { browserSchedule } from "../../lifecycle/operation";
import type { Schedule } from "../../lifecycle/operation";
import { isJsonObject } from "../../result";
import {
  BUG_REPORT_ATTACHMENT_NAMES,
  bugReportAttachments,
  buildBugReportEvent,
  sendableBugReport,
} from "./event";
import type { FiledBugReport } from "./event";

const ATTACHMENT_ITEM_TYPE = "attachment";
const TEXT_CONTENT_TYPE = "text/plain";
// How deep the SDK keeps what an event's `extra` holds before it replaces
// the rest with a placeholder: deeper than the report's document goes.
const DOCUMENT_DEPTH = 8;
/** What stands for the status of a request no answer came to. */
const NO_ANSWER = 0;

/** How long a send waits for Sentry's answer. Someone is waiting on it, and
 * a report travels with its files, so it is given longer than a report of a
 * failure is. */
export const BUG_REPORT_SEND_TIMEOUT_MS = 30_000;

/** How a send ended. */
export type BugReportSendOutcome =
  /** Sentry took the report, which is found by `eventId`. */
  | { readonly kind: "SENT"; readonly eventId: string }
  /** Sentry answered, and did not take the report. */
  | { readonly kind: "REFUSED"; readonly status: number }
  /** The request failed with no answer: no connection, or something between
   * the page and Sentry stopped it. */
  | { readonly kind: "NOT_REACHED" }
  /** No answer came in the time a send is given. The report may still
   * arrive. */
  | { readonly kind: "TIMED_OUT" };

/** Called with the status Sentry answered a report with, or with
 * `NO_ANSWER`. */
type AnswerListener = (status: number) => void;

/** Sends one bug report to where `destination` says. It never rejects. */
export type SendBugReport = (
  report: FiledBugReport,
  destination: ReportDestination,
) => Promise<BugReportSendOutcome>;

export interface BugReportSenderDeps {
  readonly userAgent: string;
  /** How a request reaches Sentry: the page's own `fetch` when left out. */
  readonly fetch?: typeof fetch;
  /** What the wait for Sentry's answer runs on. */
  readonly schedule?: Schedule;
}

/** A file as it may leave beside a bug report, or null for anything else:
 * one a report attaches, under a header written here in place of the SDK's. */
function leavingAttachment(
  item: EnvelopeParts[1][number],
): EnvelopeParts[1][number] | null {
  const [itemHeader, carried] = item;
  const { filename } = itemHeader;
  if (
    itemHeader.type !== ATTACHMENT_ITEM_TYPE ||
    typeof filename !== "string" ||
    !BUG_REPORT_ATTACHMENT_NAMES.has(filename) ||
    !(carried instanceof Uint8Array)
  )
    return null;
  return [
    {
      type: ATTACHMENT_ITEM_TYPE,
      length: carried.length,
      filename,
      content_type: TEXT_CONTENT_TYPE,
    },
    carried,
  ];
}

/** `envelope` as it may leave, with the id of the report it carries: null
 * unless it carries one event, which is one of `approvedEventIds`, and
 * beside it only the files a bug report attaches. The id is spent. */
function approvedBugReport(
  envelope: Envelope,
  approvedEventIds: Set<string>,
): { eventId: string; envelope: Envelope } | null {
  const [header, items] = envelope as unknown as EnvelopeParts;
  if (items.length === 0) return null;
  const [itemHeader, carried] = items[0];
  if (itemHeader.type !== EVENT_ITEM_TYPE || !isJsonObject(carried))
    return null;
  const event = carried as SentryEvent;
  const eventId = event.event_id;
  if (typeof eventId !== "string" || !approvedEventIds.has(eventId))
    return null;
  const attachments = items.slice(1).map(leavingAttachment);
  if (attachments.includes(null)) return null;
  approvedEventIds.delete(eventId);
  const report: EnvelopeParts = [
    leavingHeader(header, eventId),
    [
      [{ type: EVENT_ITEM_TYPE }, sendableBugReport(event)],
      ...attachments.filter((attachment) => attachment !== null),
    ],
  ];
  return { eventId, envelope: report as unknown as Envelope };
}

/** A transport with a gate before it: the last thing between the SDK and
 * the network. It lets through a bug report whose id is among
 * `approvedEventIds`, once, cut to what a bug report may hold, and answers
 * everything else the SDK hands it as sent without sending it.
 *
 * Each report goes out on a transport of its own, which `makeInner` makes.
 * The SDK's transport remembers what Sentry said of the requests before, and
 * holds back the parts of a later envelope that Sentry said to wait with: a
 * report would then leave without its event, or not at all, and whoever sent
 * it could not be told which.
 *
 * `awaitedAnswers` holds whoever waits for a report's answer, by the
 * report's id, and each is told the status Sentry answered with. */
export function gatedBugReportTransport(
  makeInner: () => Transport,
  approvedEventIds: Set<string>,
  awaitedAnswers: ReadonlyMap<string, AnswerListener>,
): Transport {
  return {
    async send(envelope) {
      const report = approvedBugReport(envelope, approvedEventIds);
      if (report === null) return {};
      const tell: AnswerListener = (status) =>
        awaitedAnswers.get(report.eventId)?.(status);
      try {
        const response = await makeInner().send(report.envelope);
        tell(response.statusCode ?? NO_ANSWER);
        return response;
      } catch (failure) {
        tell(NO_ANSWER);
        throw failure;
      }
    },
    // Nothing waits on a flush: each sender waits for its own answer.
    flush: () => Promise.resolve(true),
  };
}

function isSuccess(status: number): boolean {
  return status >= 200 && status < 300;
}

export function createBugReportSender(
  deps: BugReportSenderDeps,
): SendBugReport {
  // One client for each project, release and tier a report was sent to.
  const clients = new Map<string, BrowserClient>();
  const send = reportFetch(deps.fetch);
  const schedule = deps.schedule ?? browserSchedule;
  const approvedEventIds = new Set<string>();
  const awaitedAnswers = new Map<string, AnswerListener>();

  function clientFor(destination: ReportDestination): BrowserClient {
    const key = [
      destination.dsn,
      destination.environment,
      destination.release,
    ].join("\n");
    let client = clients.get(key);
    if (client === undefined) {
      client = new BrowserClient({
        dsn: destination.dsn,
        environment: destination.environment,
        release: destination.release,
        // Nothing filters a report someone chose to send, and nothing
        // watches the page.
        integrations: [],
        stackParser: defaultStackParser,
        transport: (options) =>
          gatedBugReportTransport(
            () => makeFetchTransport(options, send),
            approvedEventIds,
            awaitedAnswers,
          ),
        sendDefaultPii: false,
        sendClientReports: false,
        normalizeDepth: DOCUMENT_DEPTH,
      });
      client.init();
      clients.set(key, client);
    }
    return client;
  }

  return async (report, destination) => {
    const eventId = newEventId();
    approvedEventIds.add(eventId);
    const answer = new Promise<number | "TIMED_OUT">((resolve) => {
      awaitedAnswers.set(eventId, resolve);
      schedule(() => resolve("TIMED_OUT"), BUG_REPORT_SEND_TIMEOUT_MS);
    });
    try {
      const client = clientFor(destination);
      client.captureEvent(
        {
          ...buildBugReportEvent(report, destination, {
            userAgent: deps.userAgent,
            eventId,
          }),
          event_id: eventId,
        },
        { attachments: bugReportAttachments(report) },
        // A scope of its own, so that nothing set on the page's scopes by
        // anything else is added to a report.
        new Scope(),
      );
      const status = await answer;
      if (status === "TIMED_OUT") return { kind: "TIMED_OUT" };
      if (status === NO_ANSWER) return { kind: "NOT_REACHED" };
      return isSuccess(status)
        ? { kind: "SENT", eventId }
        : { kind: "REFUSED", status };
    } catch {
      return { kind: "NOT_REACHED" };
    } finally {
      approvedEventIds.delete(eventId);
      awaitedAnswers.delete(eventId);
    }
  };
}
