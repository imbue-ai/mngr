// What stands between a page and the account it is for.
//
// A platform whose pages are served with their accounts already open (the
// desktop, where the local backend holds every account's keys) answers that
// nothing does. A platform that holds one account's key in the page itself
// has two things that can: the account is signed out of this browser, or its
// data key is not in the tab, which the master password unlocks.

/** - `OPEN`: nothing stands in the way. `accountId` is the one account the
 *   platform shows, or null where the page was told its account some other
 *   way.
 * - `SIGNED_OUT`: no account is signed in. `signInUrl` is where signing in
 *   happens, and brings the browser back to this page.
 * - `LOCKED`: the account is signed in and its data key is not held here.
 *   With `hasMasterPassword` false the account has none yet, and setting one
 *   is what opens it.
 * - `UNREACHABLE`: the account could not be asked about. */
export type AccountAccess =
  | { readonly kind: "OPEN"; readonly accountId: string | null }
  | { readonly kind: "SIGNED_OUT"; readonly signInUrl: string }
  | {
      readonly kind: "LOCKED";
      readonly accountId: string;
      readonly email: string;
      readonly hasMasterPassword: boolean;
    }
  | { readonly kind: "UNREACHABLE"; readonly detail: string };

/** How an attempt to open a locked account ended: opened, or a sentence
 * saying why not. `isMasterPasswordSet` says an account that was thought to
 * have no master password has one now (another tab or device set it), so the
 * page asks for that one. */
export type AccountOpening =
  | { readonly isOpened: true }
  | {
      readonly isOpened: false;
      readonly error: string;
      readonly isMasterPasswordSet?: boolean;
    };

export interface AccountAccessGate {
  read(): Promise<AccountAccess>;
  /** Open the account with its master password. `isRemembered` keeps the
   * key on this device, so a new tab does not ask again. */
  unlock(password: string, isRemembered: boolean): Promise<AccountOpening>;
  /** Give an account that has no master password its first one, which opens
   * it. */
  setMasterPassword(
    password: string,
    isRemembered: boolean,
  ): Promise<AccountOpening>;
}
