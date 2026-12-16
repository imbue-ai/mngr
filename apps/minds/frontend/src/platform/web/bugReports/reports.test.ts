import { describe, expect, it } from "vitest";
import type { BugReport } from "../../bugReports/platform";
import type { ReportDestination } from "../../errorReports/platform";
import type { SessionAccount } from "../account/session";
import type { WorkspaceRecord } from "../account/workspaceRecords";
import { BROWSER_ID_KEY } from "../errorReports/browserId";
import { memoryStorage } from "../errorReports/choiceRecord";
import type { BuiltReporting } from "../errorReports/destination";
import type { FiledBugReport } from "./event";
import { createWebBugReports } from "./reports";
import type { WebBugReportsDeps } from "./reports";
import type { BugReportSendOutcome } from "./sender";

const BUILT: BuiltReporting = {
  dsn: "https://publickey@ingest.example/42",
  environment: "staging",
};
const OWNER: SessionAccount = {
  user_id: "user-1",
  email: "owner@example.com",
  is_email_verified: true,
  display_name: null,
  profile_picture_url: null,
};
const ALPHA = {
  agent_id: "agent-ab12",
  display_name: "alpha",
  host_id: "host-9",
  provider_kind: "imbue_cloud",
} as WorkspaceRecord;

function bugReport(overrides: Partial<BugReport> = {}): BugReport {
  return {
    description: "The rename did nothing.",
    remote_access: false,
    workspace_agent_id: "",
    include_logs: false,
    include_transcript: false,
    error_details: "",
    ...overrides,
  };
}

/** The group over a sender that keeps what it was handed and answers
 * `outcome`. */
function reportsOver(
  overrides: Partial<WebBugReportsDeps> = {},
  outcome: BugReportSendOutcome = { kind: "SENT", eventId: "ab".repeat(16) },
) {
  const sent: { report: FiledBugReport; destination: ReportDestination }[] = [];
  const reports = createWebBugReports({
    built: BUILT,
    deployId: "deploy-9",
    session: { current: () => OWNER },
    storage: memoryStorage(),
    recordOf: (workspaceId) => (workspaceId === ALPHA.agent_id ? ALPHA : null),
    send: (report, destination) => {
      sent.push({ report, destination });
      return Promise.resolve(outcome);
    },
    ...overrides,
  });
  return { reports, sent };
}

describe("createWebBugReports", () => {
  it("files a report with the project the build names, the deploy, the browser's id and the signed-in account's address, and answers the report's id", async () => {
    const storage = memoryStorage();
    const { reports, sent } = reportsOver({ storage });

    const filed = await reports.file(
      bugReport({ remote_access: true, error_details: "HTTP 500" }),
    );

    expect(filed).toEqual({
      ok: true,
      status: 200,
      body: { ok: true, event_id: "ab".repeat(16) },
    });
    expect(sent).toEqual([
      {
        report: {
          description: "The rename did nothing.",
          errorDetails: "HTTP 500",
          isRemoteAccessRequested: true,
          isLogsRequested: false,
          isTranscriptRequested: false,
          accountEmail: "owner@example.com",
          workspace: null,
        },
        destination: {
          dsn: BUILT.dsn,
          environment: "staging",
          release: "minds-web@deploy-9",
          client: "web",
          // The id the browser's reports of failures carry too, so that
          // the two are found together.
          userId: storage.getItem(BROWSER_ID_KEY),
          tags: {},
        },
      },
    ]);
    expect(storage.getItem(BROWSER_ID_KEY)).toMatch(/^[0-9a-f]{32}$/);
  });

  it("names the workspace a report is about as the account's record does, and by its id alone when the page holds no record of it", async () => {
    const { reports, sent } = reportsOver();

    await reports.file(bugReport({ workspace_agent_id: "agent-ab12" }));
    await reports.file(bugReport({ workspace_agent_id: "agent-unlisted" }));

    expect(sent.map((each) => each.report.workspace)).toEqual([
      {
        agentId: "agent-ab12",
        record: {
          name: "alpha",
          hostId: "host-9",
          providerKind: "imbue_cloud",
        },
      },
      { agentId: "agent-unlisted", record: null },
    ]);
  });

  it("trims what was written, as the desktop's backend does", async () => {
    const { reports, sent } = reportsOver();

    await reports.file(
      bugReport({
        description: "  it broke \n",
        error_details: "\nHTTP 500 ",
        workspace_agent_id: " agent-ab12 ",
      }),
    );

    expect(sent[0].report).toMatchObject({
      description: "it broke",
      errorDetails: "HTTP 500",
      workspace: { agentId: "agent-ab12" },
    });
  });

  it("names no account on a page that does not know who is signed in", async () => {
    const { reports, sent } = reportsOver({ session: { current: () => null } });

    await reports.file(bugReport());

    expect(sent[0].report.accountEmail).toBe("");
  });

  it("files a report under an id of its own in a browser that keeps nothing for the page", async () => {
    const { reports, sent } = reportsOver({ storage: null });

    await reports.file(bugReport());
    await reports.file(bugReport());

    const ids = sent.map((each) => each.destination.userId);
    expect(ids[0]).toMatch(/^[0-9a-f]{32}$/);
    expect(ids[1]).toMatch(/^[0-9a-f]{32}$/);
    expect(ids[0]).not.toBe(ids[1]);
  });

  it("refuses a report that holds neither a description nor an error's details, and sends nothing", async () => {
    const { reports, sent } = reportsOver();

    expect(
      await reports.file(bugReport({ description: "  ", error_details: "" })),
    ).toEqual({
      ok: false,
      status: 400,
      body: { error: "A description or error details are required" },
    });
    expect(sent).toEqual([]);
  });

  it("answers as a request nobody answered, and sends nothing, in a build that names nowhere to report to", async () => {
    const { reports, sent } = reportsOver({ built: null });

    expect(await reports.file(bugReport())).toMatchObject({
      ok: false,
      status: 0,
    });
    expect(sent).toEqual([]);
  });

  it("answers a report Sentry was not reached with as a request nobody answered, and says what a browser may have done to it", async () => {
    const { reports } = reportsOver({}, { kind: "NOT_REACHED" });

    expect(await reports.file(bugReport())).toEqual({
      ok: false,
      status: 0,
      // A content blocker stops a request to Sentry as a lost connection
      // does, and only the first is the reader's to change.
      body: {
        error:
          "The report couldn't be sent. If a content blocker is on in this browser, allow this page to reach sentry.io, then try again.",
      },
      answeredBy: "nobody",
    });
  });

  it("answers a send that ran out of time as a request nobody answered, and says that the report may still arrive", async () => {
    const { reports } = reportsOver({}, { kind: "TIMED_OUT" });

    expect(await reports.file(bugReport())).toEqual({
      ok: false,
      status: 0,
      body: {
        error:
          "Sending the report is taking too long, and it may still arrive. Check your connection before you send it again.",
      },
      answeredBy: "nobody",
    });
  });

  it("answers a report Sentry did not take with the status Sentry gave", async () => {
    const { reports } = reportsOver({}, { kind: "REFUSED", status: 429 });

    expect(await reports.file(bugReport())).toEqual({
      ok: false,
      status: 429,
      body: null,
      answeredBy: "upstream",
    });
  });
});
