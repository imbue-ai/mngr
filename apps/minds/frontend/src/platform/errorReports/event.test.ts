// The event a report is sent as: what is built from a failure, the parts
// that may leave, and the cut of every address.

import { defaultStackParser } from "@sentry/browser";
import type { Event as SentryEvent } from "@sentry/browser";
import { describe, expect, it } from "vitest";
import { buildEvent, cutAddresses, sendableEvent } from "./event";
import type { ReportDestination } from "./platform";
import { readThrown } from "./thrown";

const DESTINATION: ReportDestination = {
  dsn: "https://key@ingest.example/1",
  environment: "staging",
  release: "minds-web@deploy-7",
  client: "web",
  userId: "ab".repeat(16),
  tags: { git_sha: "0123abc" },
};
const USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) Test/1.0";

function errorWithStack(name: string, message: string, stack: string): Error {
  const error = new Error(message);
  error.name = name;
  error.stack = stack;
  return error;
}

describe("cutAddresses", () => {
  it("cuts an address at its query string and at its fragment", () => {
    expect(
      cutAddresses("GET https://studio.example/hosts?token=abc123 failed"),
    ).toBe("GET https://studio.example/hosts failed");
    expect(cutAddresses("left https://studio.example/web/#access=secret")).toBe(
      "left https://studio.example/web/",
    );
    expect(cutAddresses("wss://relay.example/socket?ticket=1#top")).toBe(
      "wss://relay.example/socket",
    );
  });

  it("cuts every address in a text, up to the blank or the quote that ends it", () => {
    expect(
      cutAddresses(
        'from "https://a.example/x?code=1" to https://b.example/y#state=2, twice',
      ),
    ).toBe('from "https://a.example/x" to https://b.example/y twice');
  });

  it("cuts the whole of a query, which can hold a quote mark or a bracket", () => {
    expect(cutAddresses("GET /users?name=O'Brien%20(admin) failed")).toBe(
      "GET /users failed",
    );
    expect(
      cutAddresses("GET https://h.example/p?q=(secret)&t=abc failed"),
    ).toBe("GET https://h.example/p failed");
  });

  it("cuts a path that carries a query string or a fragment, as it cuts an address", () => {
    expect(
      cutAddresses("GET /ui/api/settings?account=user-1 answered 500"),
    ).toBe("GET /ui/api/settings answered 500");
    expect(cutAddresses("left for /web/#access=secret, twice")).toBe(
      "left for /web/ twice",
    );
    expect(cutAddresses("GET /?code=abc refused")).toBe("GET / refused");
    expect(cutAddresses('at "/login?next=/web&code=abc"')).toBe('at "/login"');
    expect(cutAddresses("/sync/records?since=3")).toBe("/sync/records");
    expect(cutAddresses("GET /files/a,b;v=1?token=abc failed")).toBe(
      "GET /files/a,b;v=1 failed",
    );
  });

  it("cuts an address written with no scheme, and a path written from where the page is", () => {
    expect(cutAddresses("left example.com/cb?code=abc")).toBe(
      "left example.com/cb",
    );
    expect(cutAddresses("import ./chunk.js?v=3 failed")).toBe(
      "import ./chunk.js failed",
    );
    expect(cutAddresses("GET api/settings?account=user-1 failed")).toBe(
      "GET api/settings failed",
    );
  });

  it("cuts a query string or a fragment that names a value, with no slash before it", () => {
    expect(cutAddresses("bad search settings?account=user-1")).toBe(
      "bad search settings",
    );
    expect(cutAddresses("came back with #access_token=abc&state=1 set")).toBe(
      "came back with  set",
    );
    expect(cutAddresses("mailto:someone@studio.example?subject=hello")).toBe(
      "mailto:someone@studio.example",
    );
    expect(cutAddresses("search?next/page=2")).toBe("search");
  });

  it("leaves an address or a path with neither as it is", () => {
    const frame =
      "at load (https://studio.example/web/assets/index.web-abc.js:1:2345)";
    expect(cutAddresses(frame)).toBe(frame);
    expect(cutAddresses("/web/settings and /sync/records")).toBe(
      "/web/settings and /sync/records",
    );
  });

  it("leaves a mark that begins neither a query string nor a fragment", () => {
    for (const text of [
      "what? no # here",
      "TypeError: this.#load is not a function",
      "settings?.reporting is not a function",
      "no element matches button#web-report-errors-toggle",
      "written in C#, see issue#12",
      "really?!",
    ])
      expect(cutAddresses(text)).toBe(text);
  });

  it("drops the mark that ends a word written with a slash", () => {
    expect(cutAddresses("either/or? neither")).toBe("either/or neither");
  });
});

