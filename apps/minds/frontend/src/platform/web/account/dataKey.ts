// The account's data key in the browser.
//
// An account with no master password seals under its default key, which the
// connector derives and hands to the account's signed-in owner. The tab reads
// it and keeps it in sessionStorage, marked as the default key, and never
// among the keys remembered on the device: reading it again takes only the
// session.
//
// An account with a master password seals under a random key, which the
// connector stores only wrapped under that password (the bundle). The tab
// unwraps it from the password and keeps it in sessionStorage, so a new tab
// asks for the password again. When the user asks for it to be remembered on
// this device, a second copy goes to IndexedDB. The password itself is never
// kept.
//
// Every copy names the account it is for, so a key one account left behind in
// a shared browser is never handed to the account that signs in next. A copy
// of a bundle's key also names the bundle it came from, by its wrapped key.
// A kept key is handed out, sealed under, or wrapped under a new password
// only while it is the account's (`isHeldKeyCurrent`): a master password set
// anew makes a new data key, one that is removed returns the account to its
// default key, and what a tab sealed under the key from before would open
// with no key the account has.
//
// The accounts pages clear both copies by name when the user signs out there
// (apps/remote_service_connector/frontend/src/webChromeKeys.ts), so the names
// stay as they are.
//
// The connector is the one party a master password keeps out, so its answer
// that an account has none is not followed by itself. The browser notes, in
// localStorage, each account it has seen a bundle for, and a key the device
// remembers for an account says the same. When the connector
// then stores none for such an account, the tab keeps what it holds, holds no
// default key, and reads the account as one whose master password was removed
// elsewhere, until the account's owner confirms that it is to have none.

import type { components } from "../../../generated/connector";
import { connectorResult, createConnectorApi } from "../../connector/api";
import { connectorFailureOf } from "../../connector/failure";
import type { ClientResult, Fetcher, RequestOutcome } from "../../result";
import type { AccountKeyState } from "./recordChanges";
import {
  buildRekeyRequest,
  findRemovalBlockers,
  hasSealedBlobKeys,
  rekeyUntilAccepted,
} from "./rekey";
import type { SealedBlobKeys } from "./rekey";
import { openRememberedKeys } from "./rememberedKeys";
import type { KeyValueStore } from "./rememberedKeys";
import {
  base64ToBytes,
  bytesToBase64,
  generateDek,
  KEY_LENGTH_BYTES,
  keyCheckOf,
  keyCheckOfBundle,
  MalformedCiphertextError,
  normalizePassword,
  unwrapBundle,
  wrapDekToBundle,
  WrongPasswordOrCorruptDataError,
} from "./secretbox";
import type { KeyBundle } from "./secretbox";

const SESSION_KEY = "minds-web-dek";
const PROTECTED_MARK_PREFIX = "minds-web-master-password-seen:";
const PROTECTED_MARK = "1";
const NO_BUNDLE_STATUS = 404;
const REFUSED_STATUS = 409;
const BUNDLE_CHANGED_CODE = "bundle_changed";
const DEFAULT_KEY_UNAVAILABLE_CODE = "default_key_unavailable";
const FIRST_KEY_EPOCH = 1;

/** The least a new master password may have, counted in Unicode code points
 * of its normalized form. A shorter one set before this rule keeps unlocking
 * until it is changed. */
export const MASTER_PASSWORD_MIN_CODE_POINTS = 8;

type StorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;

/** Why an operation on the data key did not happen. */
export type DataKeyFailure =
  | { readonly kind: "PASSWORD_TOO_SHORT" }
  | { readonly kind: "WRONG_PASSWORD" }
  /** The account has a master password, and this tab does not hold its key. */
  | { readonly kind: "LOCKED" }
  /** The key this tab held is no longer the account's: its master password
   * was set anew, or changed meanwhile, somewhere else. */
  | { readonly kind: "KEY_NOT_CURRENT" }
  /** The default key a removal sealed under was replaced under every request
   * it built. The key this tab holds is still the account's. */
  | { readonly kind: "DEFAULT_KEY_KEPT_CHANGING" }
  /** The account has a master password, so none can be set as its first. */
  | { readonly kind: "ALREADY_SET" }
  /** The account has no master password to enter, change or remove. */
  | { readonly kind: "NOT_SET" }
  /** The account holds what only a master password may protect. */
  | { readonly kind: "REMOVAL_BLOCKED"; readonly blockers: SealedBlobKeys }
  /** The account's sealed blobs kept moving while its key was being changed. */
  | { readonly kind: "BLOBS_KEPT_CHANGING" }
  /** The connector cannot answer the account's default key. */
  | { readonly kind: "DEFAULT_KEY_UNAVAILABLE" }
  /** The stored key cannot be unwrapped with any password. */
  | { readonly kind: "DAMAGED_KEY_BUNDLE" }
  | { readonly kind: "REQUEST_FAILED"; readonly outcome: RequestOutcome };

