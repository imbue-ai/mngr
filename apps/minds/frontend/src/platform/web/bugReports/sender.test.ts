// What leaves the page for one bug report: the request the real SDK makes,
// read from what a test's `fetch` is handed.

import { describe, expect, it } from "vitest";
import type { ReportDestination } from "../../errorReports/platform";
import type { Schedule } from "../../lifecycle/operation";
import { MESSAGE_TEXT_MAX_CHARS } from "./event";
import type { FiledBugReport } from "./event";
import {
  BUG_REPORT_SEND_TIMEOUT_MS,
  createBugReportSender,
  gatedBugReportTransport,
} from "./sender";
import { attachmentsOf, eventOf, fakeSentry } from "./sentry.testing";

const USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) Test/1.0";
const DESTINATION: ReportDestination = {
  dsn: "https://publickey@ingest.example/42",
  environment: "development",
  release: "minds-web@deploy-9",
  client: "web",
  userId: "cd".repeat(16),
  tags: {},
};

function report(overrides: Partial<FiledBugReport> = {}): FiledBugReport {
  return {
    description: "The rename did nothing.\nI pressed it twice.",
    errorDetails: "",
    isRemoteAccessRequested: false,
    isLogsRequested: false,
    isTranscriptRequested: false,
    accountEmail: "owner@example.com",
    workspace: null,
    ...overrides,
  };
}

/** A wait that ends only when a test ends it. */
function heldWaits(): { schedule: Schedule; waits: [() => void, number][] } {
  const waits: [() => void, number][] = [];
  return {
    waits,
    schedule: (callback, delayMs) => void waits.push([callback, delayMs]),
  };
}

function senderOver(
  fetch: typeof globalThis.fetch,
  schedule: Schedule = heldWaits().schedule,
) {
  return createBugReportSender({ userAgent: USER_AGENT, fetch, schedule });
}

