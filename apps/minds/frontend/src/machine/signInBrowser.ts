// Which browser a sign-in runs in, on a client whose sign-in is finished in a
// sandbox: the browser the sandbox streams, or the one the owner runs the
// client in (specs/web-own-browser-sign-in/spec.md, section 4.2). A sign-in
// that is a plain OAuth redirect opens its login page in a new tab of the
// owner's browser, where they are logged in already and have their password
// manager and passkeys, and the sandbox only exchanges the code.

import type { CatalogService, SignInMethod } from "../platform/machine/operations";

export const SIGN_IN_BROWSERS = ["SANDBOX", "OWN"] as const;

export type SignInBrowser = (typeof SIGN_IN_BROWSERS)[number];

/** The services whose sign-in is known not to work in the owner's own
 * browser, though their catalog entry says it runs in a system browser. One
 * belongs here when its login cannot be made to return through the page Imbue
 * Studio hosts for redirects and latchkey's default callback path, which is
 * the one path a callback is handed to in a sandbox. */
export const OWN_BROWSER_EXCLUDED_SERVICES: ReadonlySet<string> = new Set([
  // Ramp's login redirects to a loopback address and a path of its own,
  // whatever preparation it is given.
  "ramp",
  // The OAuth client Imbue Studio has for Google is a desktop client, which
  // Google lets redirect to a loopback address alone.
  // CLEANUP: take the Google services off this list, and the refusal out of
  // `build_sign_in_preparation` in libs/mngr_latchkey, once a sign-in can be
  // handed a Google OAuth client that may redirect to the page Imbue Studio
  // hosts for redirects, whose secret is kept out of the repository (P-D7 of
  // specs/web-own-browser-sign-in/spec.md).
  "google-analytics",
  "google-calendar",
  "google-docs",
  "google-drive",
  "google-gmail",
  "google-people",
  "google-sheets",
  "google-slides",
]);

export interface SignInBrowserQuestion {
  /** The browsers the sandbox said it runs a sign-in in. */
  readonly offeredBrowsers: readonly string[];
  /** The service, as the catalog of the workspace's machine lists it. */
  readonly service: Pick<CatalogService, "name" | "sign_in">;
  /** Whether the sign-in is of another account of a service that has one.
   * The owner's browser is logged in to the account it has, so another
   * account is signed in to in an empty browser. */
  readonly isNewAccount: boolean;
  /** The way to sign in that was asked for in place of the service's own.
   * A method is run in the sandbox's browser. */
  readonly method: SignInMethod | null;
}

export function signInBrowserFor(question: SignInBrowserQuestion): SignInBrowser {
  const { offeredBrowsers, service, isNewAccount, method } = question;
  const isOwn =
    offeredBrowsers.includes("OWN") &&
    service.sign_in.is_system_browser_supported &&
    !isNewAccount &&
    method === null &&
    !OWN_BROWSER_EXCLUDED_SERVICES.has(service.name);
  return isOwn ? "OWN" : "SANDBOX";
}
