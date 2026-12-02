import type { RequestResult } from "../result";

/** Moving a workspace's machine onto a kernel with the security fix. */
export interface ComputerKernelFix {
  /** Restart the machine onto the fixed kernel. `isForced` goes ahead past a
   * chat that is working, which an unforced ask is refused for. */
  apply(workspaceId: string, isForced: boolean): Promise<RequestResult>;
}
