import type { RequestResult } from "../result";

/** The workspace an AI key is asked for. */
export interface AccountAiKeys {
  /** The workspace, and the account that would own its key. */
  context(workspace: string): Promise<RequestResult>;
}
