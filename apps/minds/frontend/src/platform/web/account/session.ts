// The account signed in to this browser, as the connector that served the
// page answers it. The web shows one account: the browser session's.

import { connectorFailureOf } from "../../connector/failure";
import { requestJson } from "../../result";
import type { Fetcher, RequestOutcome, RequestResult } from "../../result";
import { createMachineRoutes } from "../lifecycle/machines";
import type { AccountInfo } from "../lifecycle/machines";

const HTTP_UNAUTHORIZED = 401;
const SIGN_OUT_PATH = "/accounts/api/signout";
const SIGN_IN_PATH = "/login";
// What asks the sign-in page for its choice of account
// (apps/remote_service_connector/frontend/src/flow.ts reads it).
const CHOOSE_ACCOUNT_PARAMETER = "choose=1";

export type SessionRead =
  | { readonly kind: "SIGNED_IN"; readonly account: AccountInfo }
  | { readonly kind: "SIGNED_OUT" }
  /** The connector did not say either way. */
  | { readonly kind: "UNREACHABLE"; readonly outcome: RequestOutcome };

export interface WebSession {
  /** The account as it was last read; null before the first read, and once
   * the account is signed out. */
  current(): AccountInfo | null;
  /** The signed-in account's id as last read, or "" when none is. */
  accountId(): string;
  read(): Promise<SessionRead>;
  /** End the browser's session with the connector. */
  signOut(): Promise<RequestResult>;
  /** Where signing in happens, which brings the browser back to this page. */
  signInUrl(): string;
  /** The sign-in page as it asks which account to go on as, while this one
   * is still signed in: this one, or another the browser is then signed in
   * to instead. It brings the browser back to this page. */
  chooseAccountUrl(): string;
  /** Call `listener` each time a read finds the account changed: signed in,
   * signed out, or its name or plan moved. */
  onChanged(listener: () => void): () => void;
}

export interface WebSessionOptions {
  /** The path and query of the page, which a sign-in comes back to. */
  readonly currentAddress?: () => string;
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

export function createWebSession(
  fetcher: Fetcher,
  options: WebSessionOptions = {},
): WebSession {
  const machines = createMachineRoutes(fetcher);
  const listeners = new Set<() => void>();
  let account: AccountInfo | null = null;
  let fingerprint = "";

  function take(next: AccountInfo | null): void {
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
      const answered = await machines.account();
      if (answered.ok) {
        take(answered.body);
        return { kind: "SIGNED_IN", account: answered.body };
      }
      if (answered.status === HTTP_UNAUTHORIZED) {
        take(null);
        return { kind: "SIGNED_OUT" };
      }
      return { kind: "UNREACHABLE", outcome: answered };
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
