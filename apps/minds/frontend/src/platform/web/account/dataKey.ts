// The account's data key in the browser. The key is unwrapped in the tab
// from the master password and kept in sessionStorage, so a new tab asks for
// the password again. When the user asks for it to be remembered on this
// device, a second copy goes to IndexedDB. The password itself is never
// kept, and the connector only ever holds the wrapped key.
//
// Both copies name the account they were unlocked for, so a key one account
// left behind in a shared browser is never handed to the account that signs
// in next. Both also name the stored bundle the key came from, by its wrapped
// key: a master password that is cleared and set anew makes a new data key,
// and a browser that kept the one before must not open the account with it,
// seal anything under it, nor wrap it under a new password in the current
// key's place.
//
// The accounts pages clear both copies by name when the user signs out there
// (apps/remote_service_connector/frontend/src/webChromeKeys.ts), so the names
// stay as they are.

import type { components } from "../../../generated/connector";
import { connectorResult, createConnectorApi } from "../../connector/api";
import { connectorFailureOf } from "../../connector/failure";
import type { ClientResult, Fetcher, RequestOutcome } from "../../result";
import { openRememberedKeys } from "./rememberedKeys";
import type { KeyValueStore } from "./rememberedKeys";
import {
  base64ToBytes,
  bytesToBase64,
  generateDek,
  MalformedCiphertextError,
  unwrapBundle,
  wrapDekToBundle,
  WrongPasswordOrCorruptDataError,
} from "./secretbox";
import type { KeyBundle } from "./secretbox";

const SESSION_KEY = "minds-web-dek";
const NO_BUNDLE_STATUS = 404;
const BUNDLE_EXISTS_STATUS = 409;
const BUNDLE_EXISTS_CODE = "bundle_exists";
const FIRST_KEY_EPOCH = 1;

type SessionStorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;

/** Why an operation on the data key did not happen. */
export type DataKeyFailure =
  /** This tab does not hold the account's key. */
  | { readonly kind: "LOCKED" }
  /** The account has no master password, so there is no key to unlock. */
  | { readonly kind: "NO_MASTER_PASSWORD" }
  | { readonly kind: "WRONG_PASSWORD" }
  /** The stored key cannot be unwrapped with any password. */
  | { readonly kind: "DAMAGED_KEY_BUNDLE" }
  /** Another tab or device set the account's first master password in the
   * meantime, and the account unlocks with that one. */
  | { readonly kind: "MASTER_PASSWORD_ALREADY_SET" }
  /** The account's stored bundle is not the one this tab's key came from:
   * the master password was changed, or set anew, somewhere else. */
  | { readonly kind: "KEY_NOT_CURRENT" }
  | { readonly kind: "REQUEST_FAILED"; readonly outcome: RequestOutcome };

export type DataKeyResult =
  | { readonly ok: true }
  | { readonly ok: false; readonly failure: DataKeyFailure };

export interface DataKeyStoreOptions {
  /** Where the tab's copy is kept; `sessionStorage` when left out. */
  session?: SessionStorageLike;
  /** Opens the store of remembered keys; this origin's IndexedDB when left out. */
  openRemembered?: () => Promise<KeyValueStore>;
}

/** What the gate learns of an account's key from one read of its stored
 * bundle. */
export interface AccountKeyReading {
  /** The key this browser kept for the account, when it came from the
   * bundle the connector stores now; null when the account has to unlock. */
  readonly key: Uint8Array | null;
  /** Whether the connector holds a wrapped key for the account. */
  readonly hasMasterPassword: boolean;
}

/** Answers the account's data key for something about to be sealed under it:
 * the key this browser holds once the bundle the connector stores now has
 * been read and is the one the key came from, null where it holds none that
 * is, or the read that failed. What is sealed under a key opens with no
 * other, and a tab left open while the master password was cleared and set
 * anew elsewhere still holds the key from before. */
export type SealingKey = () => Promise<ClientResult<Uint8Array | null>>;

/** The account's data key as this browser holds it, and the operations on
 * the master password that wraps it. */
