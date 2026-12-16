// The web client's callback address, where the redirect of a sign-in that
// ran in the owner's own browser ends
// (specs/web-own-browser-sign-in/spec.md, section 4.5). The page Imbue Studio
// hosts for redirects forwards the provider's callback here, in the
// address's fragment, which a browser sends to no server.
//
// The address is visited in the tab the owner logged in with, which is not
// the tab that waits for the sign-in. So it asks for no account and calls
// nothing: it leaves the callback where the waiting tab finds it, and says
// that the tab can go.

import { removeOldSignInCallbacks, stateOfCallback, writeSignInCallback } from "./callbackEntries";
import type { CallbackStorage } from "./callbackEntries";

/** The route of the callback address, under the path the page is served at.
 * The connector's deploy names the same path
 * (`WEB_BUILD_SIGN_IN_CALLBACK_PATH` in its accounts_web.py), and
 * `sign-in-callback-cases.json` at the front end's root holds the two equal. */
export const SIGN_IN_CALLBACK_ROUTE = "/sign-in-callback";

export const NO_SIGN_IN_TO_FINISH_SENTENCE = "There is no sign-in to finish here.";
export const SIGN_IN_CALLBACK_KEPT_SENTENCE =
  "You're almost done. Go back to the Imbue Studio tab to finish. You can close this tab.";
export const SIGN_IN_CALLBACK_NOT_KEPT_SENTENCE =
  "This browser keeps no storage for Imbue Studio, so the sign-in can't be finished here.";

export interface SignInCallbackPageDeps {
  readonly routePrefix: string;
  readonly path: string;
  /** The fragment of the page's address, with or without its "#". */
  readonly fragment: string;
  readonly storage: CallbackStorage | null;
  readonly now: () => number;
  /** Takes the fragment out of the address the browser shows and remembers. */
  readonly removeFragment: () => void;
  /** Closes the tab, which a browser may refuse. */
  readonly closeTab: () => void;
}

/** Act on a visit of the callback address, and answer the sentence the page
 * shows in place of the app. Null for any other address. */
export function finishSignInCallback(deps: SignInCallbackPageDeps): string | null {
  if (deps.path !== `${deps.routePrefix}${SIGN_IN_CALLBACK_ROUTE}`) return null;
  const now = deps.now();
  if (deps.storage !== null) removeOldSignInCallbacks(deps.storage, now);
  const parameters = deps.fragment.startsWith("#") ? deps.fragment.slice(1) : deps.fragment;
  const state = stateOfCallback(parameters);
  if (state === null) return NO_SIGN_IN_TO_FINISH_SENTENCE;
  const isKept =
    deps.storage !== null && writeSignInCallback(deps.storage, state, { parameters, receivedAt: now });
  deps.removeFragment();
  if (!isKept) return SIGN_IN_CALLBACK_NOT_KEPT_SENTENCE;
  deps.closeTab();
  return SIGN_IN_CALLBACK_KEPT_SENTENCE;
}
