// The other way to sign in to GitHub: authorizing the Imbue Studio GitHub
// app, in place of the personal access token a sign-in otherwise creates. The
// app's tokens reach only the accounts, organizations and repositories it is
// installed on, where a created token reaches everything its account does.
// On a computer the app is authorized in the user's own browser, and on a
// client with none in the sign-in browser a sandbox streams.

import type { Capabilities } from "../platform/capabilities";
import type { MachineSnapshot, SignInMethod } from "../platform/machine/operations";

/** Latchkey's name for GitHub. */
export const GITHUB_SERVICE_NAME = "github";

/** The method a sign-in to GitHub names to go through the app. */
export const GITHUB_APP_SIGN_IN_METHOD: SignInMethod = "APP";

/** Where the app is installed on an account or an organization. */
export const GITHUB_APP_INSTALL_URL = "https://github.com/apps/imbue-studio";

/** That address as a sentence shows it. */
export const GITHUB_APP_INSTALL_LABEL = "github.com/apps/imbue-studio";

/** The kind of credential latchkey reports for an account an app was
 * authorized as. A token it created, and one that was pasted, are of others. */
const GITHUB_APP_CREDENTIAL_TYPE = "oauth";

/** Whether a sign-in to `serviceName` can go through the app: GitHub's, on
 * a client that has a browser to sign in with. */
export function isGithubAppOffered(serviceName: string, capabilities: Pick<Capabilities, "hasServiceSignIn">): boolean {
  return serviceName === GITHUB_SERVICE_NAME && capabilities.hasServiceSignIn;
}

/** Whether the machine holds `account` of GitHub through the app. */
export function isGithubAppAccount(snapshot: MachineSnapshot, account: string): boolean {
  return snapshot.accounts.some(
    (stored) =>
      stored.service === GITHUB_SERVICE_NAME &&
      stored.account === account &&
      stored.credential_type === GITHUB_APP_CREDENTIAL_TYPE,
  );
}