export interface DataKeyStore {
  /** The key this tab holds for `userId`; null when it holds none, or holds
   * one another account was unlocked with. The browser's session can become
   * another account's under an open tab, and that account is never handed
   * the key of the one before. */
  currentFor(userId: string): Uint8Array | null;
  /** The account's key from this tab or from the remembered ones, when it
   * is the key of the bundle the connector stores, and whether the account
   * has a master password. The tab's copy is dropped on the way when it is
   * another account's, and when neither it nor the remembered one came from
   * that bundle; a key that names no bundle counts as from another. */
  loadForAccount(userId: string): Promise<ClientResult<AccountKeyReading>>;
  /** Forget every key this browser holds: the tab's, and every account's
   * remembered one. Signing out and locking the device both mean all of
   * them. */
  forget(): Promise<void>;
  /** Unwrap the account's key with its master password and hold it.
   * `isRemembered` null is an unlock that was asked nothing about the
   * device: a key it remembers for the account is replaced by this one, and
   * none is added. */
  unlock(
    userId: string,
    password: string,
    isRemembered: boolean | null,
  ): Promise<DataKeyResult>;
  /** Make the account's first data key and store it wrapped under a new
   * master password. */
  setInitialPassword(
    userId: string,
    password: string,
    isRemembered: boolean,
  ): Promise<DataKeyResult>;
  /** Wrap the key this tab holds for the account under a new master
   * password, with no need of the old one: the tab that holds the key has
   * already been unlocked with it. The key itself, and so everything
   * encrypted under it, stays as it is. Refused, and the tab's key dropped,
   * when the stored bundle is not the one the key came from: wrapping it
   * would put a key the account no longer uses in the current one's place. */
  rewrapHeldKey(userId: string, newPassword: string): Promise<DataKeyResult>;
}

interface HeldKey {
  userId: string;
  dek: Uint8Array;
  /** The wrapped key of the bundle this key came from; null for an entry
   * that names none. */
  wrappedDek: string | null;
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
  } = parsed as {
    user_id?: unknown;
    dek?: unknown;
    wrapped_dek?: unknown;
  };
  if (typeof userId !== "string" || typeof dek !== "string") return null;
  const key = keyOfStored(dek);
  if (key === null) return null;
  return {
    userId,
    dek: key,
    wrappedDek: typeof wrappedDek === "string" ? wrappedDek : null,
  };
}

function requestFailed(outcome: RequestOutcome): DataKeyResult {
  return { ok: false, failure: { kind: "REQUEST_FAILED", outcome } };
}

/** The data key store of this browser. `fetcher` reaches the connector as
 * the signed-in account. */
