import type { RequestResult } from "../result";

/** What of a workspace's settings only this installation can change: which
 * of the accounts signed in on this computer the workspace is under. */
export interface ComputerWorkspaceSettings {
  /** Link the workspace to an account, or unlink it with null. */
  linkAccount(
    workspaceId: string,
    accountId: string | null,
  ): Promise<RequestResult>;
}