export type DataKeyResult =
  | { readonly ok: true }
  | { readonly ok: false; readonly failure: DataKeyFailure };

export interface DataKeyStoreOptions {
  /** Where the tab's copy is kept; `sessionStorage` when left out. */
  session?: StorageLike;
  /** Where the browser notes the accounts it has seen a master password
   * for; `localStorage` when left out. */
  seen?: StorageLike;
  /** Opens the store of remembered keys; this origin's IndexedDB when left out. */
  openRemembered?: () => Promise<KeyValueStore>;
}

/** What one read of an account's stored bundle says of its key: which state
 * the account is in, and the account's key as this tab holds it afterwards.
 * An account with a master password whose key the tab does not hold is
 * locked. `REMOVED_ELSEWHERE` is an account this browser has seen a master
 * password for, for which the connector now stores none: the tab holds no
 * key it may seal under until that is confirmed (`confirmRemoval`). */
export type AccountKeyReading =
  | { readonly keyState: "DEFAULT"; readonly key: Uint8Array }
  | { readonly keyState: "PROTECTED"; readonly key: Uint8Array | null }
  | { readonly keyState: "REMOVED_ELSEWHERE"; readonly key: null };

/** The key a tab holds, with the account it is for and which of the
 * account's keys it is. */
export interface HeldAccountKey {
  readonly userId: string;
  readonly key: Uint8Array;
  readonly keyState: AccountKeyState;
}

/** The account's key for something about to be sealed under it. */
export interface CheckedSealingKey {
  /** The account the key is for, which what is sealed under it names. */
  readonly userId: string;
  readonly key: Uint8Array;
  /** The key's check value, as base64, which a write that carries a blob
   * sealed under the key names it by. */
  readonly keyCheck: string;
  /** Which of its two states the account is in, by which the sealing rule
   * says what may be sealed under the key at all. */
  readonly keyState: AccountKeyState;
}

/** Whether the key a refused write was sealed under was the default key of
 * an account with no master password, and the account's key is now another
 * default key: the connector's secret was rotated, and the write is worth
 * making again under the new key. */
export function isDefaultKeyReplaced(
  refused: CheckedSealingKey,
  now: CheckedSealingKey,
): boolean {
  return (
    refused.keyState === "DEFAULT" &&
    now.keyState === "DEFAULT" &&
    now.keyCheck !== refused.keyCheck
  );
}

/** Answers the account's data key for something about to be sealed under it:
 * the key this browser holds once the bundle the connector stores now has
 * been read and the key is the account's, null where it holds none that is,
 * or the read that failed. What is sealed under a key opens with no other,
 * and a tab left open while the master password was set anew or removed
 * elsewhere still holds the key from before. */
export type SealingKey = () => Promise<ClientResult<CheckedSealingKey | null>>;

/** The account's data key as this browser holds it, and the operations on
 * the master password that protects it. */