export function createDataKeyStore(
  fetcher: Fetcher,
  options: DataKeyStoreOptions = {},
): DataKeyStore {
  const api = createConnectorApi(fetcher);
  const session = (): SessionStorageLike => options.session ?? sessionStorage;
  const openRemembered = options.openRemembered ?? openRememberedKeys;
  let cached: HeldKey | null = null;
  // How many bundles this store has stored at the connector. A read of the
  // stored bundle that one of them overtook answered the bundle before it.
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

  function hold(userId: string, dek: Uint8Array, wrappedDek: string): void {
    cached = { userId, dek, wrappedDek };
    session().setItem(
      SESSION_KEY,
      JSON.stringify({
        user_id: userId,
        dek: bytesToBase64(dek),
        wrapped_dek: wrappedDek,
      }),
    );
  }

  async function keep(
    userId: string,
    dek: Uint8Array,
    wrappedDek: string,
    isRemembered: boolean | null,
  ): Promise<void> {
    hold(userId, dek, wrappedDek);
    const remembered = await openRemembered();
    const isKept =
      isRemembered ??
      typeof (await remembered.get(rememberedNameFor(userId))) === "string";
    if (isKept) {
      await remembered.put(rememberedNameFor(userId), bytesToBase64(dek));
      await remembered.put(rememberedBundleNameFor(userId), wrappedDek);
    } else {
      await remembered.delete(rememberedNameFor(userId));
      await remembered.delete(rememberedBundleNameFor(userId));
    }
  }

  /** The key this browser kept for `userId` that came from the bundle whose
   * wrapped key is `storedWrappedDek`: the tab's, or else the remembered
   * one, which another tab keeps current when it changes the master
   * password. */
  async function keptFor(
    userId: string,
    storedWrappedDek: string,
  ): Promise<Uint8Array | null> {
    const inTab = held();
    if (inTab !== null) {
      if (inTab.userId === userId && inTab.wrappedDek === storedWrappedDek)
        return inTab.dek;
      if (inTab.userId !== userId) dropHeld();
    }
    const remembered = await openRemembered();
    const dek = await remembered.get(rememberedNameFor(userId));
    if (typeof dek !== "string") return null;
    const wrappedDek = await remembered.get(rememberedBundleNameFor(userId));
    return wrappedDek === storedWrappedDek ? keyOfStored(dek) : null;
  }

  function putBundle(
    bundle: KeyBundle,
    isOnlyIfAbsent: boolean,
  ): Promise<ClientResult<unknown>> {
    return connectorResult(
      api.PUT("/sync/bundle", {
        params: { query: isOnlyIfAbsent ? { if_absent: true } : {} },
        // `updated_at` is the connector's own stamp, which a request leaves out.
        body: bundle as components["schemas"]["AccountKeyBundleModel"],
      }),
    );
  }

  /** The key the stored bundle wraps under `password`, with the bundle. */
  async function unwrapStored(
    password: string,
  ): Promise<
    | { ok: true; dek: Uint8Array; bundle: KeyBundle }
    | { ok: false; failure: DataKeyFailure }
  > {
    const fetched = await connectorResult(api.GET("/sync/bundle"));
    if (!fetched.ok) {
      return fetched.status === NO_BUNDLE_STATUS
        ? { ok: false, failure: { kind: "NO_MASTER_PASSWORD" } }
        : { ok: false, failure: { kind: "REQUEST_FAILED", outcome: fetched } };
    }
    // The derivation refuses an empty password outright, which no bundle
    // was wrapped under.
    if (password === "")
      return { ok: false, failure: { kind: "WRONG_PASSWORD" } };
    try {
      const dek = await unwrapBundle(fetched.body, password);
      return { ok: true, dek, bundle: fetched.body };
    } catch (error) {
      if (error instanceof WrongPasswordOrCorruptDataError)
        return { ok: false, failure: { kind: "WRONG_PASSWORD" } };
      if (error instanceof MalformedCiphertextError)
        return { ok: false, failure: { kind: "DAMAGED_KEY_BUNDLE" } };
      throw error;
    }
  }

  async function forget(): Promise<void> {
    dropHeld();
    await (await openRemembered()).clear();
  }

  return {
    currentFor(userId) {
      const inTab = held();
      return inTab !== null && inTab.userId === userId ? inTab.dek : null;
    },

    async loadForAccount(userId) {
      for (;;) {
        const storedBefore = storedBundleCount;
        const fetched = await connectorResult(api.GET("/sync/bundle"));
        if (!fetched.ok && fetched.status !== NO_BUNDLE_STATUS) return fetched;
        const storedWrappedDek = fetched.ok ? fetched.body.wrapped_dek : null;
        const key =
          storedWrappedDek === null
            ? null
            : await keptFor(userId, storedWrappedDek);
        // Judged by a bundle this tab has since replaced, the key it now
        // holds would read as one the account no longer uses.
        if (storedBundleCount !== storedBefore) continue;
        if (key !== null && storedWrappedDek !== null)
          hold(userId, key, storedWrappedDek);
        else dropHeld();
        return {
          ok: true,
          status: 200,
          body: { key, hasMasterPassword: storedWrappedDek !== null },
        };
      }
    },

    forget,

    async unlock(userId, password, isRemembered) {
      const unwrapped = await unwrapStored(password);
      if (!unwrapped.ok) return unwrapped;
      await keep(
        userId,
        unwrapped.dek,
        unwrapped.bundle.wrapped_dek,
        isRemembered,
      );
      return { ok: true };
    },

    async setInitialPassword(userId, password, isRemembered) {
      const dek = generateDek();
      const bundle = await wrapDekToBundle(dek, password, FIRST_KEY_EPOCH);
      // Of two tabs or devices that set a first password at once, the
      // connector accepts one. The other must not keep the key it made: no
      // stored bundle could ever recover what it encrypted.
      const stored = await putBundle(bundle, true);
      if (!stored.ok) {
        const isAlreadySet =
          stored.status === BUNDLE_EXISTS_STATUS &&
          connectorFailureOf(stored).code === BUNDLE_EXISTS_CODE;
        return isAlreadySet
          ? { ok: false, failure: { kind: "MASTER_PASSWORD_ALREADY_SET" } }
          : requestFailed(stored);
      }
      storedBundleCount += 1;
      await keep(userId, dek, bundle.wrapped_dek, isRemembered);
      return { ok: true };
    },

    async rewrapHeldKey(userId, newPassword) {
      const inTab = held();
      if (inTab === null || inTab.userId !== userId)
        return { ok: false, failure: { kind: "LOCKED" } };
      const fetched = await connectorResult(api.GET("/sync/bundle"));
      if (!fetched.ok) {
        return fetched.status === NO_BUNDLE_STATUS
          ? { ok: false, failure: { kind: "NO_MASTER_PASSWORD" } }
          : requestFailed(fetched);
      }
      if (inTab.wrappedDek !== fetched.body.wrapped_dek) {
        dropHeld();
        return { ok: false, failure: { kind: "KEY_NOT_CURRENT" } };
      }
      const bundle = await wrapDekToBundle(
        inTab.dek,
        newPassword,
        fetched.body.key_epoch,
      );
      const stored = await putBundle(bundle, false);
      if (!stored.ok) return requestFailed(stored);
      storedBundleCount += 1;
      hold(userId, inTab.dek, bundle.wrapped_dek);
      const remembered = await openRemembered();
      const isRemembered =
        typeof (await remembered.get(rememberedNameFor(userId))) === "string";
      if (isRemembered)
        await remembered.put(
          rememberedBundleNameFor(userId),
          bundle.wrapped_dek,
        );
      return { ok: true };
    },
  };
}