describe("buildEvent", () => {
  it("builds the exception, its cause first, with the frames the stack names", () => {
    const root = errorWithStack(
      "TypeError",
      "root",
      "TypeError: root\n    at read (https://studio.example/web/assets/index.web-abc.js:1:100)",
    );
    const outer = errorWithStack(
      "RouteError",
      "outer",
      "RouteError: outer\n    at open (https://studio.example/web/assets/index.web-abc.js:1:900)\n    at main (https://studio.example/web/assets/index.web-abc.js:1:50)",
    );
    outer.cause = root;

    const event = buildEvent(
      readThrown(outer, "onunhandledrejection"),
      DESTINATION,
      { parseStack: defaultStackParser, userAgent: USER_AGENT },
    );

    const values = event.exception?.values ?? [];
    expect(values.map((value) => [value.type, value.value])).toEqual([
      ["TypeError", "root"],
      ["RouteError", "outer"],
    ]);
    expect(values[1].mechanism).toEqual({
      type: "onunhandledrejection",
      handled: false,
      exception_id: 0,
    });
    expect(values[0].mechanism).toEqual({
      type: "chained",
      handled: false,
      source: "cause",
      exception_id: 1,
      parent_id: 0,
    });
    // The innermost frame is last, as Sentry reads a stack.
    expect(
      values[1].stacktrace?.frames?.map((frame) => [
        frame.function,
        frame.colno,
      ]),
    ).toEqual([
      ["main", 50],
      ["open", 900],
    ]);
  });

  it("marks the report with its client, its destination's tags, its user and the user agent", () => {
    const event = buildEvent(
      readThrown(new Error("broken"), "onerror"),
      DESTINATION,
      {
        parseStack: defaultStackParser,
        userAgent: USER_AGENT,
      },
    );

    expect(event.level).toBe("error");
    expect(event.tags).toEqual({ client: "web", git_sha: "0123abc" });
    expect(event.user).toEqual({ id: DESTINATION.userId });
    expect(event.request).toEqual({ headers: { "User-Agent": USER_AGENT } });
  });

  it("gives a failure with no stack no frames", () => {
    const event = buildEvent(readThrown("only text", "onerror"), DESTINATION, {
      parseStack: defaultStackParser,
      userAgent: USER_AGENT,
    });

    expect(event.exception?.values).toEqual([
      {
        type: "Error",
        value: "only text",
        mechanism: { type: "onerror", handled: false, exception_id: 0 },
      },
    ]);
  });
});

