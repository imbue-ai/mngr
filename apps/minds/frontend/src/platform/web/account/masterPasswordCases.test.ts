// The master password against the 'master_password' and 'kept_key' cases of
// secrets-encryption-cases.json, which the desktop's backend runs through its
// own implementation (imbue/minds/desktop_client/test_secrets_encryption_cases.py).
// What Python wrote is read here through the tab's data key store, and what
// that store writes is what the file holds for Python to read.

import "fake-indexeddb/auto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import casesDocument from "../../../../secrets-encryption-cases.json";
import { stubLocalStorage, stubSessionStorage } from "../../../testing";
import { FakeClock, FakeConnector } from "../fakeConnector.testing";
import {
  createDataKeyStore,
  isHeldKeyCurrent,
  isNewMasterPasswordLongEnough,
  MASTER_PASSWORD_MIN_CODE_POINTS,
} from "./dataKey";
import { openRememberedKeys } from "./rememberedKeys";
import {
  aeadEncrypt,
  base64ToBytes,
  bytesToBase64,
  DEFAULT_KDF_MEMORY_KIB,
  DEFAULT_KDF_PARALLELISM,
  DEFAULT_KDF_TIME_COST,
  deriveKek,
  KDF_SALT_LENGTH_BYTES,
  KEY_LENGTH_BYTES,
  keyCheckOf,
} from "./secretbox";
import type { KeyBundle } from "./secretbox";

interface WrittenBundle {
  bundle: KeyBundle;
}

interface BundleWrittenHere extends WrittenBundle {
  nonce_b64: string;
}

interface UnlockCase {
  name: string;
  bundle: unknown;
  password: string;
  expect: unknown;
}

interface MasterPasswordCases {
  costs_of_this_build: {
    time_cost: number;
    memory_kib: number;
    parallelism: number;
    salt_length_bytes: number;
  };
  first: {
    password: string;
    written_by_python: WrittenBundle;
    written_by_typescript: BundleWrittenHere;
  };
  changed: {
    password_before: string;
    password_after: string;
    before: KeyBundle;
    written_by_python: WrittenBundle;
    written_by_typescript: BundleWrittenHere;
  };
  unlock: UnlockCase[];
  new_password: {
    minimum_code_points: number;
    cases: { name: string; password: string; is_accepted: boolean }[];
  };
}

interface KeptKeyCases {
  default_key_b64: string;
  cases: {
    name: string;
    held_key_b64: string;
    held_wrapped_dek: string | null;
    stored_bundle: KeyBundle | null;
    is_current: boolean;
  }[];
}

const CASES = casesDocument.master_password as unknown as MasterPasswordCases;
const KEPT_KEY = casesDocument.kept_key as unknown as KeptKeyCases;
const DEK_B64 = casesDocument.bundle.dek_b64;
const USER = "user-of-the-cases";
const UNLOCKED = { dek_b64: DEK_B64 };
const WRONG_PASSWORD = { failure: "WRONG_PASSWORD" };
const NONCE_LENGTH_BYTES = 12;
const TAG_LENGTH_BYTES = 16;
// A derivation at the costs a build writes with takes about a second here,
// and many times that while the whole suite runs beside it. A test of a
// written bundle makes several.
const SEVERAL_DERIVATIONS_MS = 60_000;

/** A connector that stores `bundle` as the account's, or none for null. */
function connectorStoring(bundle: unknown): FakeConnector {
  const connector = new FakeConnector(new FakeClock());
  connector.keyBundle = bundle as Record<string, unknown> | null;
  return connector;
}

/** What unlocking a tab answers where the account's stored bundle is
 * `bundle`, in the shape of a case's `expect`. */
async function unlocking(bundle: unknown, password: string): Promise<unknown> {
  const store = createDataKeyStore(connectorStoring(bundle).fetcher);
  const result = await store.unlock(USER, password, false);
  if (!result.ok) return { failure: result.failure.kind };
  const held = store.currentFor(USER);
  return { dek_b64: held === null ? null : bytesToBase64(held) };
}

/** The bundle a build writes for `dekB64` under `password` once the salt and
 * the nonce are chosen: its own costs, the nonce before the wrapped key, and
 * the key's check value. */
