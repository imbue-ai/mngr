// What stands between the web's page and its account: the browser session
// with the connector, the verification of the account's email address, the
// other computers the account is used from, and, for an account that has a
// master password, the account's data key, which the tab holds only once the
// password has unwrapped it. An account with no master password opens with no
// question: its key is one the connector hands to its signed-in owner. An
// account this browser has seen a master password for, and for which the
// connector now stores none, opens once its owner has confirmed that it is to
// have none.
//
// A sign-up signs the browser in before its address is verified, and the
// desktop app is handed no session until it is. The page holds itself to the
// same rule: it sends such a browser on to the page that waits for the
// emailed link, and reads nothing of the account meanwhile.
//
// An account used recently from a desktop older than the release the web
// needs is kept out until that desktop updates: such a desktop would undo
// what the web does to a workspace they both manage. The connector keeps the
// record and judges it; the page asks, and draws the answer. An account from
// before the connector kept that record is kept out the same way until one of
// its desktops has been seen on such a release.
//
// A sign-out on the accounts pages cannot reach what this origin's storage
// holds, so it sends the browser through an address of this page. The read
// that finds no session there forgets the keys as any does, and then leaves
// for the page that sign-out would otherwise have ended on, which the address
// names, or for the sign-in page when it names none.

import type { AccountAccess, AccountAccessGate } from "../../account/access";
import type { ConnectorWebAccess } from "../../connector/webAccess";
import type { DataKeyStore } from "./dataKey";
import { sessionFailureSentence } from "./session";
import type { WebSession } from "./session";

const HTTP_UNAUTHORIZED = 401;

export function createWebAccess(
  session: WebSession,
  dataKey: DataKeyStore,
  /** Take the browser to another page of the connector's. */
  leaveFor: (url: string) => void,
  webAccess: ConnectorWebAccess,
  /** Called with what each read answered. */
  onRead: (access: AccountAccess) => void,
): AccountAccessGate {
  async function readAccess(): Promise<AccountAccess> {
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
      if (session.isSignedOutLanding())
        leaveFor(session.signedOutContinuationUrl());
      return { kind: "SIGNED_OUT", signInUrl: session.signInUrl() };
    }
    if (!read.account.is_email_verified) {
      const verifyUrl = session.verifyEmailUrl();
      leaveFor(verifyUrl);
      return { kind: "UNVERIFIED", email: read.account.email, verifyUrl };
    }
    const gate = await webAccess.read();
    if (!gate.ok) {
      // A session revoked since it was read above is a sign-out, as the
      // session read takes it, and not an outage.
      if (gate.status === HTTP_UNAUTHORIZED) {
        await dataKey.forget();
        return { kind: "SIGNED_OUT", signInUrl: session.signInUrl() };
      }
      return { kind: "UNREACHABLE", detail: sessionFailureSentence(gate) };
    }
    if (!gate.body.is_allowed && gate.body.is_current_desktop_required === true)
      return {
        kind: "DESKTOP_REQUIRED",
        minimumDesktopVersion: gate.body.minimum_desktop_version,
      };
    if (!gate.body.is_allowed)
      return {
        kind: "DESKTOP_TOO_OLD",
        minimumDesktopVersion: gate.body.minimum_desktop_version,
        blockingClients: gate.body.blocking_clients.map((client) => ({
          version: client.version,
          lastSeenAt: client.last_seen_at,
        })),
      };
    const accountId = read.account.user_id;
    const loaded = await dataKey.loadForAccount(accountId);
    if (!loaded.ok)
      return { kind: "UNREACHABLE", detail: sessionFailureSentence(loaded) };
    if (loaded.body.key !== null) return { kind: "OPEN", accountId };
    return {
      kind:
        loaded.body.keyState === "REMOVED_ELSEWHERE"
          ? "MASTER_PASSWORD_REMOVED"
          : "LOCKED",
      accountId,
      email: read.account.email,
    };
  }

  return {
    async read(): Promise<AccountAccess> {
      const access = await readAccess();
      onRead(access);
      return access;
    },
  };
}
