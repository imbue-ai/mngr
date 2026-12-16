import { describe, expect, it } from "vitest";
import type { ReportDestination } from "../../errorReports/platform";
import {
  INLINE_TEXT_MAX_CHARS,
  bugReportAttachments,
  bugReportTitle,
  buildBugReportEvent,
  sendableBugReport,
} from "./event";
import type { FiledBugReport } from "./event";

const USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) Test/1.0";
const EVENT_ID = "ab".repeat(16);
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

function built(overrides: Partial<FiledBugReport> = {}) {
  return buildBugReportEvent(report(overrides), DESTINATION, {
    userAgent: USER_AGENT,
    eventId: EVENT_ID,
  });
}

/** The document a built event holds under `extra.bug_report`. */
function documentOf(event: ReturnType<typeof built>): Record<string, unknown> {
  return (event.extra as { bug_report: Record<string, unknown> }).bug_report;
}

describe("bugReportTitle", () => {
  it("is the first line of what the person wrote, marked as a bug report", () => {
    expect(
      bugReportTitle("  The rename did nothing.\nI pressed it twice.", ""),
    ).toBe("[bug report] The rename did nothing.");
  });

  it("is the first line of the error's details for a report sent on those alone", () => {
    expect(
      bugReportTitle("  ", "Couldn't rename this workspace.\n\nHTTP 500"),
    ).toBe("[bug report] Couldn't rename this workspace.");
  });

  it("is cut at 120 characters", () => {
    expect(bugReportTitle("x".repeat(300), "")).toBe(
      `[bug report] ${"x".repeat(120)}`,
    );
  });

  it("says that a report holds no description", () => {
    expect(bugReportTitle("", "")).toBe("[bug report] (no description)");
  });
});

describe("buildBugReportEvent", () => {
  it("builds an event of its own for each report, found the way the desktop's are", () => {
    const event = built();

    expect(event).toMatchObject({
      level: "info",
      message: "[bug report] The rename did nothing.",
      // A report is its own issue: nothing groups two people's reports.
      fingerprint: ["manual-bug-report", EVENT_ID],
      tags: { manually_submitted: "true", client: "web" },
      user: { id: DESTINATION.userId },
      request: { headers: { "User-Agent": USER_AGENT } },
    });
  });

  it("holds the document a desktop's report holds, as far as a page knows it", () => {
    expect(documentOf(built())).toEqual({
      description: "The rename did nothing.\nI pressed it twice.",
      basics: { minds_release_id: "minds-web@deploy-9", platform: USER_AGENT },
      remote_access_requested: false,
      logs_requested: false,
      transcript_requested: false,
      collection_note: null,
      app_diagnostics: { signed_in_account_emails: ["owner@example.com"] },
    });
  });

  it("names the workspace a report is about, and says why it carries no archive of it", () => {
    const document = documentOf(
      built({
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
    );

    expect(document.workspace).toEqual({
      agent_id: "agent-ab12",
      agent_name: "alpha",
      host_id: "host-9",
      provider_name: "imbue_cloud",
    });
    expect(document.remote_access_requested).toBe(true);
    expect(document.collection_note).toBe(
      "a report filed from the web client carries no workspace archive",
    );
  });

  it("names a workspace the page holds no record of by its id alone", () => {
    expect(
      documentOf(built({ workspace: { agentId: "agent-ab12", record: null } }))
        .workspace,
    ).toStrictEqual({ agent_id: "agent-ab12" });
  });

  it("holds what an error attached only when there is some", () => {
    expect(documentOf(built())).not.toHaveProperty("error_details");
    expect(
      documentOf(built({ errorDetails: "HTTP 500\nrename failed" }))
        .error_details,
    ).toBe("HTTP 500\nrename failed");
  });

  it("names no account for a page that does not know who is signed in", () => {
    expect(documentOf(built({ accountEmail: "" })).app_diagnostics).toEqual({
      signed_in_account_emails: [],
    });
  });

  it("cuts the addresses in the user agent it names, as the request's own copy is cut", () => {
    const event = buildBugReportEvent(report(), DESTINATION, {
      userAgent: "Foo/1.0 (+https://example.com/bot?id=abc)",
      eventId: EVENT_ID,
    });

    const { platform } = documentOf(event).basics as { platform: string };
    expect(platform).toContain("https://example.com/bot");
    expect(platform).not.toContain("id=abc");
  });

  it("cuts a long text in the document, and says where the whole of it is", () => {
    const long = "word ".repeat(5000);
    const document = documentOf(
      built({ description: long, errorDetails: long }),
    );

    for (const [text, file] of [
      [document.description, "description.txt"],
      [document.error_details, "error-details.txt"],
    ] as const) {
      expect(
        String(text).startsWith(long.slice(0, INLINE_TEXT_MAX_CHARS)),
      ).toBe(true);
      expect(String(text).length).toBeLessThan(long.length);
      expect(String(text)).toContain(file);
    }
  });
});

describe("bugReportAttachments", () => {
  it("attaches what the person wrote and what the error held, each whole, as text", () => {
    const long = "word ".repeat(5000);

    expect(
      bugReportAttachments(
        report({ description: long, errorDetails: "HTTP 500\nrename failed" }),
      ),
    ).toEqual([
      { filename: "description.txt", data: long, contentType: "text/plain" },
      {
        filename: "error-details.txt",
        data: "HTTP 500\nrename failed",
        contentType: "text/plain",
      },
    ]);
  });

  it("attaches nothing that is empty", () => {
    expect(bugReportAttachments(report({ description: "" }))).toEqual([]);
  });
});

describe("sendableBugReport", () => {
  it("keeps the parts a bug report holds, and no other", () => {
    const prepared = {
      ...built({ errorDetails: "HTTP 500" }),
      event_id: EVENT_ID,
      timestamp: 1797390000,
      platform: "javascript",
      environment: "development",
      release: "minds-web@deploy-9",
      sdk: {
        name: "sentry.javascript.browser",
        version: "10.78.0",
        integrations: ["Something"],
        packages: [{ name: "npm:@sentry/browser", version: "10.78.0" }],
      },
      breadcrumbs: [{ message: "a click" }],
      contexts: { culture: { timezone: "Europe/Berlin" } },
      extra: {
        ...built({ errorDetails: "HTTP 500" }).extra,
        arguments: ["something the SDK kept"],
      },
    };

    const leaving = sendableBugReport(prepared);

    expect(Object.keys(leaving).sort()).toEqual([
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
    expect(leaving.extra).toEqual({ bug_report: documentOf(prepared) });
    // As for any report, Sentry is told to keep neither the sender's address
    // nor a place worked out from it.
    expect(leaving.user).toEqual({ id: DESTINATION.userId, geo: {} });
    expect(leaving.sdk).toEqual({
      name: "sentry.javascript.browser",
      version: "10.78.0",
      settings: { infer_ip: "never" },
    });
  });

  it("leaves the person's own words as written, and cuts the addresses in what the page itself wrote", () => {
    const leaving = sendableBugReport({
      ...built({
        description: "What happened at /account/7?tab=settings#top and why?",
      }),
      event_id: EVENT_ID,
      tags: {
        manually_submitted: "true",
        client: "web",
        page: "https://studio.example/web/?code=secret",
      },
      request: {
        headers: { "User-Agent": "Agent https://a.example/x?token=secret" },
      },
    });

    expect(JSON.stringify(leaving)).not.toContain("secret");
    expect(leaving.message).toBe(
      "[bug report] What happened at /account/7?tab=settings#top and why?",
    );
    expect(documentOf(leaving).description).toBe(
      "What happened at /account/7?tab=settings#top and why?",
    );
  });
});
