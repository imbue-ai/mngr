// The account signed in to this browser, as the connector that served the
// page answers it. The web shows one account: the browser session's.
//
// A read asks who is signed in and nothing else. The account's plan and its
// usage are another read (`/account`), which the connector answers from
// several services, and which a read of the session does not wait for.

import { connectorFailureOf } from "../../connector/failure";
import { outcomeOf, requestJson } from "../../result";
import type { Fetcher, RequestOutcome, RequestResult } from "../../result";

const HTTP_UNAUTHORIZED = 401;
// The accounts pages' own read of the browser session, which the connector
// answers from the session alone.
const IDENTITY_PATH = "/accounts/api/me";
const SIGN_OUT_PATH = "/accounts/api/signout";
const SIGN_IN_PATH = "/login";
// The accounts pages' wait for an emailed verification link to be followed
// (apps/remote_service_connector/frontend/src/journey/VerificationPages.ts).
const VERIFY_EMAIL_PATH = "/check-inbox";
// What asks the sign-in page for its choice of account
// (apps/remote_service_connector/frontend/src/flow.ts reads it).
const CHOOSE_ACCOUNT_PARAMETER = "choose=1";
/** The accounts pages' download page of the desktop app
 * (`DOWNLOAD_PAGE_PATH` in apps/remote_service_connector/frontend/src/flow.ts). */
export const DESKTOP_DOWNLOAD_PATH = "/downloads";

/** Who is signed in to the browser. */
export interface SessionAccount {
  readonly user_id: string;
  readonly email: string;
  /** Whether the address was shown to be the account owner's. */
  readonly is_email_verified: boolean;
  readonly display_name: string | null;
  readonly profile_picture_url: string | null;
}

export type SessionRead =
  | { readonly kind: "SIGNED_IN"; readonly account: SessionAccount }
  | { readonly kind: "SIGNED_OUT" }
  /** The connector did not say either way. */
  | { readonly kind: "UNREACHABLE"; readonly outcome: RequestOutcome };

export interface WebSession {
  /** The account as it was last read; null before the first read, and once
   * the account is signed out. */
  current(): SessionAccount | null;
  /** The signed-in account's id as last read, or "" when none is. */
  accountId(): string;
  read(): Promise<SessionRead>;
  /** End the browser's session with the connector. */
  signOut(): Promise<RequestResult>;
  /** Where signing in happens, which brings the browser back to this page. */
  signInUrl(): string;
  /** Where a page opened at the signed-out address goes on to: the path of
   * this site its `next` names, or the sign-in page when it names none. */
  signedOutContinuationUrl(): string;
  /** Whether the page was opened at the address a sign-out on the accounts
   * pages passes through, so that this origin's keys are forgotten too. */
  isSignedOutLanding(): boolean;
  /** Where the account's emailed verification link is waited for, which
   * brings the browser back to this page once it was followed. */
  verifyEmailUrl(): string;
  /** The sign-in page as it asks which account to go on as, while this one
   * is still signed in: this one, or another the browser is then signed in
   * to instead. It brings the browser back to this page. */
  chooseAccountUrl(): string;
  /** Call `listener` each time a read finds the account changed: signed in,
   * signed out, or its name or picture moved. */
  onChanged(listener: () => void): () => void;
}

export interface WebSessionOptions {
  /** The path and query of the page, which a sign-in comes back to. */
  readonly currentAddress?: () => string;
  /** The path a sign-out on the accounts pages passes through; none when
   * left out. */
  readonly signedOutLandingPath?: string;
  /** Called when a read answers another account than the one read before:
   * the browser's session changed hands under the open page (a sign-out and
   * a sign-in from another tab). */
  readonly onAccountReplaced?: () => void;
}

function pageAddress(): string {
  return window.location.pathname + window.location.search;
}

/** A sentence for a session read that failed. */
export function sessionFailureSentence(outcome: RequestOutcome): string {
  if (outcome.status === 0)
    return "Imbue Studio could not be reached. Check your connection, then try again.";
  return (
    connectorFailureOf(outcome).message ||
    `Imbue Studio could not read your account (HTTP ${outcome.status}).`
  );
}

