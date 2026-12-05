// What stands between the web's page and its account: the browser session
// with the connector, the verification of the account's email address, and,
// for an account that has a master password, the account's data key, which
// the tab holds only once the password has unwrapped it. An account with no
// master password opens with no question: its key is one the connector hands
// to its signed-in owner. An account this browser has seen a master password
// for, and for which the connector now stores none, opens once its owner has
// confirmed that it is to have none.
//
// A sign-up signs the browser in before its address is verified, and the
// desktop app is handed no session until it is. The page holds itself to the
// same rule: it sends such a browser on to the page that waits for the
// emailed link, and reads nothing of the account meanwhile.

import type { AccountAccess, AccountAccessGate } from "../../account/access";
import type { DataKeyStore } from "./dataKey";
import { sessionFailureSentence } from "./session";
import type { WebSession } from "./session";

export function createWebAccess(
  session: WebSession,
  dataKey: DataKeyStore,
  /** Take the browser to another page of the connector's. */
  leaveFor: (url: string) => void,
): AccountAccessGate {
  return {
    async read(): Promise<AccountAccess> {
      const read = await session.read();
      if (read.kind === "UNREACHABLE")
        return {
          kind: "UNREACHABLE",
          detail: sessionFailureSentence(read.outcome),
        };
      if (read.kind === "SIGNED_OUT") {
        // A sign-out, here or on the accounts pages, takes the device's keys
        // with it, so the master password guards the secrets again for
        // whoever signs in next.
        await dataKey.forget();
        return { kind: "SIGNED_OUT", signInUrl: session.signInUrl() };
      }
      if (!read.account.is_email_verified) {
        const verifyUrl = session.verifyEmailUrl();
        leaveFor(verifyUrl);
        return { kind: "UNVERIFIED", email: read.account.email, verifyUrl };
      }
      const accountId = read.account.user_id;
      const loaded = await dataKey.loadForAccount(accountId);
      if (!loaded.ok)
        return { kind: "UNREACHABLE", detail: sessionFailureSentence(loaded) };
      if (loaded.body.key !== null) return { kind: "OPEN", accountId };
      return {
        kind:
          loaded.body.keyState === "REMOVED_ELSEWHERE"
            ? "MASTER_PASSWORD_REMOVED"
            : "LOCKED",
        accountId,
        email: read.account.email,
      };
    },
  };
}
