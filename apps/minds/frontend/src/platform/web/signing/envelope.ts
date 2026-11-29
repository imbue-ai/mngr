// The encrypted envelope of the signed path: a request sealed to a machine's
// key with HPKE (RFC 9180), and its answer opened with a key only that
// request's sender and the machine can derive, as Oblivious HTTP (RFC 9458)
// answers. `contract.ts` holds the shapes and the labels, and
// `libs/doorway/tests/vectors/signing/envelope.json` the cases the doorway's
// own implementation is held to as well.
//
// The workspace's container carries every request and answer, and an agent
// controls it. So what it carries is the same size for every small operation,
// and says neither which operation it is nor whether it was refused.

import { Aes256Gcm, CipherSuite, HkdfSha256 } from "@hpke/core";
import { DhkemX25519HkdfSha256 } from "@hpke/dhkem-x25519";
import { base64ToBytes, bytesToBase64 } from "../account/secretbox";
import {
  HPKE_REQUEST_INFO_LABEL,
  HPKE_RESPONSE_EXPORT_LABEL,
  PADDING_FIRST_SIZE_BYTES,
  PADDING_LENGTH_PREFIX_BYTES,
  PADDING_STEP_BYTES,
  RESPONSE_KEY_INFO,
  RESPONSE_NONCE_INFO,
} from "./contract";
import type {
  AnswerEnvelope,
  InnerAnswer,
  InnerRequest,
  RequestEnvelope,
} from "./contract";

const RESPONSE_SECRET_BYTES = 32;
const RESPONSE_KEY_BYTES = 32;
const RESPONSE_AEAD_NONCE_BYTES = 12;

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder("utf-8", { fatal: true });

/** An answer that is no envelope, does not open with this request's key, or
 * holds something other than a padded inner answer. */
export class UnreadableAnswerError extends Error {}

function suite(): CipherSuite {
  return new CipherSuite({
    kem: new DhkemX25519HkdfSha256(),
    kdf: new HkdfSha256(),
    aead: new Aes256Gcm(),
  });
}

