import type { RequestResult } from "../result";

/** What of a workspace's settings only this installation can change: which
 * of the accounts signed in on this computer the workspace is under, and the
 * workspace's timezone beside this computer's. */
export interface ComputerWorkspaceSettings {
  /** Link the workspace to an account, or unlink it with null. */
  linkAccount(
    workspaceId: string,
    accountId: string | null,
  ): Promise<RequestResult>;
  /** The workspace's timezone beside this computer's. */
  timezone(workspaceId: string): Promise<RequestResult>;
  /** Set the workspace's timezone: a named zone as the user's own choice, or
   * null to follow this computer's zone again. */
  setTimezone(workspaceId: string, zone: string | null): Promise<RequestResult>;
}
