import type { RequestResult } from "../result";

/** Getting help with a problem from an agent in the workspace. */
export interface ComputerHelp {
  /** Open a chat in the workspace that starts with the description. */
  assist(workspaceId: string, description: string): Promise<RequestResult>;
}
