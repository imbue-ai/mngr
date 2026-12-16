// What leaves the page for one failure: the request the real SDK makes, read
// from what a test's `fetch` is handed.

import { describe, expect, it } from "vitest";
import type { ReportDestination, ReportProject } from "./platform";
import { createSender, gatedTransport } from "./sender";
import type { SenderDeps } from "./sender";
import { readThrown } from "./thrown";

const ORIGIN = "https://studio.example";
const USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) Test/1.0";
const DESTINATION: ReportDestination = {
  dsn: "https://publickey@ingest.example/42",
  environment: "development",
  release: "minds-web@deploy-9",
  client: "web",
  userId: "cd".repeat(16),
  tags: {},
};
const PROJECT: ReportProject = {
  dsn: DESTINATION.dsn,
  environment: DESTINATION.environment,
  release: DESTINATION.release,
};
const YES = (): Promise<boolean> => Promise.resolve(true);

interface SentEnvelope {
  url: string;
  referrerPolicy: ReferrerPolicy | undefined;
  credentials: RequestCredentials | undefined;
  header: Record<string, unknown>;
  itemHeaders: Record<string, unknown>[];
  event: Record<string, unknown>;
}

/** A `fetch` that keeps each envelope it was handed, read into its parts. */
function sentry(
  answer: () => Promise<Response> = async () => new Response("{}"),
) {
  const envelopes: SentEnvelope[] = [];
  const fetch = async (
    input: RequestInfo | URL,
    init?: RequestInit,
  ): Promise<Response> => {
    const lines = String(init?.body ?? "")
      .split("\n")
      .filter((line) => line !== "")
      .map((line) => JSON.parse(line) as Record<string, unknown>);
    envelopes.push({
      url: String(input),
      referrerPolicy: init?.referrerPolicy,
      credentials: init?.credentials,
      header: lines[0],
      itemHeaders: lines.filter((_, index) => index % 2 === 1),
      event: lines[2],
    });
    return answer();
  };
  return { envelopes, fetch };
}

function senderOver(
  fetch: SenderDeps["fetch"],
  deps: Partial<SenderDeps> = {},
) {
  return createSender({
    origin: ORIGIN,
    userAgent: USER_AGENT,
    fetch,
    ...deps,
  });
}

function pageError(
  message: string,
  script = `${ORIGIN}/web/assets/index.web-abc.js`,
): Error {
  const error = new Error(message);
  error.stack = `Error: ${message}\n    at open (${script}:1:900)\n    at main (${script}:1:50)`;
  return error;
}

