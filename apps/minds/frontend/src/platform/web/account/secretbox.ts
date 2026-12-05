// The account's envelope encryption, as imbue_common.secret_wrapping does it
// in Python. An account has one 32-byte data key. Secrets are encrypted under
// it with AES-256-GCM, as a nonce followed by the ciphertext. A data key that
// a master password protects leaves the tab only wrapped the same way under a
// key derived from that password with argon2id, beside its check value: a
// one-way fingerprint by which a client tells whether a key it holds is the
// one a bundle wraps, without the password. `secrets-encryption-cases.json` at
// the front end's root holds the cases both implementations are tested
// against.

import { argon2id } from "hash-wasm";

export const KEY_LENGTH_BYTES = 32;
export const KDF_SALT_LENGTH_BYTES = 16;
const AESGCM_NONCE_LENGTH_BYTES = 12;

// The RFC 9106 low-memory recommendation. The parameters are stored beside
// every wrapped data key, so they can be raised without breaking a bundle
// already stored.
export const DEFAULT_KDF_TIME_COST = 3;
export const DEFAULT_KDF_MEMORY_KIB = 65536;
export const DEFAULT_KDF_PARALLELISM = 4;

/** What a data key's check value is the HMAC-SHA256 of, under that key. */
export const KEY_CHECK_LABEL = "imbue-studio/data-key-check/v1";

const KDF_SALT_MIN_LENGTH_BYTES = 8;
const KDF_MEMORY_MIN_KIB_PER_LANE = 8;
const KDF_COST_MAX = 2 ** 32 - 1;
const KDF_PARALLELISM_MAX = 2 ** 24 - 1;

/** The authentication tag did not verify: a wrong password or key, or data
 * that was changed. The two cannot be told apart. */
export class WrongPasswordOrCorruptDataError extends Error {}

/** The data cannot be a ciphertext at all, whatever the password. */
export class MalformedCiphertextError extends Error {}

export interface KdfParameters {
  saltB64: string;
  timeCost: number;
  memoryKib: number;
  parallelism: number;
}

/** The account's password-wrapped data key as the connector stores it. */
export interface KeyBundle {
  kdf_salt: string;
  kdf_time_cost: number;
  kdf_memory_kib: number;
  kdf_parallelism: number;
  wrapped_dek: string;
  key_epoch: number;
  /** The check value of the data key the bundle wraps, as base64. A bundle a
   * desktop from before the check value stored carries none. */
  key_check?: string | null;
}

export function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

