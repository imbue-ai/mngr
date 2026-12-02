import type { RequestResult } from "../result";

/** The workspaces that were destroyed recently, and the backups kept of them. */
export interface AccountDestroyedWorkspaces {
  list(): Promise<RequestResult>;
  /** Delete the backup kept of one destroyed workspace. */
  deleteBackup(workspaceId: string): Promise<RequestResult>;
}
