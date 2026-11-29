import type { ClientResult } from "../result";
import type {
  CredentialsAddBody,
  CredentialsCheckAnswer,
  CredentialsCheckBody,
  CredentialsClearBody,
  CredentialsSignInAnswer,
  CredentialsSignInBody,
  SnapshotAnswer,
} from "./operations";
import { readAnswer } from "./sender";
import type { OperationSender } from "./sender";
import { isCredentialsCheckAnswer, isSnapshotAnswer } from "./shapes";
import type { SignInSession } from "./signInSession";

/** The accounts a workspace's machine is signed in to. */
export interface MachineCredentials {
  /** Store one account: from the values the user typed, which the machine
   * checks before it answers, or as a browser sign-in stored it elsewhere. */
  add(
    workspaceId: string,
    credentials: CredentialsAddBody,
  ): Promise<ClientResult<SnapshotAnswer>>;
  /** Sign one account out, and drop what it was granted. */
  clear(
    workspaceId: string,
    account: CredentialsClearBody,
  ): Promise<ClientResult<SnapshotAnswer>>;
  /** Ask, over the network, whether the stored accounts of one service still work. */
  check(
    workspaceId: string,
    service: CredentialsCheckBody,
  ): Promise<ClientResult<CredentialsCheckAnswer>>;
  /** Sign in through a browser, answering once the sign-in has ended: a
   * browser on the user's computer where there is one, and otherwise one the
   * page shows (`signInSession`). */
  signIn(
    workspaceId: string,
    signIn: CredentialsSignInBody,
  ): Promise<ClientResult<CredentialsSignInAnswer>>;
  cancelSignIn(workspaceId: string): Promise<ClientResult<unknown>>;
  /** Say that a sign-in for the workspace is likely to follow, so that a
   * platform whose browser takes time to make ready starts on one. */
  prepareSignIn(workspaceId: string): void;
  /** What the shell draws of a sign-in whose browser the page shows, or null
   * while there is none. */
  signInSession(): SignInSession | null;
}

export type SharedMachineCredentials = Pick<
  MachineCredentials,
  "add" | "clear" | "check"
>;

export function createSharedCredentials(
  sender: OperationSender,
): SharedMachineCredentials {
  return {
    add: async (workspaceId, credentials) =>
      readAnswer(
        await sender.send(workspaceId, "credentials.add", credentials),
        isSnapshotAnswer,
      ),
    clear: async (workspaceId, account) =>
      readAnswer(
        await sender.send(workspaceId, "credentials.clear", account),
        isSnapshotAnswer,
      ),
    check: async (workspaceId, service) =>
      readAnswer(
        await sender.send(workspaceId, "credentials.check", service),
        isCredentialsCheckAnswer,
      ),
  };
}