export function base64ToBytes(encoded: string): Uint8Array {
  const binary = atob(encoded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

export function concatBytes(chunks: readonly Uint8Array[]): Uint8Array {
  const merged = new Uint8Array(
    chunks.reduce((total, chunk) => total + chunk.length, 0),
  );
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.length;
  }
  return merged;
}

export function randomBytes(length: number): Uint8Array {
  const bytes = new Uint8Array(length);
  crypto.getRandomValues(bytes);
  return bytes;
}

export function generateDek(): Uint8Array {
  return randomBytes(KEY_LENGTH_BYTES);
}

export function generateKdfParameters(): KdfParameters {
  return {
    saltB64: bytesToBase64(randomBytes(KDF_SALT_LENGTH_BYTES)),
    timeCost: DEFAULT_KDF_TIME_COST,
    memoryKib: DEFAULT_KDF_MEMORY_KIB,
    parallelism: DEFAULT_KDF_PARALLELISM,
  };
}

/** A password in the one form a key is derived from: Unicode NFKC, with
 * nothing trimmed. The same password typed on another keyboard or operating
 * system can arrive as other code points, which this brings to the same
 * ones. */
export function normalizePassword(password: string): string {
  return password.normalize("NFKC");
}

/** The 32-byte key the master password derives, which wraps the data key,
 * with the password taken in its normalized form. Throws for an empty
 * password, which the derivation refuses. */
export async function deriveKek(
  password: string,
  parameters: KdfParameters,
): Promise<Uint8Array> {
  return argon2id({
    password: normalizePassword(password),
    salt: base64ToBytes(parameters.saltB64),
    iterations: parameters.timeCost,
    memorySize: parameters.memoryKib,
    parallelism: parameters.parallelism,
    hashLength: KEY_LENGTH_BYTES,
    outputType: "binary",
  });
}

async function importAesKey(key: Uint8Array): Promise<CryptoKey> {
  return crypto.subtle.importKey(
    "raw",
    key as BufferSource,
    { name: "AES-GCM" },
    false,
    ["encrypt", "decrypt"],
  );
}

/** Encrypt as the nonce followed by the ciphertext and its tag. `nonce` is
 * given only by the shared cases, which must produce the same bytes each
 * time: a nonce is never used twice under one key. */
export async function aeadEncrypt(
  key: Uint8Array,
  plaintext: Uint8Array,
  nonce: Uint8Array = randomBytes(AESGCM_NONCE_LENGTH_BYTES),
): Promise<Uint8Array> {
  if (nonce.length !== AESGCM_NONCE_LENGTH_BYTES) {
    throw new Error(
      `An AES-GCM nonce is ${AESGCM_NONCE_LENGTH_BYTES} bytes, got ${nonce.length}`,
    );
  }
  const aesKey = await importAesKey(key);
  const ciphertext = new Uint8Array(
    await crypto.subtle.encrypt(
      { name: "AES-GCM", iv: nonce as BufferSource },
      aesKey,
      plaintext as BufferSource,
    ),
  );
  const blob = new Uint8Array(nonce.length + ciphertext.length);
  blob.set(nonce, 0);
  blob.set(ciphertext, nonce.length);
  return blob;
}

export async function aeadDecrypt(
  key: Uint8Array,
  blob: Uint8Array,
): Promise<Uint8Array> {
  if (blob.length <= AESGCM_NONCE_LENGTH_BYTES) {
    throw new MalformedCiphertextError(
      `Ciphertext blob is too short (${blob.length} bytes) to contain a nonce`,
    );
  }
  const nonce = blob.slice(0, AESGCM_NONCE_LENGTH_BYTES);
  const ciphertext = blob.slice(AESGCM_NONCE_LENGTH_BYTES);
  const aesKey = await importAesKey(key);
  try {
    return new Uint8Array(
      await crypto.subtle.decrypt(
        { name: "AES-GCM", iv: nonce as BufferSource },
        aesKey,
        ciphertext as BufferSource,
      ),
    );
  } catch {
    throw new WrongPasswordOrCorruptDataError(
      "AEAD authentication failed: wrong key or corrupt data",
    );
  }
}

/** A data key's check value, as base64: what a bundle that wraps the key
 * carries, and what a write names the key its blob was sealed under by. */
export async function keyCheckOf(dek: Uint8Array): Promise<string> {
  const hmacKey = await crypto.subtle.importKey(
    "raw",
    dek as BufferSource,
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const check = await crypto.subtle.sign(
    "HMAC",
    hmacKey,
    new TextEncoder().encode(KEY_CHECK_LABEL),
  );
  return bytesToBase64(new Uint8Array(check));
}

/** The check value a bundle carries, as base64; null for a bundle that
 * carries none it can be judged by. */
export function keyCheckOfBundle(
  bundle: Pick<KeyBundle, "key_check">,
): string | null {
  const encoded: unknown = bundle.key_check;
  if (typeof encoded !== "string") return null;
  try {
    return bytesToBase64(base64ToBytes(encoded));
  } catch {
    return null;
  }
}

export async function wrapDekToBundle(
  dek: Uint8Array,
  password: string,
  keyEpoch: number,
): Promise<KeyBundle> {
  const parameters = generateKdfParameters();
  const kek = await deriveKek(password, parameters);
  const wrapped = await aeadEncrypt(kek, dek);
  return {
    kdf_salt: parameters.saltB64,
    kdf_time_cost: parameters.timeCost,
    kdf_memory_kib: parameters.memoryKib,
    kdf_parallelism: parameters.parallelism,
    wrapped_dek: bytesToBase64(wrapped),
    key_epoch: keyEpoch,
    key_check: await keyCheckOf(dek),
  };
}

function isWholeNumberBetween(
  value: unknown,
  least: number,
  most: number,
): value is number {
  return (
    typeof value === "number" &&
    Number.isInteger(value) &&
    value >= least &&
    value <= most
  );
}

/** Whether argon2id takes a bundle's salt and costs at all, by the ranges of
 * RFC 9106. The derivation throws for any other, with an error that says
 * nothing of the bundle. */
function isDerivableKdf(bundle: KeyBundle, salt: Uint8Array): boolean {
  return (
    salt.length >= KDF_SALT_MIN_LENGTH_BYTES &&
    isWholeNumberBetween(bundle.kdf_time_cost, 1, KDF_COST_MAX) &&
    isWholeNumberBetween(bundle.kdf_parallelism, 1, KDF_PARALLELISM_MAX) &&
    isWholeNumberBetween(
      bundle.kdf_memory_kib,
      KDF_MEMORY_MIN_KIB_PER_LANE * bundle.kdf_parallelism,
      KDF_COST_MAX,
    )
  );
}

/** The data key a bundle wraps. Throws `MalformedCiphertextError` for a
 * bundle that is damaged, which typing the password again cannot help, and
 * `WrongPasswordOrCorruptDataError` when the tag does not verify, which is
 * the sign of a wrong password. */
export async function unwrapBundle(
  bundle: KeyBundle,
  password: string,
): Promise<Uint8Array> {
  let wrappedDek: Uint8Array;
  let salt: Uint8Array;
  try {
    wrappedDek = base64ToBytes(bundle.wrapped_dek);
    salt = base64ToBytes(bundle.kdf_salt);
  } catch {
    throw new MalformedCiphertextError(
      "The stored key bundle's wrapped DEK or its salt is not valid base64",
    );
  }
  if (!isDerivableKdf(bundle, salt)) {
    throw new MalformedCiphertextError(
      "The stored key bundle's salt or costs are not ones argon2id takes",
    );
  }
  let kek: Uint8Array;
  try {
    kek = await deriveKek(password, {
      saltB64: bundle.kdf_salt,
      timeCost: bundle.kdf_time_cost,
      memoryKib: bundle.kdf_memory_kib,
      parallelism: bundle.kdf_parallelism,
    });
  } catch (error) {
    // A memory cost argon2id takes may still be more than can be allocated
    // here, which the derivation says with a RangeError.
    if (!(error instanceof RangeError)) throw error;
    throw new MalformedCiphertextError(
      "The stored key bundle's memory cost is more than argon2id can be given here",
    );
  }
  return aeadDecrypt(kek, wrappedDek);
}
