// An account's master password, which is optional. An account with none
// seals under a key that every device it signs in to is handed, and under it
// only the keys of its Imbue Cloud workspaces sync. An account with one seals
// under a key that only the password unwraps, which is what keeps everything
// else it syncs out of Imbue's reach, and each device asks for the password
// once.
//
// Every method names the account, and both platforms answer in the one shape
// and refuse in the one vocabulary below. The desktop asks its local backend,
// which holds each account's keys; the web holds the one signed-in account's
// key in the tab and asks the connector itself.

import type { RequestOutcome } from "../result";

/** Where an account's master password stands on this device.
 *
 * - `NOT_SET`: the account has none.
 * - `SET`: it has one, and the account's key is held here.
 * - `LOCKED`: it has one, which has yet to be entered here.
 * - `REMOVED_ELSEWHERE`: this device knows the account to have one, and
 *   Imbue Studio's servers answer that it has none. It was removed on another
 *   device or reset, or the servers are wrong. Nothing here follows that
 *   answer until the account's owner confirms it (`confirmRemoval`) or sets
 *   a master password again (`set`). */
export type MasterPasswordState =
  "NOT_SET" | "SET" | "LOCKED" | "REMOVED_ELSEWHERE";

export type MasterPasswordRemovalBlockerKind =
  "CONNECTION" | "WORKSPACE" | "DOCUMENT";

/** One thing in an account that only a master password may protect, which
 * keeps the password from being removed. */
export interface MasterPasswordRemovalBlocker {
  readonly kind: MasterPasswordRemovalBlockerKind;
  /** The connection's id, the workspace's id, or another document's
   * `<kind>/<id>`. */
  readonly id: string;
  /** What a page calls it: the connection's alias or the workspace's name
   * where the platform knows one, else what identifies it. */
  readonly name: string;
  /** For a workspace: it was destroyed, and its record is kept, with its
   * backup credentials, until its retention ends. */
  readonly isDestroyed: boolean;
}

export type MasterPasswordStatus =
  | { readonly state: "NOT_SET" }
  | {
      readonly state: "SET";
      /** What stands in the way of removing it; empty when nothing does. */
      readonly removalBlockers: readonly MasterPasswordRemovalBlocker[];
    }
  | { readonly state: "LOCKED" }
  | { readonly state: "REMOVED_ELSEWHERE" };

/** Why an operation on a master password was not carried out.
 *
 * - `PASSWORD_TOO_SHORT`: a new password is shorter than one may be.
 * - `WRONG_PASSWORD`: the password does not unwrap the account's key.
 * - `LOCKED`: the operation needs the account's key, which is not held here.
 * - `KEY_NOT_CURRENT`: the key held here is no longer the account's, because
 *   its master password was set anew or changed elsewhere meanwhile. Of a
 *   removal, also that the default key it sealed under kept being replaced,
 *   and nothing was changed.
 * - `ALREADY_SET`: a first password cannot be set for an account that has one.
 * - `NOT_SET`: the account has no master password to enter, change or remove.
 * - `REMOVAL_BLOCKED`: the account holds what only a master password may
 *   protect.
 * - `BLOBS_KEPT_CHANGING`: the account's records kept changing while its key
 *   was being changed, and nothing was changed.
 * - `DEFAULT_KEY_UNAVAILABLE`: the key of an account with no master password
 *   could not be had from Imbue Studio's servers.
 * - `DAMAGED_KEY_BUNDLE`: the account's stored key is one no password can
 *   unwrap.
 * - `REQUEST_FAILED`: a request the operation needed failed, or the
 *   operation could not be asked for at all. */
export type MasterPasswordRefusalKind =
  | "PASSWORD_TOO_SHORT"
  | "WRONG_PASSWORD"
  | "LOCKED"
  | "KEY_NOT_CURRENT"
  | "ALREADY_SET"
  | "NOT_SET"
  | "REMOVAL_BLOCKED"
  | "BLOBS_KEPT_CHANGING"
  | "DEFAULT_KEY_UNAVAILABLE"
  | "DAMAGED_KEY_BUNDLE"
  | "REQUEST_FAILED";

/** A refusal, with a sentence fit to show as it is. */
export type MasterPasswordRefusal =
  | {
      readonly kind: Exclude<
        MasterPasswordRefusalKind,
        "REMOVAL_BLOCKED" | "REQUEST_FAILED"
      >;
      readonly message: string;
    }
  | {
      readonly kind: "REMOVAL_BLOCKED";
      readonly message: string;
      /** What stands in the way. */
      readonly removalBlockers: readonly MasterPasswordRemovalBlocker[];
    }
  | {
      readonly kind: "REQUEST_FAILED";
      readonly message: string;
      /** The request that failed, as the failure readers take one. */
      readonly outcome: RequestOutcome;
    };

/** What every method answers: what was asked for, or why not. It never
 * rejects. */
export type MasterPasswordResult<T> =
  | { readonly ok: true; readonly value: T }
  | { readonly ok: false; readonly refusal: MasterPasswordRefusal };

export interface AccountMasterPassword {
  /** Where the account's master password stands on this device. */
  read(accountId: string): Promise<MasterPasswordResult<MasterPasswordStatus>>;
  /** Give an account that has none its first one. Afterwards this device
   * holds the account's new key, and its other devices ask for the password. */
  set(accountId: string, password: string): Promise<MasterPasswordResult<null>>;
  /** Change it, with no need of the old one: the device already holds the
   * key. The account's other devices that hold the key keep it. */
  change(
    accountId: string,
    newPassword: string,
  ): Promise<MasterPasswordResult<null>>;
  /** Leave the account with none, which is refused, naming what stands in
   * the way, while it holds anything only a master password may protect. */
  remove(accountId: string): Promise<MasterPasswordResult<null>>;
  /** Enter it on this device. `isRemembered` keeps the key on the device, so
   * that a new tab does not ask again, on a platform that would otherwise
   * hold it for the tab alone. */
  unlock(
    accountId: string,
    password: string,
    isRemembered: boolean,
  ): Promise<MasterPasswordResult<null>>;
  /** Have this device follow the answer that the account's master password
   * was removed: it drops the key it kept, and the account opens here with
   * none. Where the account has one after all, nothing is dropped. */
  confirmRemoval(accountId: string): Promise<MasterPasswordResult<null>>;
}