describe("createSender", () => {
  it("sends one request for a failure, to the destination's project", async () => {
    const { envelopes, fetch } = sentry();

    await senderOver(fetch).send(
      readThrown(pageError("broken"), "onerror"),
      DESTINATION,
      YES,
    );

    expect(envelopes).toHaveLength(1);
    const url = new URL(envelopes[0].url);
    expect(url.origin + url.pathname).toBe(
      "https://ingest.example/api/42/envelope/",
    );
    expect(url.searchParams.get("sentry_key")).toBe("publickey");
    expect(envelopes[0].itemHeaders).toEqual([{ type: "event" }]);
  });

  it("makes the request with no referrer and no credentials", async () => {
    const { envelopes, fetch } = sentry();

    await senderOver(fetch).send(
      readThrown(pageError("broken"), "onerror"),
      DESTINATION,
      YES,
    );

    expect(envelopes[0].referrerPolicy).toBe("no-referrer");
    expect(envelopes[0].credentials).toBe("omit");
  });

  it("sends the parts a report holds, and no other", async () => {
    const { envelopes, fetch } = sentry();

    await senderOver(fetch).send(
      readThrown(pageError("broken"), "onunhandledrejection"),
      { ...DESTINATION, tags: { git_sha: "0123abc" } },
      YES,
    );

    const { event, header } = envelopes[0];
    expect(Object.keys(event).sort()).toEqual([
      "environment",
      "event_id",
      "exception",
      "level",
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
      level: "error",
      platform: "javascript",
      release: "minds-web@deploy-9",
      tags: { client: "web", git_sha: "0123abc" },
      exception: {
        values: [
          {
            type: "Error",
            value: "broken",
            mechanism: { type: "onunhandledrejection", handled: false },
          },
        ],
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
    expect(Object.keys(header.sdk as object).sort()).toEqual([
      "name",
      "version",
    ]);
  });

  it("cuts the addresses in a failure's text", async () => {
    const { envelopes, fetch } = sentry();

    await senderOver(fetch).send(
      readThrown(
        pageError("no answer from https://w.example/api?token=secret#part"),
        "onerror",
      ),
      DESTINATION,
      YES,
    );

    expect(JSON.stringify(envelopes[0].event)).not.toContain("secret");
    expect(JSON.stringify(envelopes[0].event)).toContain(
      "no answer from https://w.example/api",
    );
  });

  it("sends nothing for a failure whose innermost frame is another origin's script", async () => {
    const { envelopes, fetch } = sentry();
    const { send } = senderOver(fetch);

    await send(
      readThrown(
        pageError(
          "an extension failed",
          "chrome-extension://abcdef/content.js",
        ),
        "onerror",
      ),
      DESTINATION,
      YES,
    );
    // An origin that only begins with the page's is another origin.
    await send(
      readThrown(
        pageError("a lookalike failed", `${ORIGIN}.evil.example/x.js`),
        "onerror",
      ),
      DESTINATION,
      YES,
    );

    expect(envelopes).toEqual([]);
  });

  it("sends nothing for a failure a browser raises with nothing wrong", async () => {
    const { envelopes, fetch } = sentry();

    await senderOver(fetch).send(
      readThrown(undefined, "onerror", {
        message:
          "ResizeObserver loop completed with undelivered notifications.",
        filename: `${ORIGIN}/web/`,
        line: 0,
        column: 0,
      }),
      DESTINATION,
      YES,
    );

    expect(envelopes).toEqual([]);
  });

  it("sends a failure that has no stack", async () => {
    const { envelopes, fetch } = sentry();

    await senderOver(fetch).send(
      readThrown("only text", "onunhandledrejection"),
      DESTINATION,
      YES,
    );

    expect(envelopes[0].event).toMatchObject({
      exception: {
        values: [{ type: "UnhandledRejection", value: "only text" }],
      },
    });
  });

  it("resolves a report's frames, then asks whether it may still leave, and only then sends it", async () => {
    const { envelopes, fetch } = sentry();
    const order: string[] = [];
    const { send } = senderOver(fetch, {
      resolveFrames: async (event) => {
        order.push("resolved");
        for (const value of event.exception?.values ?? [])
          for (const frame of value.stacktrace?.frames ?? []) {
            frame.module = "src/models/load";
            delete frame.filename;
          }
      },
    });

    await send(readThrown(pageError("broken"), "onerror"), DESTINATION, () => {
      order.push(`asked with ${envelopes.length} sent`);
      return Promise.resolve(true);
    });

    expect(order).toEqual(["resolved", "asked with 0 sent"]);
    expect(envelopes).toHaveLength(1);
    expect(JSON.stringify(envelopes[0].event)).toContain("src/models/load");
    expect(JSON.stringify(envelopes[0].event)).not.toContain("index.web-abc");
  });

  it("sends nothing for a report that may no longer leave", async () => {
    const { envelopes, fetch } = sentry();
    const { send } = senderOver(fetch);

    await send(readThrown(pageError("held back"), "onerror"), DESTINATION, () =>
      Promise.resolve(false),
    );
    await send(readThrown(pageError("not asked"), "onerror"), DESTINATION, () =>
      Promise.reject(new Error("could not ask")),
    );

    expect(envelopes).toEqual([]);
  });

  it("sends a report with its frames as they were when they could not be resolved", async () => {
    const { envelopes, fetch } = sentry();
    const { send } = senderOver(fetch, {
      resolveFrames: () => Promise.reject(new Error("no worker")),
    });

    await send(readThrown(pageError("broken"), "onerror"), DESTINATION, YES);

    expect(JSON.stringify(envelopes[0].event)).toContain("index.web-abc.js");
  });

  it("sends each destination's reports to its own project", async () => {
    const { envelopes, fetch } = sentry();
    const { send } = senderOver(fetch);

    await send(readThrown(pageError("one"), "onerror"), DESTINATION, YES);
    await send(readThrown(pageError("two"), "onerror"), DESTINATION, YES);
    await send(
      readThrown(pageError("three"), "onerror"),
      { ...DESTINATION, dsn: "https://otherkey@ingest.example/77" },
      YES,
    );

    expect(envelopes.map((envelope) => new URL(envelope.url).pathname)).toEqual(
      ["/api/42/envelope/", "/api/42/envelope/", "/api/77/envelope/"],
    );
  });

  it("settles without throwing when Sentry cannot be reached", async () => {
    const { fetch } = sentry(() =>
      Promise.reject(new TypeError("Failed to fetch")),
    );

    await expect(
      senderOver(fetch).send(
        readThrown(pageError("broken"), "onerror"),
        DESTINATION,
        YES,
      ),
    ).resolves.toBeUndefined();
  });

  it("says a report would be made of a failure of the page's own script, and sends nothing to find out", async () => {
    const { envelopes, fetch } = sentry();
    let resolvedCount = 0;
    const sender = senderOver(fetch, {
      resolveFrames: async () => {
        resolvedCount += 1;
      },
    });
    const failure = readThrown(pageError("broken"), "onerror");

    expect(await sender.wouldReport(failure, PROJECT)).toBe(true);
    expect(
      await sender.wouldReport(
        readThrown("only text", "onunhandledrejection"),
        PROJECT,
      ),
    ).toBe(true);

    expect(envelopes).toEqual([]);
    expect(resolvedCount).toBe(0);

    // The failure is sent as any other once it may be.
    await sender.send(failure, DESTINATION, YES);
    expect(envelopes).toHaveLength(1);
  });

  it("says no report would be made of another origin's script, nor of what a browser raises with nothing wrong", async () => {
    const { envelopes, fetch } = sentry();
    const sender = senderOver(fetch);

    expect(
      await sender.wouldReport(
        readThrown(
          pageError(
            "an extension failed",
            "chrome-extension://abcdef/content.js",
          ),
          "onerror",
        ),
        PROJECT,
      ),
    ).toBe(false);
    expect(
      await sender.wouldReport(
        readThrown(undefined, "onerror", {
          message:
            "ResizeObserver loop completed with undelivered notifications.",
          filename: `${ORIGIN}/web/`,
          line: 0,
          column: 0,
        }),
        PROJECT,
      ),
    ).toBe(false);
    expect(envelopes).toEqual([]);
  });
});

describe("gatedTransport", () => {
  type Sent = Parameters<ReturnType<typeof gatedTransport>["send"]>[0];

  function gate(approved: string[]) {
    const passed: Sent[] = [];
    const transport = gatedTransport(
      {
        send: async (envelope) => {
          passed.push(envelope);
          return {};
        },
        flush: async () => true,
      },
      new Set(approved),
    );
    return { passed, transport };
  }

  function envelopeOf(...items: [Record<string, unknown>, unknown][]): Sent {
    return [
      {
        event_id: "a".repeat(32),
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

  it("lets through an event that was approved, once, cut to what a report may hold", async () => {
    const id = "a".repeat(32);
    const { passed, transport } = gate([id]);
    const envelope = envelopeOf([
      { type: "event" },
      {
        event_id: id,
        breadcrumbs: [{ message: "a click" }],
        contexts: { culture: { timezone: "Europe/Berlin" } },
        sdk: { name: "sentry.javascript.browser", version: "10.78.0" },
      },
    ]);

    await transport.send(envelope);
    await transport.send(envelope);

    expect(passed).toHaveLength(1);
    const [header, items] = passed[0] as unknown as [
      Record<string, unknown>,
      [Record<string, unknown>, Record<string, unknown>][],
    ];
    expect(header).toEqual({
      event_id: id,
      sent_at: "2026-12-16T00:00:00.000Z",
      sdk: { name: "sentry.javascript.browser", version: "10.78.0" },
    });
    expect(items).toHaveLength(1);
    expect(items[0][0]).toEqual({ type: "event" });
    expect(Object.keys(items[0][1]).sort()).toEqual([
      "event_id",
      "sdk",
      "type",
      "user",
    ]);
  });

  it("lets nothing else through: an event nothing approved, a session, a count of what was dropped", async () => {
    const { passed, transport } = gate(["a".repeat(32)]);

    // What the SDK sends of a failure inside its own pipeline.
    await transport.send(
      envelopeOf([{ type: "event" }, { event_id: "b".repeat(32) }]),
    );
    await transport.send(envelopeOf([{ type: "session" }, { sid: "s" }]));
    await transport.send(
      envelopeOf([{ type: "client_report" }, { discarded_events: [] }]),
    );
    // An approved event that something else rides along with.
    await transport.send(
      envelopeOf(
        [{ type: "event" }, { event_id: "a".repeat(32) }],
        [{ type: "attachment" }, "bytes"],
      ),
    );

    expect(passed).toEqual([]);
  });
});
