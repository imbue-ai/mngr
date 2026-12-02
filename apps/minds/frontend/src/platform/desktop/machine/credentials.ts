import type { MachineCredentials } from "../../machine/credentials";
import { jsonPost, readAnswer } from "../../machine/sender";
import { isCredentialsSignInAnswer, isEmptyAnswer } from "../../machine/shapes";
import type { DesktopTransport } from "../transport";
import { machineRoutePrefix } from "./backendSender";

/** A browser sign-in needs the user's computer: the backend runs it as a
 * program it can end, and hands the account it stored to the machine. */
export function createDesktopSignIn(
  transport: DesktopTransport,
): Pick<
  MachineCredentials,
  "signIn" | "cancelSignIn" | "prepareSignIn" | "signInSession"
> {
  return {
    signIn: async (workspaceId, signIn) =>
      readAnswer(
        await transport.json(
          `${machineRoutePrefix(workspaceId)}/credentials/sign-in`,
          jsonPost(signIn),
        ),
        isCredentialsSignInAnswer,
      ),
    cancelSignIn: async (workspaceId) =>
      readAnswer(
        await transport.json(
          `${machineRoutePrefix(workspaceId)}/credentials/sign-in/cancel`,
          jsonPost({}),
        ),
        isEmptyAnswer,
      ),
    // The backend opens the browser itself, on the user's computer.
    prepareSignIn: () => undefined,
    signInSession: () => null,
  };
}