async function bundleWrittenWith(
  dekB64: string,
  password: string,
  saltB64: string,
  nonce: Uint8Array,
  keyEpoch: number,
): Promise<KeyBundle> {
  const kek = await deriveKek(password, {
    saltB64,
    timeCost: DEFAULT_KDF_TIME_COST,
    memoryKib: DEFAULT_KDF_MEMORY_KIB,
    parallelism: DEFAULT_KDF_PARALLELISM,
  });
  const wrapped = await aeadEncrypt(kek, base64ToBytes(dekB64), nonce);
  return {
    kdf_salt: saltB64,
    kdf_time_cost: DEFAULT_KDF_TIME_COST,
    kdf_memory_kib: DEFAULT_KDF_MEMORY_KIB,
    kdf_parallelism: DEFAULT_KDF_PARALLELISM,
    wrapped_dek: bytesToBase64(wrapped),
    key_epoch: keyEpoch,
    key_check: await keyCheckOf(base64ToBytes(dekB64)),
  };
}

/** The bundle the connector was sent, with the salt and the nonce the tab
 * chose for it. */
function storedBundleOf(connector: FakeConnector): {
  bundle: KeyBundle;
  salt: Uint8Array;
  nonce: Uint8Array;
} {
  const bundle = connector.keyBundle as unknown as KeyBundle;
  return {
    bundle,
    salt: base64ToBytes(bundle.kdf_salt),
    nonce: base64ToBytes(bundle.wrapped_dek).slice(0, NONCE_LENGTH_BYTES),
  };
}

beforeEach(() => {
  stubSessionStorage();
  stubLocalStorage();
});

afterEach(async () => {
  await (await openRememberedKeys()).clear();
  vi.unstubAllGlobals();
});

describe("the costs a bundle is written with", () => {
  it("are the ones the desktop writes with", () => {
    expect({
      time_cost: DEFAULT_KDF_TIME_COST,
      memory_kib: DEFAULT_KDF_MEMORY_KIB,
      parallelism: DEFAULT_KDF_PARALLELISM,
      salt_length_bytes: KDF_SALT_LENGTH_BYTES,
    }).toStrictEqual(CASES.costs_of_this_build);
  });
});