function concatBytes(chunks: readonly Uint8Array[]): Uint8Array {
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

/** The first size, doubled as often as it takes to hold `length` bytes. */
function doubledSizeOf(length: number): number {
  let size = PADDING_FIRST_SIZE_BYTES;
  while (size < PADDING_LENGTH_PREFIX_BYTES + length) size *= 2;
  return size;
}

/** The size of the padded form of `length` bytes: the smallest of the
 * contract's sizes that holds them. */
export function paddedSizeOf(length: number): number {
  const heldBytes = PADDING_LENGTH_PREFIX_BYTES + length;
  return heldBytes > PADDING_STEP_BYTES
    ? Math.ceil(heldBytes / PADDING_STEP_BYTES) * PADDING_STEP_BYTES
    : doubledSizeOf(length);
}

/** The padded form of `bytes`: their length, the bytes, and zeros up to the
 * smallest of the sizes that holds them. */
export function pad(bytes: Uint8Array): Uint8Array {
  const padded = new Uint8Array(paddedSizeOf(bytes.length));
  new DataView(padded.buffer).setUint32(0, bytes.length);
  padded.set(bytes, PADDING_LENGTH_PREFIX_BYTES);
  return padded;
}

/** The bytes the padded form of an answer holds. Throws
 * `UnreadableAnswerError` for bytes that are no padded form. */
export function unpad(padded: Uint8Array): Uint8Array {
  if (padded.length < PADDING_LENGTH_PREFIX_BYTES)
    throw new UnreadableAnswerError("the padded form is cut short");
  const length = new DataView(
    padded.buffer,
    padded.byteOffset,
    padded.byteLength,
  ).getUint32(0);
  if (length > padded.length - PADDING_LENGTH_PREFIX_BYTES)
    throw new UnreadableAnswerError(
      "the padded form names more bytes than it holds",
    );
  // CLEANUP: a doorway from before phases 11 and 12 of
  // specs/web-desktop-consolidation pads an answer above 64 KiB by doubling.
  // Drop the doubled size here once phase 13 has moved every machine to a
  // doorway of these phases: an answer then has the one size `paddedSizeOf`
  // gives.
  if (
    padded.length !== paddedSizeOf(length) &&
    padded.length !== doubledSizeOf(length)
  )
    throw new UnreadableAnswerError(
      "the padded form is of no size that holds its bytes",
    );
  return padded.slice(
    PADDING_LENGTH_PREFIX_BYTES,
    PADDING_LENGTH_PREFIX_BYTES + length,
  );
}

/** The HPKE `info` of a request, which binds its envelope to the audience
 * and the signer it was made for. */
export function requestInfo(audience: string, signerKeyId: string): Uint8Array {
  const zero = new Uint8Array(1);
  return concatBytes([
    textEncoder.encode(HPKE_REQUEST_INFO_LABEL),
    zero,
    textEncoder.encode(audience),
    zero,
    textEncoder.encode(signerKeyId),
  ]);
}

/** The bytes an inner request is padded from. */
export function innerRequestBytes(inner: InnerRequest): Uint8Array {
  return textEncoder.encode(
    JSON.stringify({
      method: inner.method,
      path: inner.path,
      body: inner.body,
    }),
  );
}

/** The machine's encryption key, as its key answer names it. */
export interface MachineEncryptionKey {
  readonly keyId: string;
  /** The 32 bytes of the X25519 public key. */
  readonly publicKey: Uint8Array;
}

export interface SealOptions {
  readonly audience: string;
  /** The key id of the signature the envelope is sent under (`SHA256:...`). */
  readonly signerKeyId: string;
  /** The bytes HPKE's sender derives its ephemeral key from. Only the shared
   * cases give them: a request of the running app is sealed to a new key. */
  readonly ephemeralKeyMaterial?: Uint8Array;
}

/** A request as it is sent, with what opens the one answer to it. */
export interface SealedRequest {
  readonly envelope: RequestEnvelope;
  /** The inner answer of this request's answer. Throws
   * `UnreadableAnswerError` for anything else. */
  open(answer: unknown): Promise<InnerAnswer>;
}

function asBufferSource(bytes: Uint8Array): BufferSource {
  return bytes as BufferSource;
}

async function expand(
  secret: CryptoKey,
  salt: Uint8Array,
  info: string,
  byteCount: number,
): Promise<Uint8Array> {
  return new Uint8Array(
    await crypto.subtle.deriveBits(
      {
        name: "HKDF",
        hash: "SHA-256",
        salt: asBufferSource(salt),
        info: asBufferSource(textEncoder.encode(info)),
      },
      secret,
      byteCount * 8,
    ),
  );
}

function bytesOfBase64Member(value: unknown, name: string): Uint8Array {
  if (typeof value !== "string")
    throw new UnreadableAnswerError(`the answer names no ${name}`);
  try {
    return base64ToBytes(value);
  } catch {
    throw new UnreadableAnswerError(`the answer's ${name} is not base64`);
  }
}

async function openWith(
  responseSecret: Uint8Array,
  enc: Uint8Array,
  answer: unknown,
): Promise<InnerAnswer> {
  if (answer === null || typeof answer !== "object")
    throw new UnreadableAnswerError("the answer is no envelope");
  const envelope = answer as Partial<AnswerEnvelope>;
  const nonce = bytesOfBase64Member(envelope.nonce, "nonce");
  const ciphertext = bytesOfBase64Member(envelope.ciphertext, "ciphertext");
  const secret = await crypto.subtle.importKey(
    "raw",
    asBufferSource(responseSecret),
    "HKDF",
    false,
    ["deriveBits"],
  );
  const salt = concatBytes([enc, nonce]);
  const key = await crypto.subtle.importKey(
    "raw",
    asBufferSource(
      await expand(secret, salt, RESPONSE_KEY_INFO, RESPONSE_KEY_BYTES),
    ),
    "AES-GCM",
    false,
    ["decrypt"],
  );
  const iv = await expand(
    secret,
    salt,
    RESPONSE_NONCE_INFO,
    RESPONSE_AEAD_NONCE_BYTES,
  );
  let padded: Uint8Array;
  try {
    padded = new Uint8Array(
      await crypto.subtle.decrypt(
        { name: "AES-GCM", iv: asBufferSource(iv) },
        key,
        asBufferSource(ciphertext),
      ),
    );
  } catch {
    throw new UnreadableAnswerError(
      "the answer does not open with this request's key",
    );
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(textDecoder.decode(unpad(padded)));
  } catch (error) {
    if (error instanceof UnreadableAnswerError) throw error;
    throw new UnreadableAnswerError("the answer's plaintext is not JSON");
  }
  if (
    parsed === null ||
    typeof parsed !== "object" ||
    Array.isArray(parsed) ||
    !Number.isInteger((parsed as { status?: unknown }).status)
  )
    throw new UnreadableAnswerError("the answer's plaintext names no status");
  const inner = parsed as { status: number; body?: unknown };
  return { status: inner.status, body: inner.body ?? null };
}

/** Seal one inner request to a machine's key. */
export async function sealRequest(
  inner: InnerRequest,
  key: MachineEncryptionKey,
  options: SealOptions,
): Promise<SealedRequest> {
  const hpke = suite();
  const sender = await hpke.createSenderContext({
    recipientPublicKey: await hpke.kem.deserializePublicKey(key.publicKey),
    info: requestInfo(options.audience, options.signerKeyId),
    ...(options.ephemeralKeyMaterial === undefined
      ? {}
      : { ekm: options.ephemeralKeyMaterial }),
  });
  const enc = new Uint8Array(sender.enc);
  const ciphertext = new Uint8Array(
    await sender.seal(pad(innerRequestBytes(inner))),
  );
  const responseSecret = new Uint8Array(
    await sender.export(
      textEncoder.encode(HPKE_RESPONSE_EXPORT_LABEL),
      RESPONSE_SECRET_BYTES,
    ),
  );
  return {
    envelope: {
      key_id: key.keyId,
      enc: bytesToBase64(enc),
      ciphertext: bytesToBase64(ciphertext),
    },
    open: (answer) => openWith(responseSecret, enc, answer),
  };
}
