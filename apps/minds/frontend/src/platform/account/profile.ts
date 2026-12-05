// An account's own display name and profile picture, changed at the connector:
// the same code on every platform. A platform supplies how the connector is
// reached as an account, and how it reads the account's identity again, so
// that what it shows of the account follows the change.

import type { ConnectorProfile, OwnProfile } from "../connector/profile";
import type { ClientResult } from "../result";

export type { OwnProfile } from "../connector/profile";

// An account with no session is answered as the desktop's pass-through answers
// one it does not know, which every reader of a connector failure reads as not
// signed in.
const NOT_SIGNED_IN_FAILURE = {
  ok: false,
  status: 404,
  body: { error: "This account is not signed in on this computer.", code: "UNKNOWN_ACCOUNT" },
  answeredBy: "backend",
} as const;

export interface AccountProfile {
  /** Set the account's display name; null clears it. */
  setDisplayName(accountId: string, displayName: string | null): Promise<ClientResult<OwnProfile>>;
  /** Replace the account's picture with these bytes, whose type names the image's media type. */
  setPicture(accountId: string, picture: Blob): Promise<ClientResult<OwnProfile>>;
  removePicture(accountId: string): Promise<ClientResult<OwnProfile>>;
}

export interface AccountProfileDeps {
  /** The connector's profile operations as an account; null for an account
   * that has no session with it. */
  readonly connector: (accountId: string) => ConnectorProfile | null;
  /** Read the account's identity again, since it changed; rejects when it
   * could not be read. */
  readonly identityChanged: (accountId: string) => Promise<unknown>;
}

export function createAccountProfile(deps: AccountProfileDeps): AccountProfile {
  async function change(
    accountId: string,
    send: (connector: ConnectorProfile) => Promise<ClientResult<OwnProfile>>,
  ): Promise<ClientResult<OwnProfile>> {
    const connector = deps.connector(accountId);
    if (connector === null) return NOT_SIGNED_IN_FAILURE;
    const changed = await send(connector);
    // Not waited for: the change is saved, and the page shows what the
    // connector answered. A read that fails leaves the old name on show until
    // the platform's next read of the account.
    if (changed.ok) {
      void deps.identityChanged(accountId).catch((error: unknown) => {
        console.error("Failed to read the identity of account", accountId, "again", error);
      });
    }
    return changed;
  }

  return {
    setDisplayName: (accountId, displayName) =>
      change(accountId, (connector) => connector.setDisplayName(displayName)),
    setPicture: (accountId, picture) => change(accountId, (connector) => connector.setPicture(picture)),
    removePicture: (accountId) => change(accountId, (connector) => connector.removePicture()),
  };
}
