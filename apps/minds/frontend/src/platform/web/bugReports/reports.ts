// The web's bug reports: the page files one itself, straight to the Sentry
// project the build names for its tier, since no backend of the user's is
// behind it to collect one and send it on. A report is filed because someone
// asked for it to be, so the account's choice about automatic reports
// (`errorReports/reports.ts`) is not asked about.

import type { BugReport, PlatformBugReports } from "../../bugReports/platform";
import type { ReportDestination } from "../../errorReports/platform";
import type { RequestResult } from "../../result";
import type { WebSession } from "../account/session";
import type { WorkspaceRecord } from "../account/workspaceRecords";
import { browserIdIn, randomId } from "../errorReports/browserId";
import type { ChoiceStorage } from "../errorReports/choiceRecord";
import { webReleaseOf } from "../errorReports/destination";
import type { BuiltReporting } from "../errorReports/destination";
import { notOffered } from "../notOffered";
import type { ReportedWorkspace } from "./event";
import type { SendBugReport } from "./sender";

const HTTP_OK = 200;
const HTTP_BAD_REQUEST = 400;
// A content blocker stops a request to Sentry as a lost connection does, and
// the page cannot tell the two apart. Only the first is the reader's to
// change, so the sentence names it.
const NOT_REACHED_SENTENCE =
  "The report couldn't be sent. If a content blocker is on in this browser, allow this page to reach sentry.io, then try again.";
// A request that is still under way may yet be answered, so sending the
// report again can file it twice.
const TIMED_OUT_SENTENCE =
  "Sending the report is taking too long, and it may still arrive. Check your connection before you send it again.";

/** A report nothing answered, with the sentence the form shows for it. */
function unanswered(sentence: string): RequestResult {
  return {
    ok: false,
    status: 0,
    body: { error: sentence },
    answeredBy: "nobody",
  };
}

export interface WebBugReportsDeps {
  /** Where the build reports to; null for a build that names nowhere, which
   * files nothing. */
  readonly built: BuiltReporting | null;
  readonly deployId: string;
  readonly session: Pick<WebSession, "current">;
  /** Where the browser's id is kept; null for a browser that keeps nothing
   * for the page. */
  readonly storage: ChoiceStorage | null;
  /** The record of one of the account's workspaces as the page last read
   * it, or null. Nothing is read for a report: a report is filed when
   * something is wrong, which may be the connector. */
  readonly recordOf: (workspaceId: string) => WorkspaceRecord | null;
  readonly send: SendBugReport;
}

export function createWebBugReports(
  deps: WebBugReportsDeps,
): PlatformBugReports {
  const { built } = deps;

  function workspaceOf(workspaceId: string): ReportedWorkspace | null {
    if (workspaceId === "") return null;
    const record = deps.recordOf(workspaceId);
    return {
      agentId: workspaceId,
      record:
        record === null
          ? null
          : {
              name: record.display_name,
              hostId: record.host_id,
              providerKind: record.provider_kind,
            },
    };
  }

  /** Where a report goes: the project a failure's report goes to, under the
   * id the browser's reports of failures carry, so that the two are found
   * together. A browser that keeps no id has one made for the report. */
  function destinationOf(reporting: BuiltReporting): ReportDestination {
    const kept = deps.storage === null ? null : browserIdIn(deps.storage);
    return {
      dsn: reporting.dsn,
      environment: reporting.environment,
      release: webReleaseOf(deps.deployId),
      client: "web",
      userId: kept ?? randomId(),
      tags: {},
    };
  }

  return {
    async file(report: BugReport): Promise<RequestResult> {
      if (built === null) return notOffered();
      const description = report.description.trim();
      const errorDetails = report.error_details.trim();
      // The refusal of the desktop's backend, in its words.
      if (description === "" && errorDetails === "")
        return {
          ok: false,
          status: HTTP_BAD_REQUEST,
          body: { error: "A description or error details are required" },
        };
      const outcome = await deps.send(
        {
          description,
          errorDetails,
          isRemoteAccessRequested: report.remote_access,
          isLogsRequested: report.include_logs,
          isTranscriptRequested: report.include_transcript,
          accountEmail: deps.session.current()?.email ?? "",
          workspace: workspaceOf(report.workspace_agent_id.trim()),
        },
        destinationOf(built),
      );
      switch (outcome.kind) {
        case "SENT":
          return {
            ok: true,
            status: HTTP_OK,
            body: { ok: true, event_id: outcome.eventId },
          };
        case "NOT_REACHED":
          return unanswered(NOT_REACHED_SENTENCE);
        case "TIMED_OUT":
          return unanswered(TIMED_OUT_SENTENCE);
        case "REFUSED":
          return {
            ok: false,
            status: outcome.status,
            body: null,
            answeredBy: "upstream",
          };
      }
    },
  };
}
