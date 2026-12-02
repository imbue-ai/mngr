import type { UiClientPermissionWriteRequest } from "../../generated/ui";
import type { RequestResult } from "../result";

/** What a workspace's pages may use of this computer (the microphone), as this installation decided it. */
export interface ComputerClientPermissions {
  get(workspaceId: string): Promise<RequestResult>;
  /** Store one decision, or with null make the workspace defer to the default again. */
  put(
    workspaceId: string,
    permission: string,
    decision: UiClientPermissionWriteRequest["decision"],
  ): Promise<RequestResult>;
}