export interface DataKeyStore {
  /** The key this tab holds for `userId`; null when it holds none, or holds
   * one another account was unlocked with. The browser's session can become
   * another account's under an open tab, and that account is never handed
   * the key of the one before. */
  currentFor(userId: string): Uint8Array | null;
  /** Which of the account's keys that is: its default key, the key of a
   * bundle, or none. It is the tab's own account of it, with nothing read. */
  keyStateFor(userId: string): AccountKeyState | null;
  /** The key the tab holds for `userId` with which of the account's keys it
   * is, for reading what is sealed under it; null when it holds none, and
   * while the connector stores no master password for an account this
   * browser has seen one for. */
  heldKeyFor(userId: string): HeldAccountKey | null;
  /** That key with its check value, for something about to be sealed under
   * it by a caller whose write the connector holds to the key it names:
   * nothing is read, so a key that is no longer the account's is found by
   * the connector's refusal of the write. */
  heldSealingKeyFor(userId: string): Promise<CheckedSealingKey | null>;
  /** Read the account's key state as the page does when it loads. With no
   * stored bundle, the default key is read from the connector and held,
   * unless this browser has seen a master password for the account: the read
   * then answers `REMOVED_ELSEWHERE`, reads no default key, and leaves what
   * the tab and the device hold as it is (`confirmRemoval`). With a stored
   * bundle, the key the tab holds, or else the one the device remembers, is
   * kept when it is the stored bundle's key, and the tab is otherwise left
   * holding none. The tab's copy is dropped on the way when it is another
   * account's. */
  loadForAccount(userId: string): Promise<ClientResult<AccountKeyReading>>;
  /** The same read, for something about to be sealed. A default key the tab
   * already holds is taken as current for as long as no bundle is stored,
   * and is not read again here. A rotation of the connector's secret replaces
   * it all the same: the connector then refuses what was sealed under it,
   * and `loadForAccount` reads it again. */
  sealingKeyFor(
    userId: string,
  ): Promise<ClientResult<CheckedSealingKey | null>>;
  /** Forget every key this browser holds: the tab's, and every account's
   * remembered one. Signing out and locking the device both mean all of
   * them. */
  forget(): Promise<void>;
  /** Unwrap the account's key with its master password and hold it.
   * `isRemembered` keeps a copy on this device, and drops the one it kept
   * when false. A stored bundle that carries no check value is stored again
   * with the value added, on the condition that it is still the stored one. */
  unlock(
    userId: string,
    password: string,
    isRemembered: boolean,
  ): Promise<DataKeyResult>;
  /** Give an account that has no master password one: a new random key,
   * wrapped under it, with the parts of the account's Imbue Cloud records,
   * which are what it had sealed under its default key, sealed again under
   * the new key in the same request. The default key is read from the
   * connector for each request the set builds. A tab that kept the key of a
   * master password the connector no longer stores tries that key on every
   * blob, so what it opens is kept. */
  setPassword(userId: string, password: string): Promise<DataKeyResult>;
  /** Wrap the key this tab holds for the account under a new master
   * password, with no need of the old one: the tab that holds the key has
   * already been unlocked with it. The key itself, and so everything
   * encrypted under it, stays as it is, and the account's other clients that
   * hold it keep it. Refused when the stored bundle is no longer the one
   * that wraps the tab's key. */
  changePassword(userId: string, newPassword: string): Promise<DataKeyResult>;
  /** Leave the account with no master password, with what it holds sealed
   * again under its default key, which is read from the connector for each
   * request the removal builds. Refused, naming what stands in the way,
   * while the account holds anything only a master password may protect, and
   * as `DEFAULT_KEY_KEPT_CHANGING` when the default key was replaced under
   * every request it built. */
  removePassword(userId: string): Promise<DataKeyResult>;
  /** Follow the connector's answer that an account this browser has seen a
   * master password for has none, on the word of the account's owner. The
   * browser then drops the key it kept and holds the account's default key.
   * Where the connector stores a bundle after all, or cannot answer the
   * default key, nothing is dropped. */
  confirmRemoval(userId: string): Promise<DataKeyResult>;
}

interface HeldKey {
  userId: string;
  dek: Uint8Array;
  /** The wrapped key of the bundle this key came from; null for the
   * account's default key, which comes from none. */
  wrappedDek: string | null;
}

/** A kept key that is the stored bundle's, with the bundle its copy names. */
interface KeptBundleKey {
  key: Uint8Array;
  namedWrappedDek: string;
}

function rememberedNameFor(userId: string): string {
  return `dek:${userId}`;
}

function rememberedBundleNameFor(userId: string): string {
  return `dek-bundle:${userId}`;
}

/** The key a kept entry holds as base64; null for an entry that holds none. */
function keyOfStored(encoded: string): Uint8Array | null {
  try {
    return base64ToBytes(encoded);
  } catch {
    return null;
  }
}

/** A tab's kept entry. One that names neither a bundle nor the default key
 * cannot be told from a key the account no longer uses, so it is no entry. */
function parseHeldKey(stored: string): HeldKey | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(stored);
  } catch {
    return null;
  }
  if (typeof parsed !== "object" || parsed === null) return null;
  const {
    user_id: userId,
    dek,
    wrapped_dek: wrappedDek,
    is_default_key: isDefaultKey,
  } = parsed as {
    user_id?: unknown;
    dek?: unknown;
    wrapped_dek?: unknown;
    is_default_key?: unknown;
  };
  if (typeof userId !== "string" || typeof dek !== "string") return null;
  const key = keyOfStored(dek);
  if (key === null) return null;
  if (typeof wrappedDek === "string") return { userId, dek: key, wrappedDek };
  return isDefaultKey === true ? { userId, dek: key, wrappedDek: null } : null;
}

