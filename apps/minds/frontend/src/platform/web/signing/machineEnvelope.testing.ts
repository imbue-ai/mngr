// The machine's side of the envelope, for the tests: opening a request with
// the machine's private key and sealing its answer, as section 4.3 of
// specs/web-desktop-consolidation/phase_9_signed_path.md has a doorway do
// them. Deliberately NOT named *.test.ts so vitest does not collect it.

import { Aes256Gcm, CipherSuite, HkdfSha256 } from "@hpke/core";
import { DhkemX25519HkdfSha256 } from "@hpke/dhkem-x25519";
import {
  base64ToBytes,
  bytesToBase64,
  randomBytes,
} from "../account/secretbox";
import {
  HPKE_RESPONSE_EXPORT_LABEL,
  RESPONSE_KEY_INFO,
  RESPONSE_NONCE_BYTES,
  RESPONSE_NONCE_INFO,
} from "./contract";
import type {
  AnswerEnvelope,
  InnerAnswer,
  InnerRequest,
  RequestEnvelope,
} from "./contract";
import { pad, requestInfo, unpad } from "./envelope";

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder();

/** A request a machine opened, and what seals the answer to it. */
export interface OpenedRequest {
  readonly inner: InnerRequest;
  /** The answer's envelope for an inner answer. `nonce` is the answer's own
   * random value; a new one when left out. */
  seal(answer: InnerAnswer, nonce?: Uint8Array): Promise<AnswerEnvelope>;
  /** The answer's envelope for any plaintext, padded. */
  sealBytes(plaintext: Uint8Array, nonce?: Uint8Array): Promise<AnswerEnvelope>;
  /** The answer's envelope for bytes that are padded already, as a doorway
   * of another build pads them. */
  sealPadded(padded: Uint8Array, nonce?: Uint8Array): Promise<AnswerEnvelope>;
}

async function hkdf(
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
        salt: salt as BufferSource,
        info: textEncoder.encode(info) as BufferSource,
      },
      secret,
      byteCount * 8,
    ),
  );
}

/** The X25519 key pair a machine derives from `seed`, as raw bytes. */
export async function machineEncryptionKeys(
  seed: Uint8Array,
): Promise<{ privateKey: Uint8Array; publicKey: Uint8Array }> {
  const kem = new DhkemX25519HkdfSha256();
  const pair = await kem.deriveKeyPair(seed);
  return {
    privateKey: new Uint8Array(await kem.serializePrivateKey(pair.privateKey)),
    publicKey: new Uint8Array(await kem.serializePublicKey(pair.publicKey)),
  };
}

/** The id a doorway names an encryption key by: the first 8 bytes of the
 * SHA-256 of the public key, in hex. */
export async function encryptionKeyIdOf(
  publicKey: Uint8Array,
): Promise<string> {
  const digest = new Uint8Array(
    await crypto.subtle.digest("SHA-256", publicKey as BufferSource),
  );
  return Array.from(digest.slice(0, 8), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
}

/** The inner request a plaintext holds, as a doorway reads one: exactly a
 * method, a path and a body, the body `null` or an object. Throws for
 * anything else, which a doorway refuses. */
function innerRequestOf(plaintext: string): InnerRequest {
  const parsed = JSON.parse(plaintext) as unknown;
  const isObject = (value: unknown): value is Record<string, unknown> =>
    value !== null && typeof value === "object" && !Array.isArray(value);
  if (!isObject(parsed) || Object.keys(parsed).length !== 3)
    throw new Error("the plaintext is no inner request");
  const { method, path, body } = parsed;
  if (
    (method !== "GET" && method !== "POST") ||
    typeof path !== "string" ||
    (body !== null && !isObject(body))
  )
    throw new Error("the plaintext is no inner request");
  return { method, path, body };
}

/** Open a request's envelope with the machine's private key. Throws when it
 * was sealed to another key, or for another audience or signer, or holds
 * what is no inner request. */
export async function openRequestAsMachine(
  machinePrivateKey: Uint8Array,
  envelope: RequestEnvelope,
  audience: string,
  signerKeyId: string,
): Promise<OpenedRequest> {
  const suite = new CipherSuite({
    kem: new DhkemX25519HkdfSha256(),
    kdf: new HkdfSha256(),
    aead: new Aes256Gcm(),
  });
  const enc = base64ToBytes(envelope.enc);
  const recipient = await suite.createRecipientContext({
    recipientKey: await suite.kem.deserializePrivateKey(machinePrivateKey),
    enc,
    info: requestInfo(audience, signerKeyId),
  });
  const padded = new Uint8Array(
    await recipient.open(base64ToBytes(envelope.ciphertext)),
  );
  const unpadded = unpad(padded);
  // A doorway takes a request in the one padded form the contract has, to
  // the byte, where this tab takes an answer in either of two sizes.
  const canonical = pad(unpadded);
  if (
    canonical.length !== padded.length ||
    canonical.some((byte, index) => byte !== padded[index])
  )
    throw new Error("the plaintext is not the padded form of a request");
  const inner = innerRequestOf(textDecoder.decode(unpadded));
  const responseSecret = await crypto.subtle.importKey(
    "raw",
    await recipient.export(textEncoder.encode(HPKE_RESPONSE_EXPORT_LABEL), 32),
    "HKDF",
    false,
    ["deriveBits"],
  );

  async function sealPadded(
    padded: Uint8Array,
    nonce: Uint8Array = randomBytes(RESPONSE_NONCE_BYTES),
  ): Promise<AnswerEnvelope> {
    const salt = new Uint8Array([...enc, ...nonce]);
    const key = await crypto.subtle.importKey(
      "raw",
      (await hkdf(responseSecret, salt, RESPONSE_KEY_INFO, 32)) as BufferSource,
      "AES-GCM",
      false,
      ["encrypt"],
    );
    const iv = await hkdf(responseSecret, salt, RESPONSE_NONCE_INFO, 12);
    const ciphertext = new Uint8Array(
      await crypto.subtle.encrypt(
        { name: "AES-GCM", iv: iv as BufferSource },
        key,
        padded as BufferSource,
      ),
    );
    return {
      nonce: bytesToBase64(nonce),
      ciphertext: bytesToBase64(ciphertext),
    };
  }

  const sealBytes = (
    plaintext: Uint8Array,
    nonce?: Uint8Array,
  ): Promise<AnswerEnvelope> => sealPadded(pad(plaintext), nonce);

  return {
    inner,
    seal: (answer, nonce) =>
      sealBytes(
        textEncoder.encode(
          JSON.stringify({ status: answer.status, body: answer.body }),
        ),
        nonce,
      ),
    sealBytes,
    sealPadded,
  };
}
