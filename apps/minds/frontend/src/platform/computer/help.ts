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

/** Getting help with a problem: from an agent in the workspace, or from a person. */
export interface ComputerHelp {
  /** Open a chat in the workspace that starts with the description. */
  assist(workspaceId: string, description: string): Promise<RequestResult>;
  /** File a bug report. */
  report(report: BugReport): Promise<RequestResult>;
}
