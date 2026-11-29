// What stands between the web's page and its account: the browser session
// with the connector, and the account's data key, which the tab holds only
// once the master password has unwrapped it.

import type {
  AccountAccess,
  AccountAccessGate,
  AccountOpening,
} from "../../account/access";
import { connectorFailureOf } from "../../connector/failure";
import type { DataKeyFailure, DataKeyResult, DataKeyStore } from "./dataKey";
import { sessionFailureSentence } from "./session";
import type { WebSession } from "./session";

/** The shortest master password the web accepts for a new one. */
export const MASTER_PASSWORD_MIN_LENGTH = 8;

/** What a new master password shorter than that is refused with. */
export const MASTER_PASSWORD_TOO_SHORT_SENTENCE = `Choose a master password of at least ${MASTER_PASSWORD_MIN_LENGTH} characters.`;

const NOT_SIGNED_IN_SENTENCE =
  "You are signed out of Imbue Studio. Sign in again, then retry.";

/** Why an operation on the account's data key did not happen, in a sentence. */
export function dataKeyFailureSentence(failure: DataKeyFailure): string {
  switch (failure.kind) {
    case "WRONG_PASSWORD":
      return "Wrong master password.";
    case "NO_MASTER_PASSWORD":
      return "No master password is set yet; create one below.";
    case "MASTER_PASSWORD_ALREADY_SET":
      return "A master password was just set from another tab or device; enter that password to unlock.";
    case "DAMAGED_KEY_BUNDLE":
      return "Your stored key appears to be damaged, so no password can unlock it. Clear the master password from another signed-in device, or contact support, to set a new one.";
    case "LOCKED":
      return "Unlock the account with its master password first.";
    case "KEY_NOT_CURRENT":
      return "The master password was changed or set anew somewhere else since this page was unlocked. Reload the page, unlock with the current master password, then try again.";
    case "REQUEST_FAILED":
      return failure.outcome.status === 0
        ? "Imbue Studio could not be reached. Check your connection, then try again."
        : connectorFailureOf(failure.outcome).message ||
            `The request failed (HTTP ${failure.outcome.status}).`;
  }
}

function openingOf(result: DataKeyResult): AccountOpening {
  if (result.ok) return { isOpened: true };
  const kind = result.failure.kind;
  return {
    isOpened: false,
    error: dataKeyFailureSentence(result.failure),
    // Either answer says which of the two forms the page should be showing.
    ...(kind === "MASTER_PASSWORD_ALREADY_SET"
      ? { isMasterPasswordSet: true }
      : kind === "NO_MASTER_PASSWORD"
        ? { isMasterPasswordSet: false }
        : {}),
  };
}

export function createWebAccess(
  session: WebSession,
  dataKey: DataKeyStore,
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
      const accountId = read.account.user_id;
      const loaded = await dataKey.loadForAccount(accountId);
      if (!loaded.ok)
        return { kind: "UNREACHABLE", detail: sessionFailureSentence(loaded) };
      if (loaded.body.key !== null) return { kind: "OPEN", accountId };
      return {
        kind: "LOCKED",
        accountId,
        email: read.account.email,
        hasMasterPassword: loaded.body.hasMasterPassword,
      };
    },
    async unlock(password, isRemembered) {
      const accountId = session.accountId();
      if (accountId === "")
        return { isOpened: false, error: NOT_SIGNED_IN_SENTENCE };
      return openingOf(await dataKey.unlock(accountId, password, isRemembered));
    },
    async setMasterPassword(password, isRemembered) {
      const accountId = session.accountId();
      if (accountId === "")
        return { isOpened: false, error: NOT_SIGNED_IN_SENTENCE };
      if (password.length < MASTER_PASSWORD_MIN_LENGTH)
        return {
          isOpened: false,
          error: MASTER_PASSWORD_TOO_SHORT_SENTENCE,
        };
      return openingOf(
        await dataKey.setInitialPassword(accountId, password, isRemembered),
      );
    },
  };
}