describe("createBugReportSender", () => {
  it("sends one request for a report, to the destination's project, and answers the id the report is found by", async () => {
    const { envelopes, fetch } = fakeSentry();

    const outcome = await senderOver(fetch)(report(), DESTINATION);

    expect(envelopes).toHaveLength(1);
    const url = new URL(envelopes[0].url);
    expect(url.origin + url.pathname).toBe(
      "https://ingest.example/api/42/envelope/",
    );
    expect(url.searchParams.get("sentry_key")).toBe("publickey");
    expect(outcome).toEqual({
      kind: "SENT",
      eventId: eventOf(envelopes[0]).event_id,
    });
    expect(eventOf(envelopes[0]).event_id).toMatch(/^[0-9a-f]{32}$/);
  });

  it("makes the request with no referrer and no credentials", async () => {
    const { envelopes, fetch } = fakeSentry();

    await senderOver(fetch)(report(), DESTINATION);

    expect(envelopes[0].referrerPolicy).toBe("no-referrer");
    expect(envelopes[0].credentials).toBe("omit");
  });

  it("sends the parts a bug report holds, and no other", async () => {
    const { envelopes, fetch } = fakeSentry();

    await senderOver(fetch)(
      report({
        errorDetails: "Couldn't rename this workspace.\n\nHTTP 500",
        isRemoteAccessRequested: true,
        workspace: {
          agentId: "agent-ab12",
          record: {
            name: "alpha",
            hostId: "host-9",
            providerKind: "imbue_cloud",
          },
        },
      }),
      DESTINATION,
    );

    const { header, items } = envelopes[0];
    const event = eventOf(envelopes[0]);
    expect(Object.keys(event).sort()).toEqual([
      "environment",
      "event_id",
      "extra",
      "fingerprint",
      "level",
      "message",
      "platform",
      "release",
      "request",
      "sdk",
      "tags",
      "timestamp",
      "user",
    ]);
    expect(event).toMatchObject({
      environment: "development",
      level: "info",
      platform: "javascript",
      release: "minds-web@deploy-9",
      message: "[bug report] The rename did nothing.\nI pressed it twice.",
      fingerprint: ["manual-bug-report", event.event_id],
      tags: { client: "web", manually_submitted: "true" },
    });
    // The whole document, at every depth: the SDK cuts what it is handed
    // below a depth of its own unless it is told otherwise.
    expect(event.extra).toEqual({
      bug_report: {
        description: "The rename did nothing.\nI pressed it twice.",
        error_details: "Couldn't rename this workspace.\n\nHTTP 500",
        basics: {
          minds_release_id: "minds-web@deploy-9",
          platform: USER_AGENT,
        },
        remote_access_requested: true,
        logs_requested: false,
        transcript_requested: false,
        collection_note:
          "a report filed from the web client carries no workspace archive",
        app_diagnostics: { signed_in_account_emails: ["owner@example.com"] },
        workspace: {
          agent_id: "agent-ab12",
          agent_name: "alpha",
          host_id: "host-9",
          provider_name: "imbue_cloud",
        },
      },
    });
    expect(event.request).toEqual({ headers: { "User-Agent": USER_AGENT } });
    expect(event.user).toEqual({ id: DESTINATION.userId, geo: {} });
    expect(event.sdk).toEqual({
      name: "sentry.javascript.browser",
      version: expect.any(String),
      settings: { infer_ip: "never" },
    });
    expect(Object.keys(header).sort()).toEqual(["event_id", "sdk", "sent_at"]);
    expect(header.event_id).toBe(event.event_id);
    expect(items.map((item) => item.header)).toEqual([
      { type: "event" },
      {
        type: "attachment",
        length: 43,
        filename: "description.txt",
        content_type: "text/plain",
      },
      {
        type: "attachment",
        length: 41,
        filename: "error-details.txt",
        content_type: "text/plain",
      },
    ]);
  });

  it("sends what the person wrote as the report's message, whole and past its first line", async () => {
    const { envelopes, fetch } = fakeSentry();
    // As long as a message holds: a length the SDK came to shorten a text at
    // would show here.
    const opening = `${"The rename did nothing, however often I pressed it. ".repeat(6)}\n\nI authored the workspace with a token.\n`;
    const description = opening.padEnd(MESSAGE_TEXT_MAX_CHARS, "x");

    await senderOver(fetch)(report({ description }), DESTINATION);

    expect(eventOf(envelopes[0]).message).toBe(`[bug report] ${description}`);
  });

  it("attaches what the person wrote and what the error held, whole and as written", async () => {
    const { envelopes, fetch } = fakeSentry();
    // What Sentry's scrubber blanks in the document, and longer than the
    // document holds.
    const description = `I authored a token.\n${"né ".repeat(6000)}`;
    const errorDetails = "HTTP 401\nauthorization failed at /api?token=abc";

    await senderOver(fetch)(report({ description, errorDetails }), DESTINATION);

    expect(attachmentsOf(envelopes[0])).toEqual({
      "description.txt": description,
      "error-details.txt": errorDetails,
    });
  });

  it("attaches nothing to a report that holds no text of that kind", async () => {
    const { envelopes, fetch } = fakeSentry();

    await senderOver(fetch)(
      report({ description: "", errorDetails: "HTTP 500" }),
      DESTINATION,
    );

    expect(Object.keys(attachmentsOf(envelopes[0]))).toEqual([
      "error-details.txt",
    ]);
  });

  it("answers that the report was refused when Sentry answers anything but a success", async () => {
    const { fetch } = fakeSentry(
      async () => new Response("{}", { status: 400 }),
    );

    expect(await senderOver(fetch)(report(), DESTINATION)).toEqual({
      kind: "REFUSED",
      status: 400,
    });
  });

  it("answers that Sentry was not reached when the request fails", async () => {
    const { fetch } = fakeSentry(() =>
      Promise.reject(new TypeError("Failed to fetch")),
    );

    expect(await senderOver(fetch)(report(), DESTINATION)).toEqual({
      kind: "NOT_REACHED",
    });
  });

  it("sends a report whole whatever Sentry said of the one before, and answers each as Sentry answered it", async () => {
    // Sentry refuses the first report and says to send no error for a
    // minute.
    const answers = [
      new Response("{}", {
        status: 429,
        headers: { "X-Sentry-Rate-Limits": "60:error:organization" },
      }),
      new Response("{}"),
    ];
    const { envelopes, fetch } = fakeSentry(
      async () => answers.shift() as Response,
    );
    const send = senderOver(fetch);

    expect(await send(report(), DESTINATION)).toEqual({
      kind: "REFUSED",
      status: 429,
    });
    const second = await send(report(), DESTINATION);

    expect(envelopes).toHaveLength(2);
    expect(envelopes[1].items.map((item) => item.header.type)).toEqual([
      "event",
      "attachment",
    ]);
    expect(second).toEqual({
      kind: "SENT",
      eventId: eventOf(envelopes[1]).event_id,
    });
  });

  it("answers that the send ran out of time when no answer comes in the time it is given", async () => {
    const { envelopes, fetch } = fakeSentry(() => new Promise(() => undefined));
    const { schedule, waits } = heldWaits();

    const sending = senderOver(fetch, schedule)(report(), DESTINATION);
    // The request is made and never answered.
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(envelopes).toHaveLength(1);
    expect(waits.map(([, delayMs]) => delayMs)).toEqual([
      BUG_REPORT_SEND_TIMEOUT_MS,
    ]);
    waits[0][0]();

    expect(await sending).toEqual({ kind: "TIMED_OUT" });
  });

  it("sends each report as an event of its own, and each destination's to its own project", async () => {
    const { envelopes, fetch } = fakeSentry();
    const send = senderOver(fetch);

    await send(report(), DESTINATION);
    await send(report(), DESTINATION);
    await send(report(), {
      ...DESTINATION,
      dsn: "https://otherkey@ingest.example/77",
    });

    expect(envelopes.map((envelope) => new URL(envelope.url).pathname)).toEqual(
      ["/api/42/envelope/", "/api/42/envelope/", "/api/77/envelope/"],
    );
    expect(
      new Set(envelopes.map((envelope) => eventOf(envelope).event_id)).size,
    ).toBe(3);
  });
});