describe("sendableEvent", () => {
  it("keeps the parts a report may hold and nothing else", () => {
    const prepared = {
      event_id: "1".repeat(32),
      timestamp: 1_800_000_000,
      platform: "javascript",
      level: "error",
      environment: "staging",
      release: "minds-web@deploy-7",
      tags: { client: "web" },
      user: {
        id: "ab".repeat(16),
        geo: {},
        email: "someone@example.com",
        ip_address: "{{auto}}",
        username: "someone",
      },
      request: {
        url: "https://studio.example/web/account/user-1/",
        headers: {
          "User-Agent": USER_AGENT,
          Cookie: "session=1",
          Referer: "x",
        },
        cookies: { session: "1" },
        data: "the body",
        query_string: "token=1",
      },
      breadcrumbs: [{ category: "ui.click", message: "button" }],
      contexts: {
        trace: { trace_id: "t", span_id: "s" },
        culture: { locale: "en" },
      },
      extra: { __serialized__: { body: "the answer" } },
      transaction: "/account/user-1/",
      sdkProcessingMetadata: { anything: true },
      debug_meta: { images: [] },
      sdk: {
        name: "sentry.javascript.browser",
        version: "10.78.0",
        integrations: ["EventFilters"],
        packages: [{ name: "npm:@sentry/browser", version: "10.78.0" }],
        settings: { infer_ip: "auto", infer_user_agent: "auto" },
      },
      exception: {
        values: [
          {
            type: "Error",
            value: "broken",
            module: "extra",
            thread_id: 3,
            mechanism: {
              type: "onerror",
              handled: false,
              exception_id: 0,
              data: { handler: "onclick", target: "button#pay" },
            },
            stacktrace: {
              frames: [
                {
                  filename:
                    "https://studio.example/web/assets/index.web-abc.js",
                  function: "load",
                  lineno: 1,
                  colno: 2345,
                  in_app: true,
                  vars: { password: "hunter2" },
                  abs_path:
                    "https://studio.example/web/assets/index.web-abc.js",
                  module: "src/models/load.ts",
                  pre_context: ["before"],
                  context_line: "the line",
                  post_context: ["after"],
                },
              ],
            },
          },
        ],
      },
    } as unknown as SentryEvent;

    expect(sendableEvent(prepared)).toEqual({
      event_id: "1".repeat(32),
      timestamp: 1_800_000_000,
      platform: "javascript",
      level: "error",
      environment: "staging",
      release: "minds-web@deploy-7",
      tags: { client: "web" },
      user: { id: "ab".repeat(16), geo: {} },
      request: { headers: { "User-Agent": USER_AGENT } },
      // Whatever the SDK says of the sender's address, the report says never.
      sdk: {
        name: "sentry.javascript.browser",
        version: "10.78.0",
        settings: { infer_ip: "never" },
      },
      exception: {
        values: [
          {
            type: "Error",
            value: "broken",
            mechanism: { type: "onerror", handled: false, exception_id: 0 },
            stacktrace: {
              frames: [
                {
                  filename:
                    "https://studio.example/web/assets/index.web-abc.js",
                  function: "load",
                  module: "src/models/load.ts",
                  lineno: 1,
                  colno: 2345,
                  in_app: true,
                  pre_context: ["before"],
                  context_line: "the line",
                  post_context: ["after"],
                },
              ],
            },
          },
        ],
      },
    });
  });

  it("cuts every address in what it keeps", () => {
    const prepared = {
      event_id: "2".repeat(32),
      tags: { where: "https://studio.example/x?code=9" },
      request: {
        headers: {
          "User-Agent": "Agent/1.0 (+https://agent.example/about?id=agent-7)",
        },
      },
      exception: {
        values: [
          {
            type: "RefusedAt/callback?code=type-7",
            value: "could not load https://w.example/api?token=secret#part",
            stacktrace: {
              frames: [
                {
                  filename: "https://studio.example/web/assets/a.js?v=3",
                  function: "load/now?name=function-7",
                  module: "src/models/load.ts?worker=module-7",
                  lineno: 1,
                  colno: 2,
                  context_line: 'fetch("https://w.example/api?key=1")',
                },
              ],
            },
          },
        ],
      },
    } as unknown as SentryEvent;

    const sent = JSON.stringify(sendableEvent(prepared));

    expect(sent).not.toContain("secret");
    expect(sent).not.toContain("code=9");
    expect(sent).not.toContain("v=3");
    expect(sent).not.toContain("key=1");
    expect(sent).not.toContain("agent-7");
    expect(sent).not.toContain("type-7");
    expect(sent).not.toContain("function-7");
    expect(sent).not.toContain("module-7");
    expect(sent).toContain("could not load https://w.example/api");
    expect(sent).toContain("src/models/load.ts");
  });

  it("cuts a path's query from an error's text and a tag, and leaves a line of source as the file has it", () => {
    const prepared = {
      event_id: "5".repeat(32),
      tags: { where: "/ui/api/settings?account=user-1" },
      exception: {
        values: [
          {
            type: "Error",
            value: "no answer from /ui/api/settings?account=user-1",
            stacktrace: {
              frames: [
                {
                  module: "src/platform/desktop/computer/appSettings.ts",
                  lineno: 28,
                  colno: 9,
                  pre_context: ["text.match(/[?#]/)"],
                  context_line:
                    "`/ui/api/settings?account=${encodeURIComponent(accountId)}`,",
                  post_context: ['fetch("https://w.example/api?key=1")'],
                },
              ],
            },
          },
        ],
      },
    } as unknown as SentryEvent;

    const sent = sendableEvent(prepared);

    expect(sent.tags).toEqual({ where: "/ui/api/settings" });
    const value = sent.exception?.values?.[0];
    expect(value?.value).toBe("no answer from /ui/api/settings");
    expect(value?.stacktrace?.frames?.[0]).toMatchObject({
      pre_context: ["text.match(/[?#]/)"],
      context_line:
        "`/ui/api/settings?account=${encodeURIComponent(accountId)}`,",
      post_context: ['fetch("https://w.example/api")'],
    });
  });

  it("holds no part its event did not, beside what keeps the sender's address and place out", () => {
    expect(sendableEvent({ event_id: "3".repeat(32) })).toEqual({
      event_id: "3".repeat(32),
      user: { geo: {} },
      sdk: { settings: { infer_ip: "never" } },
    });
  });

  it("empties a location its event holds", () => {
    const prepared = {
      event_id: "4".repeat(32),
      user: { id: "ab".repeat(16), geo: { city: "Springfield" } },
    } as unknown as SentryEvent;

    expect(sendableEvent(prepared).user).toEqual({
      id: "ab".repeat(16),
      geo: {},
    });
  });
});
