import type {
  AppInstallStatus,
  CreateAttemptFailure,
} from "../../models/create";
import type { RequestResult } from "../result";
import type { ReleaseChannelName } from "../workspace/releaseChannel";
import type {
  Operation,
  OperationOptions,
  StartedOperation,
} from "./operation";

/** The steps of a create. A client reports the ones it has. */
export type CreateStep =
  | "initializing"
  | "cloning-repo"
  | "checking-out-branch"
  | "creating-workspace"
  | "waiting-for-ready"
  /** The new workspace answers at its address, and the create goes on: see
   * `LifecycleCreation.entryWhileCreating`. */
  | "opening-workspace"
  | "installing-app"
  | "done"
  | "failed";

/** How a create ended. */
export type CreateEnd =
  | {
      outcome: "done";
      /** Where the page goes to enter the new workspace. */
      redirectUrl: string;
      /** What installing the create's app into the new workspace came to,
       * for a create that had one. */
      appInstall?: AppInstallStatus;
    }
  | { outcome: "failed"; failure: CreateAttemptFailure };

/** What a caller may hand `resume`. */
export interface ResumeOptions extends OperationOptions {
  /** Whether the user asked for a create that ended as failed to be tried
   * again. Without it no machine is asked for: a create that ended before
   * one was made is answered as it ended, so a page that is only loaded
   * again begins nothing. */
  isTryAgain?: boolean;
}

/** The release channel a new workspace is created on, where that is this
 * client's own to choose. */
export interface CreateChannelChoice {
  read(): ReleaseChannelName;
  write(channel: ReleaseChannelName): void;
}

/** Creating a workspace: what the form may offer, the create, and the
 * operation of a create that is under way. What a computer keeps of a create
 * that did not finish is on the computer client (`createAttempts`). */
export interface LifecycleCreation {
  /** The channel a create is made on, on a platform where that is chosen
   * (`hasCreateChannelChoice`); null where the build decides. */
  readonly channelChoice: CreateChannelChoice | null;
  /** The create form's options under an account. `isImbueCloudOnly` is for a
   * caller that only ever builds an Imbue Cloud create, so a client need not
   * look at what else it could create on. */
  formOptions(
    accountId: string,
    isImbueCloudOnly: boolean,
  ): Promise<RequestResult>;
  /** Create a workspace as the form asks for it. */
  create(
    request: Record<string, unknown>,
    options?: OperationOptions,
  ): StartedOperation<CreateStep, CreateEnd>;
  /** The operation of a create that is under way, by its id. */
  resume(
    operationId: string,
    options?: ResumeOptions,
  ): Operation<CreateStep, CreateEnd>;
  /** Where the page goes to load the workspace a create is making while the
   * create goes on, from its step `opening-workspace` until it ends. The
   * page loads the workspace under its cover and keeps the cover up until
   * the create has ended as done. Null before that step, after the end, and
   * on a client whose creates never report the step. */
  entryWhileCreating(operationId: string): string | null;
}
