import type { RecoveryKind } from "../../models/health";
import type { RequestResult } from "../result";
import type {
  Operation,
  OperationOptions,
  StartedOperation,
} from "./operation";

/** The steps of a recovery. "declined" is a recovery refused before it
 * changed anything. */
export type RecoveryStep = "running" | "done" | "declined" | "failed";

/** How a recovery ended. */
export type RecoveryEnd =
  | { outcome: "done" }
  | {
      outcome: "declined";
      /** Why it was refused, when the refusal said. */
      reason: string | null;
    }
  | {
      outcome: "failed";
      /** What the recovery itself reported; "" when it reported nothing. */
      error: string;
    };

/** Getting a workspace that stopped answering to answer again. */
export interface LifecycleRecovery {
  /** What is wrong with the workspace, and whether a recovery is running on it. */
  state(workspaceAnyId: string): Promise<RequestResult>;
  /** Try to fix it: "start" starts a machine that is stopped, and "restart"
   * stops and starts one that does not answer. */
  recover(
    workspaceId: string,
    kind: RecoveryKind,
    options?: OperationOptions,
  ): StartedOperation<RecoveryStep, RecoveryEnd>;
  /** The recovery already running on a workspace, for a page that did not start it. */
  recoveryUnderWay(
    workspaceId: string,
    options?: OperationOptions,
  ): Operation<RecoveryStep, RecoveryEnd>;
}
