import type { RequestResult } from "../result";

/** Adding a published app to a workspace the user already has. */
export interface ComputerAppInstall {
  /** Install the app at `gitUrl` (at `branch`, or its latest version when
   * that is "") into the workspace, and start the chat that sets it up. The
   * answer comes once that chat exists, which can take minutes. */
  addToWorkspace(
    workspaceAgentId: string,
    gitUrl: string,
    branch: string,
  ): Promise<RequestResult>;
}
