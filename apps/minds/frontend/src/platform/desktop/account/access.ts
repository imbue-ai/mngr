import type { AccountAccessGate, AccountOpening } from "../../account/access";

const NOT_ASKED_HERE: AccountOpening = {
  isOpened: false,
  error:
    "This app opens its accounts itself; the master password is entered on the home page.",
};

/** The desktop's pages are served with their accounts open: the local
 * backend holds each account's keys, and the home page asks for the master
 * password of an account whose synced secrets are locked. */
export function createDesktopAccess(): AccountAccessGate {
  return {
    read: () => Promise.resolve({ kind: "OPEN", accountId: null }),
    unlock: () => Promise.resolve(NOT_ASKED_HERE),
    setMasterPassword: () => Promise.resolve(NOT_ASKED_HERE),
  };
}
