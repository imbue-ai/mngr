import type { RequestResult } from "../result";

/** Carrying a workspace's provider sign-in through a browser on this computer. */
export interface ComputerProviderRelay {
  /** Open the sign-in page in the browser and listen for its answer. */
  arm(workspaceId: string, flowId: string, url: string): Promise<RequestResult>;
  /** Stop listening for a sign-in that has ended. */
  stop(workspaceId: string, flowId: string): Promise<RequestResult>;
}
