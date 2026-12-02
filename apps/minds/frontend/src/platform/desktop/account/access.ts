import type { AccountAccessGate } from "../../account/access";

/** The desktop's pages are served with their accounts open: the local
 * backend holds each account's keys, and an account whose master password
 * has yet to be entered on this device is unlocked from its own pages. */
export function createDesktopAccess(): AccountAccessGate {
  return {
    read: () => Promise.resolve({ kind: "OPEN", accountId: null }),
  };
}
