// The account's encryption against secrets-encryption-cases.json, whose
// values here were written by the Python implementation
// (apps/minds/scripts/generate_secrets_encryption_cases.py).

import { describe, expect, it } from "vitest";
import cases from "../../../../secrets-encryption-cases.json";
import {
  aeadDecrypt,
  aeadEncrypt,
  base64ToBytes,
  bytesToBase64,
  deriveKek,
  KEY_CHECK_LABEL,
  keyCheckOf,
  keyCheckOfBundle,
  MalformedCiphertextError,
  unwrapBundle,
  WrongPasswordOrCorruptDataError,
  wrapDekToBundle,
} from "./secretbox";
import type { KeyBundle } from "./secretbox";

const textDecoder = new TextDecoder();

function pythonBundle(wrappedDek: string): KeyBundle {
  return {
    kdf_salt: cases.kdf.salt_b64,
    kdf_time_cost: cases.kdf.time_cost,
    kdf_memory_kib: cases.kdf.memory_kib,
    kdf_parallelism: cases.kdf.parallelism,
    wrapped_dek: wrappedDek,
    key_epoch: 1,
  };
}

describe("the key the master password derives", () => {
  it("is the one Python derives, byte for byte", async () => {
    const kek = await deriveKek(cases.kdf.password, {
      saltB64: cases.kdf.salt_b64,
      timeCost: cases.kdf.time_cost,
      memoryKib: cases.kdf.memory_kib,
      parallelism: cases.kdf.parallelism,
    });

    expect(bytesToBase64(kek)).toBe(cases.kdf.kek_b64);
  });
});

describe("the wrapped data key", () => {
  it("unwraps a data key Python wrapped", async () => {
    const dek = await unwrapBundle(
      pythonBundle(cases.bundle.wrapped_dek_b64),
      cases.kdf.password,
    );

    expect(bytesToBase64(dek)).toBe(cases.bundle.dek_b64);
  });

  it("unwraps a data key this implementation wrapped", async () => {
    const dek = base64ToBytes(cases.bundle.dek_b64);

    const bundle = await wrapDekToBundle(dek, "hunter22", 3);

    expect(bundle.key_epoch).toBe(3);
    expect(bytesToBase64(await unwrapBundle(bundle, "hunter22"))).toBe(
      cases.bundle.dek_b64,
    );
  });
});

// A wrong password and a damaged bundle have different remedies: typing the
// password again, and setting it anew.
describe("a data key's check value", () => {
  const { label, dek_b64, key_check_b64 } = cases.key_check;

  it("is the one Python computes, under the same label", async () => {
    expect(KEY_CHECK_LABEL).toBe(label);
    expect(await keyCheckOf(base64ToBytes(dek_b64))).toBe(key_check_b64);
  });

  it("is carried by a bundle this implementation writes", async () => {
    const dek = base64ToBytes(dek_b64);

    const bundle = await wrapDekToBundle(dek, "hunter22", 1);

    expect(bundle.key_check).toBe(key_check_b64);
    expect(keyCheckOfBundle(bundle)).toBe(key_check_b64);
  });

  it.each([
    ["none", {}],
    ["null", { key_check: null }],
    ["text that is not base64", { key_check: "not base64!" }],
    ["something that is no text", { key_check: 7 as unknown as string }],
  ])("is not read from a bundle that carries %s", (_name, bundle) => {
    expect(keyCheckOfBundle(bundle)).toBeNull();
  });
});

describe("a wrong password and a damaged bundle", () => {
  it("reports a wrong password as one", async () => {
    await expect(
      unwrapBundle(
        pythonBundle(cases.bundle.wrapped_dek_b64),
        "not the password",
      ),
    ).rejects.toBeInstanceOf(WrongPasswordOrCorruptDataError);
  });

  it("reports a wrapped key that is not base64 as a damaged bundle", async () => {
    await expect(
      unwrapBundle(pythonBundle("!!! not base64 !!!"), cases.kdf.password),
    ).rejects.toBeInstanceOf(MalformedCiphertextError);
  });

  it("reports a wrapped key shorter than a nonce as a damaged bundle", async () => {
    const truncated = bytesToBase64(
      base64ToBytes(cases.bundle.wrapped_dek_b64).slice(0, 8),
    );

    await expect(
      unwrapBundle(pythonBundle(truncated), cases.kdf.password),
    ).rejects.toBeInstanceOf(MalformedCiphertextError);
  });

  it("reports a memory cost argon2id takes but cannot be given here as a damaged bundle", async () => {
    const bundle: KeyBundle = {
      ...pythonBundle(cases.bundle.wrapped_dek_b64),
      kdf_memory_kib: 2 ** 32 - 1,
    };

    await expect(
      unwrapBundle(bundle, cases.kdf.password),
    ).rejects.toBeInstanceOf(MalformedCiphertextError);
  });

  it("reports a well-shaped wrapped key that was changed as a wrong password, which it cannot be told from", async () => {
    const blob = base64ToBytes(cases.bundle.wrapped_dek_b64);
    blob[blob.length - 1] ^= 0xff;

    await expect(
      unwrapBundle(pythonBundle(bytesToBase64(blob)), cases.kdf.password),
    ).rejects.toBeInstanceOf(WrongPasswordOrCorruptDataError);
  });
});

describe("encryption under the data key", () => {
  it("decrypts what Python encrypted", async () => {
    const plaintext = await aeadDecrypt(
      base64ToBytes(cases.bundle.dek_b64),
      base64ToBytes(cases.secrets.blob_b64),
    );

    expect(textDecoder.decode(plaintext)).toBe(cases.secrets.plaintext);
  });

  it("writes a 12-byte nonce, the ciphertext and a 16-byte tag", async () => {
    const blob = await aeadEncrypt(
      base64ToBytes(cases.bundle.dek_b64),
      new Uint8Array([1, 2, 3]),
    );

    expect(blob.length).toBe(12 + 3 + 16);
  });

  it("uses a new nonce for every encryption", async () => {
    const key = base64ToBytes(cases.bundle.dek_b64);

    const first = await aeadEncrypt(key, new Uint8Array([1, 2, 3]));
    const second = await aeadEncrypt(key, new Uint8Array([1, 2, 3]));

    expect(bytesToBase64(first)).not.toBe(bytesToBase64(second));
  });

  it("refuses a nonce of the wrong length", async () => {
    await expect(
      aeadEncrypt(
        base64ToBytes(cases.bundle.dek_b64),
        new Uint8Array([1]),
        new Uint8Array(8),
      ),
    ).rejects.toThrow(/nonce/);
  });
});
