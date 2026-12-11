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
 * - `DESKTOP_TOO_OLD`: the account is signed in and verified, and was used
 *   recently from an Imbue Studio desktop older than `minimumDesktopVersion`,
 *   which the web needs every computer of the account to run so that they
 *   all understand the same workspaces. `blockingClients` are those
 *   desktops, the most recently used first. Reading again is what opens it,
 *   once they have updated.
 * - `DESKTOP_REQUIRED`: the account is signed in and verified, was created
 *   before the web was open, and no desktop of it has been seen at
 *   `minimumDesktopVersion` or later. Reading again is what opens it, once
 *   one has run.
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
      readonly kind: "DESKTOP_TOO_OLD";
      readonly minimumDesktopVersion: string;
      readonly blockingClients: readonly BlockingDesktop[];
    }
  | {
      readonly kind: "DESKTOP_REQUIRED";
      readonly minimumDesktopVersion: string;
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

/** A desktop the account was used from that keeps the web closed to it. */
export interface BlockingDesktop {
  /** The desktop's release, e.g. "0.10.8". */
  readonly version: string;
  /** When the account was last used from it, as an RFC 3339 time. */
  readonly lastSeenAt: string;
}

export interface AccountAccessGate {
  read(): Promise<AccountAccess>;
}

/** The route a sign-out on the connector's accounts pages sends the browser
 * through, so that a platform which keeps an account's keys in the page's
 * own storage forgets them. The connector names the same path
 * (`_WEB_BUILD_SIGNED_OUT_PATH` in its accounts_web.py), so the two move
 * together. A page that is still signed in there shows its home page. */
export const SIGNED_OUT_ROUTE = "/signed-out";
