// A bug report a person files by hand, and what the platform files one
// with. Unlike a report of a failure the page's own code did not handle
// (`errorReports/`), it is sent because someone asked for it to be, whatever
// the choice about automatic reports says.

import type { RequestResult } from "../result";

/** A bug report as the help form sends it. */
export interface BugReport {
  description: string;
  remote_access: boolean;
  /** "" for a report about the app itself. */
  workspace_agent_id: string;
  include_logs: boolean;
  include_transcript: boolean;
  error_details: string;
}

export interface PlatformBugReports {
  /** File a bug report with Imbue. A report that was filed answers the id it
   * can be quoted by under `event_id`, or null there when it has none. */
  file(report: BugReport): Promise<RequestResult>;
}
