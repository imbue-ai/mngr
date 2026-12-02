import type { RequestResult } from "../result";

/** The destroys this installation ran that did not finish. */
export interface ComputerFailedDestroys {
  /** Forget the workspace's destroy, which failed. */
  dismiss(workspaceId: string): Promise<RequestResult>;
}