export function isSameKey(left: Uint8Array, right: Uint8Array): boolean {
  return (
    left.length === right.length &&
    left.every((byte, index) => byte === right[index])
  );
}

/** Whether a password may be set as a new master password: it is counted in
 * Unicode code points, in the form a key is derived from, with nothing
 * trimmed. */
export function isNewMasterPasswordLongEnough(password: string): boolean {
  return (
    Array.from(normalizePassword(password)).length >=
    MASTER_PASSWORD_MIN_CODE_POINTS
  );
}

/** Whether a key a client holds is the account's data key, given the bundle
 * the connector stores.
 *
 * `heldWrappedDek` is the wrapped key of the bundle the held key came from,
 * or null for a key that came from none. `storedBundle` is the bundle the
 * connector stores now, or null when it stores none. `defaultKey` is the
 * account's default key, or null when it has not been read.
 *
 * With no bundle stored, the account's key is the default key. With one, it
 * is the key the bundle wraps, which is read from the bundle's key check
 * value. A bundle that carries none (one a released desktop stored) is taken
 * to wrap the held key exactly when it is the bundle that key came from. A
 * key that came from no bundle is never a stored bundle's. */
export async function isHeldKeyCurrent(
  heldKey: Uint8Array,
  heldWrappedDek: string | null,
  storedBundle: KeyBundle | null,
  defaultKey: Uint8Array | null,
): Promise<boolean> {
  if (storedBundle === null)
    return (
      heldWrappedDek === null &&
      defaultKey !== null &&
      isSameKey(heldKey, defaultKey)
    );
  if (heldWrappedDek === null) return false;
  const storedKeyCheck = keyCheckOfBundle(storedBundle);
  if (storedKeyCheck !== null)
    return (await keyCheckOf(heldKey)) === storedKeyCheck;
  return heldWrappedDek === storedBundle.wrapped_dek;
}

function failed(
  kind: Exclude<DataKeyFailure["kind"], "REMOVAL_BLOCKED" | "REQUEST_FAILED">,
): DataKeyResult {
  return { ok: false, failure: { kind } };
}

function requestFailed(outcome: RequestOutcome): DataKeyResult {
  return { ok: false, failure: { kind: "REQUEST_FAILED", outcome } };
}

/** Whether a failed read says the connector cannot answer the account's
 * default key at all. */
export function isDefaultKeyUnavailable(outcome: RequestOutcome): boolean {
  return connectorFailureOf(outcome).code === DEFAULT_KEY_UNAVAILABLE_CODE;
}

function isRefusedAs(outcome: RequestOutcome, code: string): boolean {
  return (
    outcome.status === REFUSED_STATUS &&
    connectorFailureOf(outcome).code === code
  );
}

/** The data key store of this browser. `fetcher` reaches the connector as
 * the signed-in account. */
