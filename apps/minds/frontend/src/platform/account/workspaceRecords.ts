import type { RequestResult } from "../result";

/** The records of the workspaces an account knows. */
export interface AccountWorkspaceRecords {
  /** Take the record of the workspace on `hostId` off the list. */
  remove(hostId: string): Promise<RequestResult>;
}
