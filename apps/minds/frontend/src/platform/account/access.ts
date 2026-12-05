// What stands between a page and the account it is for.
//
// A platform whose pages are served with their accounts already open (the
// desktop, where the local backend holds every account's keys) answers that
// nothing does. A platform that holds one account's key in the page itself
// answers with what does.

/** - `OPEN`: nothing stands in the way. `accountId` is the one account the
 *   platform shows, or null where the page was told its account some other
 *   way.
 * - `SIGNED_OUT`: no account is signed in. `signInUrl` is where signing in
 *   happens, and brings the browser back to this page.
 * - `UNVERIFIED`: the account is signed in and the address it signed up
 *   with has yet to be verified. `verifyUrl` is the page that waits for the
 *   emailed link to be followed, and brings the browser back to this page.
 * - `LOCKED`: the account is signed in, has a master password, and its data
 *   key is not held here. Entering the password
 *   (`account.masterPassword.unlock`) is what opens it.
 * - `MASTER_PASSWORD_REMOVED`: the account is signed in, this browser has
 *   seen a master password for it, and Imbue Studio's servers now answer
 *   that it has none. Confirming that
 *   (`account.masterPassword.confirmRemoval`) is what opens it.
 * - `UNREACHABLE`: the account could not be asked about. */
export type AccountAccess =
  | { readonly kind: "OPEN"; readonly accountId: string | null }
  | { readonly kind: "SIGNED_OUT"; readonly signInUrl: string }
  | {
      readonly kind: "UNVERIFIED";
      readonly email: string;
      readonly verifyUrl: string;
    }
  | {
      readonly kind: "LOCKED";
      readonly accountId: string;
      readonly email: string;
    }
  | {
      readonly kind: "MASTER_PASSWORD_REMOVED";
      readonly accountId: string;
      readonly email: string;
    }
  | { readonly kind: "UNREACHABLE"; readonly detail: string };

export interface AccountAccessGate {
  read(): Promise<AccountAccess>;
}