export function createDataKeyStore(
  fetcher: Fetcher,
  options: DataKeyStoreOptions = {},
): DataKeyStore {
  const api = createConnectorApi(fetcher);
  const session = (): StorageLike => options.session ?? sessionStorage;
  const seen = (): StorageLike => options.seen ?? localStorage;
  const openRemembered = options.openRemembered ?? openRememberedKeys;
  let cached: HeldKey | null = null;
  // The account whose stored bundle was last read as gone while this browser
  // has seen one for it. What the tab holds for it is then not handed out.
  let removedElsewhereUserId: string | null = null;
  // How many times this store has changed what the connector stores as the
  // account's bundle. A read of the stored bundle that one of them overtook
  // answered what was stored before it.
  let storedBundleCount = 0;

  function dropHeld(): void {
    cached = null;
    session().removeItem(SESSION_KEY);
  }

  // An entry that names no account, or holds no key, is nobody's, so it is
  // dropped.
  function held(): HeldKey | null {
    if (cached !== null) return cached;
    const stored = session().getItem(SESSION_KEY);
    if (stored === null) return null;
    cached = parseHeldKey(stored);
    if (cached === null) dropHeld();
    return cached;
  }

  function heldFor(userId: string): HeldKey | null {
    const inTab = held();
    return inTab !== null && inTab.userId === userId ? inTab : null;
  }

  function hold(
    userId: string,
    dek: Uint8Array,
    wrappedDek: string | null,
  ): void {
    cached = { userId, dek, wrappedDek };
    if (removedElsewhereUserId === userId) removedElsewhereUserId = null;
    session().setItem(
      SESSION_KEY,
      JSON.stringify({
        user_id: userId,
        dek: bytesToBase64(dek),
        ...(wrappedDek === null
          ? { is_default_key: true }
          : { wrapped_dek: wrappedDek }),
      }),
    );
  }

  async function forgetRemembered(userId: string): Promise<void> {
    const remembered = await openRemembered();
    await remembered.delete(rememberedNameFor(userId));
    await remembered.delete(rememberedBundleNameFor(userId));
  }

  async function isKeyRemembered(userId: string): Promise<boolean> {
    const remembered = await openRemembered();
    return (
      typeof (await remembered.get(rememberedNameFor(userId))) === "string"
    );
  }

  /** Have the device's copy of `dek`, where it keeps one, name the bundle
   * that wraps the key now. */
  async function renameRememberedBundle(
    userId: string,
    dek: Uint8Array,
    wrappedDek: string,
  ): Promise<void> {
    const remembered = await openRemembered();
    if (
      (await remembered.get(rememberedNameFor(userId))) !== bytesToBase64(dek)
    )
      return;
    await remembered.put(rememberedBundleNameFor(userId), wrappedDek);
  }

  /** The key this browser kept for `userId` that is the key `stored` wraps:
   * the tab's, or else the remembered one. */
  async function keptOfBundle(
    userId: string,
    stored: KeyBundle,
  ): Promise<KeptBundleKey | null> {
    const inTab = heldFor(userId);
    if (
      inTab !== null &&
      inTab.wrappedDek !== null &&
      (await isHeldKeyCurrent(inTab.dek, inTab.wrappedDek, stored, null))
    )
      return { key: inTab.dek, namedWrappedDek: inTab.wrappedDek };
    const remembered = await openRemembered();
    const dek = await remembered.get(rememberedNameFor(userId));
    const wrappedDek = await remembered.get(rememberedBundleNameFor(userId));
    if (typeof dek !== "string" || typeof wrappedDek !== "string") return null;
    const key = keyOfStored(dek);
    if (key === null) return null;
    return (await isHeldKeyCurrent(key, wrappedDek, stored, null))
      ? { key, namedWrappedDek: wrappedDek }
      : null;
  }

  async function fetchDefaultKey(): Promise<ClientResult<Uint8Array>> {
    const fetched = await connectorResult(api.GET("/sync/default-key"));
    if (!fetched.ok) return fetched;
    const encoded: unknown = fetched.body?.default_key;
    const key = typeof encoded === "string" ? keyOfStored(encoded) : null;
    if (key === null || key.length !== KEY_LENGTH_BYTES)
      return {
        ok: false,
        status: fetched.status,
        body: {
          detail:
            "Imbue Studio answered a key for this account that cannot be read.",
        },
        answeredBy: "upstream",
      };
    return { ok: true, status: fetched.status, body: key };
  }

  function defaultKeyFailure(outcome: RequestOutcome): DataKeyResult {
    return isDefaultKeyUnavailable(outcome)
      ? failed("DEFAULT_KEY_UNAVAILABLE")
      : requestFailed(outcome);
  }

  /** One read of the account's stored bundle, after which the tab holds the
   * account's key or none. `isDefaultKeyReadAgain` reads the default key of
   * an account with no bundle from the connector even where the tab holds
   * it. */
  async function readKeyState(
    userId: string,
    isDefaultKeyReadAgain: boolean,
  ): Promise<ClientResult<AccountKeyReading>> {
    for (;;) {
      const storedBefore = storedBundleCount;
      const fetched = await connectorResult(api.GET("/sync/bundle"));
      if (!fetched.ok && fetched.status !== NO_BUNDLE_STATUS) return fetched;
      const inTab = held();
      if (inTab !== null && inTab.userId !== userId) dropHeld();
      if (fetched.ok) {
        const stored = fetched.body;
        const kept = await keptOfBundle(userId, stored);
        // Judged by what this tab has since replaced, the key it now holds
        // would read as one the account no longer uses, and an account whose
        // master password it has since removed as one that still has it.
        if (storedBundleCount !== storedBefore) continue;
        seen().setItem(PROTECTED_MARK_PREFIX + userId, PROTECTED_MARK);
        if (removedElsewhereUserId === userId) removedElsewhereUserId = null;
        if (kept === null) {
          dropHeld();
        } else {
          hold(userId, kept.key, stored.wrapped_dek);
          if (kept.namedWrappedDek !== stored.wrapped_dek)
            await renameRememberedBundle(userId, kept.key, stored.wrapped_dek);
        }
        return {
          ok: true,
          status: 200,
          body: { keyState: "PROTECTED", key: kept?.key ?? null },
        };
      }
      const defaultKeyInTab = heldFor(userId);
      const isDefaultKeyHeld =
        defaultKeyInTab !== null && defaultKeyInTab.wrappedDek === null;
      // The connector stores no bundle for an account this browser has seen
      // one for. Its word alone is not followed: what is kept stays kept,
      // and no default key is read or held. A tab that already holds the
      // default key settled that when it came to hold it.
      const isSeenProtected =
        seen().getItem(PROTECTED_MARK_PREFIX + userId) !== null ||
        (defaultKeyInTab !== null && !isDefaultKeyHeld) ||
        (!isDefaultKeyHeld && (await isKeyRemembered(userId)));
      if (isSeenProtected) {
        if (storedBundleCount !== storedBefore) continue;
        removedElsewhereUserId = userId;
        return {
          ok: true,
          status: 200,
          body: { keyState: "REMOVED_ELSEWHERE", key: null },
        };
      }
      if (isDefaultKeyHeld && !isDefaultKeyReadAgain) {
        if (storedBundleCount !== storedBefore) continue;
        return {
          ok: true,
          status: 200,
          body: { keyState: "DEFAULT", key: defaultKeyInTab.dek },
        };
      }
      const read = await fetchDefaultKey();
      if (storedBundleCount !== storedBefore) continue;
      if (read.ok) hold(userId, read.body, null);
      if (!read.ok) return read;
      return {
        ok: true,
        status: 200,
        body: { keyState: "DEFAULT", key: read.body },
      };
    }
  }

  function putBundle(
    bundle: KeyBundle,
    ifWrappedDek: string,
  ): Promise<ClientResult<unknown>> {
    return connectorResult(
      api.PUT("/sync/bundle", {
        params: { query: { if_wrapped_dek: ifWrappedDek } },
        // `updated_at` is the connector's own stamp, which a request leaves out.
        body: bundle as components["schemas"]["AccountKeyBundleModel"],
      }),
    );
  }

  /** Store a bundle that carries no check value again with the value added,
   * while it is still the stored one. Only a client that has just unwrapped a
   * bundle knows that its key is the bundle's. A write that fails leaves the
   * unlock as it stands, and the next client to unlock adds the value. */
  async function storeMissingKeyCheck(
    stored: KeyBundle,
    dek: Uint8Array,
  ): Promise<void> {
    const written = await putBundle(
      {
        kdf_salt: stored.kdf_salt,
        kdf_time_cost: stored.kdf_time_cost,
        kdf_memory_kib: stored.kdf_memory_kib,
        kdf_parallelism: stored.kdf_parallelism,
        wrapped_dek: stored.wrapped_dek,
        key_epoch: stored.key_epoch,
        key_check: await keyCheckOf(dek),
      },
      stored.wrapped_dek,
    );
    if (!written.ok)
      console.warn(
        `The key check value could not be added to the account's stored bundle (HTTP ${written.status})`,
      );
  }

  /** The key this tab holds, once it is known to be the one the stored
   * bundle wraps, with that bundle. A tab whose key is not the account's
   * drops it. */
  async function heldKeyOfStoredBundle(
    userId: string,
  ): Promise<
    | { ok: true; key: Uint8Array; stored: KeyBundle }
    | { ok: false; failure: DataKeyFailure }
  > {
    const fetched = await connectorResult(api.GET("/sync/bundle"));
    const inTab = heldFor(userId);
    if (!fetched.ok) {
      if (fetched.status !== NO_BUNDLE_STATUS)
        return {
          ok: false,
          failure: { kind: "REQUEST_FAILED", outcome: fetched },
        };
      return { ok: false, failure: { kind: "NOT_SET" } };
    }
    if (inTab === null) return { ok: false, failure: { kind: "LOCKED" } };
    const isCurrent = await isHeldKeyCurrent(
      inTab.dek,
      inTab.wrappedDek,
      fetched.body,
      null,
    );
    if (!isCurrent) {
      dropHeld();
      return { ok: false, failure: { kind: "KEY_NOT_CURRENT" } };
    }
    return { ok: true, key: inTab.dek, stored: fetched.body };
  }

  function heldKeyFor(userId: string): HeldAccountKey | null {
    const inTab = heldFor(userId);
    if (inTab === null || removedElsewhereUserId === userId) return null;
    return {
      userId,
      key: inTab.dek,
      keyState: inTab.wrappedDek === null ? "DEFAULT" : "PROTECTED",
    };
  }

  return {
    currentFor: (userId) => heldFor(userId)?.dek ?? null,

    keyStateFor(userId) {
      const inTab = heldFor(userId);
      if (inTab === null) return null;
      return inTab.wrappedDek === null ? "DEFAULT" : "PROTECTED";
    },

    heldKeyFor,

    async heldSealingKeyFor(userId) {
      const held = heldKeyFor(userId);
      return held === null
        ? null
        : { ...held, keyCheck: await keyCheckOf(held.key) };
    },

    loadForAccount: (userId) => readKeyState(userId, true),

    async sealingKeyFor(userId) {
      const read = await readKeyState(userId, false);
      if (!read.ok) return read;
      const reading = read.body;
      return {
        ...read,
        body:
          reading.keyState === "REMOVED_ELSEWHERE" || reading.key === null
            ? null
            : {
                userId,
                key: reading.key,
                keyCheck: await keyCheckOf(reading.key),
                keyState: reading.keyState,
              },
      };
    },

    async forget() {
      dropHeld();
      removedElsewhereUserId = null;
      await (await openRemembered()).clear();
    },

    async unlock(userId, password, isRemembered) {
      const fetched = await connectorResult(api.GET("/sync/bundle"));
      if (!fetched.ok)
        return fetched.status === NO_BUNDLE_STATUS
          ? failed("NOT_SET")
          : requestFailed(fetched);
      const stored = fetched.body;
      // The derivation refuses an empty password outright, which no bundle
      // was wrapped under.
      if (password === "") return failed("WRONG_PASSWORD");
      let dek: Uint8Array;
      try {
        dek = await unwrapBundle(stored, password);
      } catch (error) {
        if (error instanceof WrongPasswordOrCorruptDataError)
          return failed("WRONG_PASSWORD");
        if (error instanceof MalformedCiphertextError)
          return failed("DAMAGED_KEY_BUNDLE");
        throw error;
      }
      seen().setItem(PROTECTED_MARK_PREFIX + userId, PROTECTED_MARK);
      hold(userId, dek, stored.wrapped_dek);
      if (isRemembered) {
        const remembered = await openRemembered();
        await remembered.put(rememberedNameFor(userId), bytesToBase64(dek));
        await remembered.put(
          rememberedBundleNameFor(userId),
          stored.wrapped_dek,
        );
      } else {
        await forgetRemembered(userId);
      }
      if (keyCheckOfBundle(stored) === null)
        await storeMissingKeyCheck(stored, dek);
      return { ok: true };
    },

    async setPassword(userId, password) {
      if (!isNewMasterPasswordLongEnough(password))
        return failed("PASSWORD_TOO_SHORT");
      const fetched = await connectorResult(api.GET("/sync/bundle"));
      if (fetched.ok) {
        if (heldFor(userId)?.wrappedDek === null) dropHeld();
        return failed("ALREADY_SET");
      }
      if (fetched.status !== NO_BUNDLE_STATUS) return requestFailed(fetched);
      // A tab that still holds the key of a master password the connector no
      // longer stores tries it on every blob, so that setting one again keeps
      // what the one before protected.
      const inTab = heldFor(userId);
      const keptKeys =
        inTab !== null && inTab.wrappedDek !== null ? [inTab.dek] : [];
      // The default key is one the connector can derive, so wrapping it under
      // a password would protect nothing.
      const newKey = generateDek();
      const bundle = await wrapDekToBundle(newKey, password, FIRST_KEY_EPOCH);
      const end = await rekeyUntilAccepted(
        api,
        // Read from the connector for each request, as a removal reads it.
        () => fetchDefaultKey(),
        async (blobs, defaultKey) => ({
          kind: "SEND",
          request: await buildRekeyRequest(
            blobs,
            {
              openingKeys: keptKeys,
              defaultKeyForImbueCloudParts: defaultKey,
              newKey,
            },
            null,
            bundle,
          ),
        }),
      );
      switch (end.kind) {
        case "ACCEPTED":
          storedBundleCount += 1;
          seen().setItem(PROTECTED_MARK_PREFIX + userId, PROTECTED_MARK);
          hold(userId, newKey, bundle.wrapped_dek);
          await forgetRemembered(userId);
          return { ok: true };
        case "BUNDLE_CHANGED":
          // Another client set a password first, so the default key is no
          // longer the account's.
          if (heldFor(userId)?.wrappedDek === null) dropHeld();
          return failed("ALREADY_SET");
        case "BLOBS_KEPT_CHANGING":
          return failed("BLOBS_KEPT_CHANGING");
        case "REQUEST_FAILED":
          return defaultKeyFailure(end.outcome);
        case "BLOCKED":
          throw new Error(
            "A rekey that stores a bundle was refused as one that removes it",
          );
        case "KEY_NOT_CURRENT":
          throw new Error(
            "A rekey that names the key of the bundle it stores was refused for that key",
          );
      }
    },

    async changePassword(userId, newPassword) {
      if (!isNewMasterPasswordLongEnough(newPassword))
        return failed("PASSWORD_TOO_SHORT");
      const current = await heldKeyOfStoredBundle(userId);
      if (!current.ok) return current;
      const { key, stored } = current;
      const bundle = await wrapDekToBundle(
        key,
        newPassword,
        Number.isInteger(stored.key_epoch) ? stored.key_epoch : FIRST_KEY_EPOCH,
      );
      const written = await putBundle(bundle, stored.wrapped_dek);
      if (!written.ok) {
        if (!isRefusedAs(written, BUNDLE_CHANGED_CODE))
          return requestFailed(written);
        await readKeyState(userId, false);
        return failed("KEY_NOT_CURRENT");
      }
      storedBundleCount += 1;
      hold(userId, key, bundle.wrapped_dek);
      await renameRememberedBundle(userId, key, bundle.wrapped_dek);
      return { ok: true };
    },

    async removePassword(userId) {
      const current = await heldKeyOfStoredBundle(userId);
      if (!current.ok) return current;
      const { key, stored } = current;
      const end = await rekeyUntilAccepted(
        api,
        // Read from the connector for each request, and never taken from
        // what the tab holds: a rotation of the connector's secret replaces
        // the default key.
        () => fetchDefaultKey(),
        async (blobs, defaultKey) => {
          const blockers = await findRemovalBlockers(blobs, [key]);
          if (hasSealedBlobKeys(blockers)) return { kind: "BLOCKED", blockers };
          return {
            kind: "SEND",
            request: await buildRekeyRequest(
              blobs,
              {
                openingKeys: [key],
                defaultKeyForImbueCloudParts: null,
                newKey: defaultKey,
              },
              stored.wrapped_dek,
              null,
            ),
          };
        },
      );
      switch (end.kind) {
        case "ACCEPTED":
          storedBundleCount += 1;
          seen().removeItem(PROTECTED_MARK_PREFIX + userId);
          hold(userId, end.defaultKey, null);
          await forgetRemembered(userId);
          return { ok: true };
        case "BUNDLE_CHANGED":
          await readKeyState(userId, false);
          return failed("KEY_NOT_CURRENT");
        case "BLOCKED":
          return {
            ok: false,
            failure: { kind: "REMOVAL_BLOCKED", blockers: end.blockers },
          };
        case "KEY_NOT_CURRENT":
          return failed("DEFAULT_KEY_KEPT_CHANGING");
        case "BLOBS_KEPT_CHANGING":
          return failed("BLOBS_KEPT_CHANGING");
        case "REQUEST_FAILED":
          return defaultKeyFailure(end.outcome);
      }
    },

    async confirmRemoval(userId) {
      const fetched = await connectorResult(api.GET("/sync/bundle"));
      if (!fetched.ok && fetched.status !== NO_BUNDLE_STATUS)
        return requestFailed(fetched);
      if (fetched.ok) {
        const read = await readKeyState(userId, true);
        return read.ok ? { ok: true } : defaultKeyFailure(read);
      }
      // Read before anything kept is dropped: a confirmation that is refused
      // leaves the kept key for setting a master password again.
      const defaultKey = await fetchDefaultKey();
      if (!defaultKey.ok) return defaultKeyFailure(defaultKey);
      // The key of a bundle the connector no longer stores is not the
      // account's, and neither is the copy of it the device may remember.
      seen().removeItem(PROTECTED_MARK_PREFIX + userId);
      hold(userId, defaultKey.body, null);
      await forgetRemembered(userId);
      return { ok: true };
    },
  };
}
