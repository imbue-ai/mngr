import type { MachineSizeChangeBody } from "../../models/workspaceOptions";
import type { RequestResult } from "../result";
import type {
  Operation,
  OperationOptions,
  StartedOperation,
} from "./operation";

/** The steps of a start. A client reports the ones it has. */
export type StartStep = "running" | "done" | "failed";

/** The steps of a stop. */
export type StopStep = "running" | "done" | "failed";

/** The steps of a restart. "declined" is a restart refused before it changed
 * anything. */
export type RestartStep = "running" | "done" | "declined" | "failed";

/** How a restart ended. */
export type RestartEnd =
  | { outcome: "done" }
  | {
      outcome: "declined";
      /** Why it was refused, when the refusal said. */
      reason: string | null;
    }
  | {
      outcome: "failed";
      /** What the restart itself reported; "" when it reported nothing. */
      error: string;
    };

/** The steps of a destroy. "confirming" is a removal that finished whose
 * workspace is not yet seen gone. */
export type DestroyStep = "running" | "confirming" | "done" | "failed";

/** How a destroy ended. */
export interface DestroyEnd {
  outcome: "done" | "failed";
}

/** The operations on a workspace's machine, and what is recorded about the workspace. */
export interface LifecycleWorkspaces {
  start(workspaceId: string): StartedOperation<StartStep, null>;
  stop(workspaceId: string): StartedOperation<StopStep, null>;
  restart(
    workspaceId: string,
    options?: OperationOptions,
  ): StartedOperation<RestartStep, RestartEnd>;
  destroy(
    workspaceId: string,
    options?: OperationOptions,
  ): StartedOperation<DestroyStep, DestroyEnd>;
  /** The destroy of a workspace that is already being removed, for a page
   * that did not start it. */
  destroyUnderWay(
    workspaceId: string,
    options?: OperationOptions,
  ): Operation<DestroyStep, DestroyEnd>;
  resize(
    workspaceId: string,
    change: MachineSizeChangeBody,
  ): Promise<RequestResult>;
  rename(workspaceId: string, name: string): Promise<RequestResult>;
  recolour(workspaceId: string, color: string): Promise<RequestResult>;
  /** The machine's size; with `isResizeOfferIncluded`, also whether the account may change it. */
  machineSize(
    workspaceId: string,
    isResizeOfferIncluded: boolean,
  ): Promise<RequestResult>;
}
