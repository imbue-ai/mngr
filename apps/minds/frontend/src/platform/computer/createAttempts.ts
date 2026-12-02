import type { OperationOptions } from "../lifecycle/operation";
import type { ClientResult, RequestResult } from "../result";

/** How a discard ended. */
export type DiscardEnd =
  | { isDiscarded: true }
  | {
      isDiscarded: false;
      /** The output of the removal that failed. */
      log: string;
    };

export interface DiscardOptions extends OperationOptions {
  /** Stops the client waiting on the discard. The discard itself goes on,
   * and the result settles as a request nobody answered. */
  signal?: AbortSignal;
}

/** The create attempts this installation keeps a record of: one under way,
 * one the app closed on, and one that failed. */
export interface ComputerCreateAttempts {
  /** An attempt as its page shows it: live, recorded, or gone. */
  detail(createAttemptId: string): Promise<RequestResult>;
  /** Take a failed attempt's record off the list. */
  dismiss(createAttemptId: string): Promise<RequestResult>;
  /** Remove what an interrupted attempt left on this computer and at its
   * provider, and answer once the removal has ended. An attempt that failed
   * once it had made its workspace left a workspace instead, which is
   * destroyed as any workspace is: the answer comes once that destroy has
   * begun, and its end shows where the workspace is listed. */
  discard(
    createAttemptId: string,
    options?: DiscardOptions,
  ): Promise<ClientResult<DiscardEnd>>;
  /** The create form's options under an account, prefilled from an attempt's record. */
  retryFormOptions(accountId: string, retryId: string): Promise<RequestResult>;
}