// What a `next` value is resolved against to see where it points. No page is
// served from it, so a value that resolves there points at this site.
const NEXT_PROBE_ORIGIN = "https://next.invalid";
const NEXT_PARAMETER = "next";

/** `candidate` when it is a path of this site, else null. The URL parser is
 * asked where it points, because it drops tabs and newlines and reads a
 * backslash as a slash before it decides: "/\t/host" starts with one slash
 * and still names another site. */
function sameSitePathOrNull(candidate: string | null): string | null {
  if (candidate === null || !candidate.startsWith("/")) return null;
  let resolved: URL;
  try {
    resolved = new URL(candidate, NEXT_PROBE_ORIGIN);
  } catch {
    return null;
  }
  return resolved.origin === NEXT_PROBE_ORIGIN ? candidate : null;
}

/** The path of an address, without its query and with no slash at its end. */
function pathOf(address: string): string {
  const path = address.split("?")[0];
  return path.length > 1 && path.endsWith("/") ? path.slice(0, -1) : path;
}

function textOrNull(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

/** The account an answer names, or null for an answer that names none. */
function sessionAccountOf(body: unknown): SessionAccount | null {
  if (typeof body !== "object" || body === null) return null;
  const answer = body as Record<string, unknown>;
  if (typeof answer["user_id"] !== "string" || answer["user_id"] === "")
    return null;
  return {
    user_id: answer["user_id"],
    email: typeof answer["email"] === "string" ? answer["email"] : "",
    is_email_verified: answer["email_verified"] === true,
    display_name: textOrNull(answer["display_name"]),
    profile_picture_url: textOrNull(answer["profile_picture_url"]),
  };
}

export function createWebSession(
  fetcher: Fetcher,
  options: WebSessionOptions = {},
): WebSession {
  const listeners = new Set<() => void>();
  let account: SessionAccount | null = null;
  let fingerprint = "";

  function take(next: SessionAccount | null): void {
    const isReplaced =
      account !== null && next !== null && next.user_id !== account.user_id;
    account = next;
    const nextFingerprint = next === null ? "" : JSON.stringify(next);
    if (nextFingerprint === fingerprint) return;
    fingerprint = nextFingerprint;
    for (const listener of [...listeners]) listener();
    if (isReplaced) options.onAccountReplaced?.();
  }

  return {
    current: () => account,
    accountId: () => account?.user_id ?? "",
    async read() {
      const answered = await requestJson(fetcher, IDENTITY_PATH);
      if (!answered.ok) {
        if (answered.status !== HTTP_UNAUTHORIZED)
          return { kind: "UNREACHABLE", outcome: answered };
        take(null);
        return { kind: "SIGNED_OUT" };
      }
      const named = sessionAccountOf(answered.body);
      // An answer that names no account says neither that one is signed in
      // nor that none is.
      if (named === null)
        return { kind: "UNREACHABLE", outcome: outcomeOf(answered) };
      take(named);
      return { kind: "SIGNED_IN", account: named };
    },
    async signOut() {
      const result = await requestJson(fetcher, SIGN_OUT_PATH, {
        method: "POST",
      });
      if (result.ok) take(null);
      return result;
    },
    signInUrl: () =>
      `${SIGN_IN_PATH}?next=${encodeURIComponent((options.currentAddress ?? pageAddress)())}`,
    signedOutContinuationUrl: () =>
      sameSitePathOrNull(
        new URLSearchParams(
          (options.currentAddress ?? pageAddress)().split("?")[1] ?? "",
        ).get(NEXT_PARAMETER),
      ) ?? SIGN_IN_PATH,
    isSignedOutLanding: () =>
      options.signedOutLandingPath !== undefined &&
      pathOf((options.currentAddress ?? pageAddress)()) ===
        options.signedOutLandingPath,
    verifyEmailUrl: () =>
      `${VERIFY_EMAIL_PATH}?next=${encodeURIComponent((options.currentAddress ?? pageAddress)())}`,
    chooseAccountUrl: () =>
      `${SIGN_IN_PATH}?${CHOOSE_ACCOUNT_PARAMETER}&next=${encodeURIComponent((options.currentAddress ?? pageAddress)())}`,
    onChanged(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
  };
}