describe("gatedBugReportTransport", () => {
  type Sent = Parameters<ReturnType<typeof gatedBugReportTransport>["send"]>[0];

  const ID = "a".repeat(32);
  const OTHER_ID = "b".repeat(32);

  function gate(
    approved: string[],
    answer: () => Promise<{ statusCode?: number }> = async () => ({
      statusCode: 200,
    }),
    awaited = approved,
  ) {
    const passed: Sent[] = [];
    const answered: [string, number][] = [];
    let transportCount = 0;
    const transport = gatedBugReportTransport(
      () => {
        transportCount += 1;
        return {
          send: (envelope) => {
            passed.push(envelope);
            return answer();
          },
          flush: async () => true,
        };
      },
      new Set(approved),
      new Map(
        awaited.map((id) => [
          id,
          (status: number) => void answered.push([id, status]),
        ]),
      ),
    );
    return {
      passed,
      answered,
      transport,
      transportCount: () => transportCount,
    };
  }

  function envelopeOf(...items: [Record<string, unknown>, unknown][]): Sent {
    return [
      {
        event_id: ID,
        sent_at: "2026-12-16T00:00:00.000Z",
        sdk: {
          name: "sentry.javascript.browser",
          version: "10.78.0",
          settings: { infer_ip: "auto" },
        },
        trace: { trace_id: "t".repeat(32), public_key: "publickey" },
      },
      items,
    ] as unknown as Sent;
  }

  function attachment(
    filename: string,
    extra: Record<string, unknown> = {},
  ): [Record<string, unknown>, unknown] {
    const bytes = new TextEncoder().encode("what was written");
    return [
      {
        type: "attachment",
        length: bytes.length,
        filename,
        content_type: "text/plain",
        ...extra,
      },
      bytes,
    ];
  }

  it("lets through a report that was approved, once, cut to what a bug report may hold, and tells whoever waits how Sentry answered", async () => {
    const { passed, answered, transport } = gate([ID]);
    const envelope = envelopeOf(
      [
        { type: "event" },
        {
          event_id: ID,
          message: "[bug report] it broke",
          breadcrumbs: [{ message: "a click" }],
          contexts: { culture: { timezone: "Europe/Berlin" } },
          sdk: { name: "sentry.javascript.browser", version: "10.78.0" },
        },
      ],
      attachment("description.txt", { attachment_type: "event.minidump" }),
    );

    await transport.send(envelope);
    await transport.send(envelope);

    expect(passed).toHaveLength(1);
    expect(answered).toEqual([[ID, 200]]);
    const [header, items] = passed[0] as unknown as [
      Record<string, unknown>,
      [Record<string, unknown>, unknown][],
    ];
    expect(header).toEqual({
      event_id: ID,
      sent_at: "2026-12-16T00:00:00.000Z",
      sdk: { name: "sentry.javascript.browser", version: "10.78.0" },
    });
    expect(items.map((item) => item[0])).toEqual([
      { type: "event" },
      {
        type: "attachment",
        length: 16,
        filename: "description.txt",
        content_type: "text/plain",
      },
    ]);
    expect(Object.keys(items[0][1] as object).sort()).toEqual([
      "event_id",
      "extra",
      "fingerprint",
      "message",
      "sdk",
      "user",
    ]);
  });

  it("lets nothing else through: an event nothing approved, a session, a count of what was dropped, or a file a bug report does not attach", async () => {
    const { passed, answered, transport } = gate([ID]);

    // What the SDK sends of a failure inside its own pipeline.
    await transport.send(
      envelopeOf([{ type: "event" }, { event_id: OTHER_ID }]),
    );
    await transport.send(envelopeOf([{ type: "session" }, { sid: "s" }]));
    await transport.send(
      envelopeOf([{ type: "client_report" }, { discarded_events: [] }]),
    );
    // An approved event that something else rides along with.
    await transport.send(
      envelopeOf(
        [{ type: "event" }, { event_id: ID }],
        attachment("screenshot.png"),
      ),
    );
    await transport.send(
      envelopeOf(
        [{ type: "event" }, { event_id: ID }],
        [{ type: "user_report" }, { comments: "something" }],
      ),
    );

    expect(passed).toEqual([]);
    expect(answered).toEqual([]);
  });

  it("tells nobody of an answer nobody waits for any longer", async () => {
    // Whoever sent the report gave up on it before Sentry answered.
    const { passed, answered, transport } = gate([ID], undefined, []);

    await transport.send(
      envelopeOf([{ type: "event" }, { event_id: ID, message: "late" }]),
    );

    expect(passed).toHaveLength(1);
    expect(answered).toEqual([]);
  });

  it("sends each report on a transport of its own, which holds nothing back on the strength of an earlier answer", async () => {
    const { transport, transportCount } = gate([ID, OTHER_ID]);

    await transport.send(envelopeOf([{ type: "event" }, { event_id: ID }]));
    await transport.send(
      envelopeOf([{ type: "event" }, { event_id: OTHER_ID }]),
    );

    expect(transportCount()).toBe(2);
  });

  it("tells whoever waits that no answer came when the request fails, or when the transport sent nothing", async () => {
    const failing = gate([ID], () => Promise.reject(new TypeError("Failed")));
    await expect(
      failing.transport.send(envelopeOf([{ type: "event" }, { event_id: ID }])),
    ).rejects.toThrow("Failed");
    expect(failing.answered).toEqual([[ID, 0]]);

    const silent = gate([ID], async () => ({}));
    await silent.transport.send(
      envelopeOf([{ type: "event" }, { event_id: ID }]),
    );
    expect(silent.answered).toEqual([[ID, 0]]);
  });
});