describe("a first master password", () => {
  const { password, written_by_python, written_by_typescript } = CASES.first;

  it(
    "set on the desktop unlocks the tab with the data key",
    async () => {
      expect(await unlocking(written_by_python.bundle, password)).toStrictEqual(
        UNLOCKED,
      );
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "is stored as a new key wrapped at this build's costs under a new salt, at the first epoch, with the key's check value",
    async () => {
      const connector = connectorStoring(null);
      const store = createDataKeyStore(connector.fetcher);

      expect(await store.setPassword(USER, password)).toEqual({ ok: true });

      const { bundle, salt, nonce } = storedBundleOf(connector);
      const held = bytesToBase64(store.currentFor(USER) ?? new Uint8Array());
      expect(salt).toHaveLength(KDF_SALT_LENGTH_BYTES);
      expect(base64ToBytes(bundle.wrapped_dek)).toHaveLength(
        NONCE_LENGTH_BYTES + KEY_LENGTH_BYTES + TAG_LENGTH_BYTES,
      );
      expect(bundle).toStrictEqual(
        await bundleWrittenWith(held, password, bundle.kdf_salt, nonce, 1),
      );
      expect(bundle.kdf_salt).not.toBe(written_by_typescript.bundle.kdf_salt);
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "is the bundle the cases hold for Python to read, for the salt and the nonce it was written with",
    async () => {
      const written = await bundleWrittenWith(
        DEK_B64,
        password,
        written_by_typescript.bundle.kdf_salt,
        base64ToBytes(written_by_typescript.nonce_b64),
        written_by_typescript.bundle.key_epoch,
      );

      expect(written).toStrictEqual(written_by_typescript.bundle);
      expect(written.key_epoch).toBe(1);
      expect(await unlocking(written, password)).toStrictEqual(UNLOCKED);
    },
    SEVERAL_DERIVATIONS_MS,
  );
});

describe("a changed master password", () => {
  const {
    password_before,
    password_after,
    before,
    written_by_python,
    written_by_typescript,
  } = CASES.changed;

  it(
    "changed on the desktop unlocks the tab with the same data key, and no longer with the password before",
    async () => {
      expect(
        await unlocking(written_by_python.bundle, password_after),
      ).toStrictEqual(UNLOCKED);
      expect(
        await unlocking(written_by_python.bundle, password_before),
      ).toStrictEqual(WRONG_PASSWORD);
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "is the held key wrapped at this build's costs under a new salt, at the epoch of the bundle before, with the key's check value",
    async () => {
      const connector = connectorStoring(before);
      const store = createDataKeyStore(connector.fetcher);
      await store.unlock(USER, password_before, false);

      expect(await store.changePassword(USER, password_after)).toEqual({
        ok: true,
      });

      const { bundle, salt, nonce } = storedBundleOf(connector);
      expect(salt).toHaveLength(KDF_SALT_LENGTH_BYTES);
      expect(bundle.kdf_salt).not.toBe(before.kdf_salt);
      expect(bundle).toStrictEqual(
        await bundleWrittenWith(
          DEK_B64,
          password_after,
          bundle.kdf_salt,
          nonce,
          before.key_epoch,
        ),
      );
      expect(await unlocking(bundle, password_before)).toStrictEqual(
        WRONG_PASSWORD,
      );
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "is the bundle the cases hold for Python to read, for the salt and the nonce it was written with",
    async () => {
      const written = await bundleWrittenWith(
        DEK_B64,
        password_after,
        written_by_typescript.bundle.kdf_salt,
        base64ToBytes(written_by_typescript.nonce_b64),
        written_by_typescript.bundle.key_epoch,
      );

      expect(written).toStrictEqual(written_by_typescript.bundle);
      expect(written.key_epoch).toBe(before.key_epoch);
      expect(await unlocking(written, password_after)).toStrictEqual(UNLOCKED);
      expect(await unlocking(written, password_before)).toStrictEqual(
        WRONG_PASSWORD,
      );
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "made on the desktop leaves the tab that held the key holding it, with no password asked",
    async () => {
      const connector = connectorStoring(before);
      const tab = createDataKeyStore(connector.fetcher);
      await tab.unlock(USER, password_before, true);

      connector.keyBundle = { ...written_by_python.bundle };
      const afterReload = createDataKeyStore(connector.fetcher);

      const loaded = await afterReload.loadForAccount(USER);
      expect(loaded).toMatchObject({
        ok: true,
        body: { keyState: "PROTECTED" },
      });
      expect(
        bytesToBase64(afterReload.currentFor(USER) ?? new Uint8Array()),
      ).toBe(DEK_B64);
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "made on a desktop from before the check value has the tab ask once, and the unlock adds the value again",
    async () => {
      const connector = connectorStoring(before);
      const tab = createDataKeyStore(connector.fetcher);
      await tab.unlock(USER, password_before, true);

      const { key_check: _checkValue, ...withoutCheckValue } =
        written_by_python.bundle;
      connector.keyBundle = { ...withoutCheckValue };
      const afterReload = createDataKeyStore(connector.fetcher);

      expect(await afterReload.loadForAccount(USER)).toMatchObject({
        ok: true,
        body: { keyState: "PROTECTED", key: null },
      });
      expect(afterReload.currentFor(USER)).toBeNull();
      expect(await afterReload.unlock(USER, password_after, true)).toEqual({
        ok: true,
      });
      expect(
        bytesToBase64(afterReload.currentFor(USER) ?? new Uint8Array()),
      ).toBe(DEK_B64);
      expect(connector.keyBundle).toStrictEqual(written_by_python.bundle);
    },
    SEVERAL_DERIVATIONS_MS,
  );
});

describe("unlocking with the master password", () => {
  it.each(CASES.unlock)(
    "$name",
    async (unlockCase) => {
      expect(
        await unlocking(unlockCase.bundle, unlockCase.password),
      ).toStrictEqual(unlockCase.expect);
    },
    SEVERAL_DERIVATIONS_MS,
  );
});

describe("a new master password", () => {
  it("is held to the shortest one the desktop takes", () => {
    expect(MASTER_PASSWORD_MIN_CODE_POINTS).toBe(
      CASES.new_password.minimum_code_points,
    );
  });

  it.each(CASES.new_password.cases)("$name", (passwordCase) => {
    expect(isNewMasterPasswordLongEnough(passwordCase.password)).toBe(
      passwordCase.is_accepted,
    );
  });
});

describe("a key a client holds, against the bundle the connector stores", () => {
  it.each(KEPT_KEY.cases)("$name", async (keptCase) => {
    expect(
      await isHeldKeyCurrent(
        base64ToBytes(keptCase.held_key_b64),
        keptCase.held_wrapped_dek,
        keptCase.stored_bundle,
        base64ToBytes(KEPT_KEY.default_key_b64),
      ),
    ).toBe(keptCase.is_current);
  });
});
