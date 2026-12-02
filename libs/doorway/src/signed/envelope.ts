import {
  createCipheriv,
  createHash,
  createPrivateKey,
  createPublicKey,
  hkdfSync,
  randomBytes,
  type webcrypto,
} from 'node:crypto';

import { Aes256Gcm, CipherSuite, HkdfSha256, HpkeError, type RecipientContext } from '@hpke/core';
import { DhkemX25519HkdfSha256 } from '@hpke/dhkem-x25519';

import { isJsonObject, memberOf, parseJson, type JsonObject, type JsonValue } from '../policy/json.js';
import {
  HPKE_REQUEST_INFO_LABEL,
  HPKE_RESPONSE_EXPORT_LABEL,
  HPKE_SUITE_NAME,
  PADDING_FIRST_SIZE_BYTES,
  PADDING_LENGTH_PREFIX_BYTES,
  PADDING_STEP_BYTES,
  RESPONSE_KEY_INFO,
  RESPONSE_NONCE_BYTES,
  RESPONSE_NONCE_INFO,
  type AnswerEnvelope,
  type InnerAnswer,
  type InnerRequest,
  type RequestEnvelope,
  type SignedKeyAnswer,
} from './types.js';

/**
 * The encryption of the signed path, as section 4.3 of
 * specs/web-desktop-consolidation/phase_9_signed_path.md has it: a request is
 * sealed to the doorway's key with HPKE, and its answer under a key derived
 * from that request's own HPKE context, so only the doorway can answer and
 * only the request's sender can read the answer.
 */

const KEY_ID_BYTES = 8;
const X25519_KEY_BYTES = 32;
const RESPONSE_SECRET_BYTES = 32;
const AES_256_KEY_BYTES = 32;
const AES_GCM_NONCE_BYTES = 12;
const INFO_SEPARATOR = Buffer.from([0]);
// What precedes the 32 bytes of an X25519 private key in the form Node.js reads one in (RFC 8410).
const X25519_PKCS8_PREFIX = Buffer.from('302e020100300506032b656e04220420', 'hex');

/** The suite every request is sealed and opened with: the one `HPKE_SUITE_NAME` names. */
export function createSuite(): CipherSuite {
  return new CipherSuite({ kem: new DhkemX25519HkdfSha256(), kdf: new HkdfSha256(), aead: new Aes256Gcm() });
}

/** The size of the padded form of `length` bytes: the smallest of the contract's sizes that holds them. */
export function paddedSizeOf(length: number): number {
  const heldBytes = PADDING_LENGTH_PREFIX_BYTES + length;
  if (heldBytes > PADDING_STEP_BYTES) {
    return Math.ceil(heldBytes / PADDING_STEP_BYTES) * PADDING_STEP_BYTES;
  }
  let size = PADDING_FIRST_SIZE_BYTES;
  while (size < heldBytes) {
    size *= 2;
  }
  return size;
}

/** The padded form of some bytes: their length, the bytes, and zeros up to the smallest size that holds them. */
export function pad(bytes: Buffer): Buffer {
  const padded = Buffer.alloc(paddedSizeOf(bytes.length));
  padded.writeUInt32BE(bytes.length);
  bytes.copy(padded, PADDING_LENGTH_PREFIX_BYTES);
  return padded;
}

/**
 * The bytes a padded form holds, or null for bytes that are not the padded
 * form of anything: another size than the one that holds them, or anything
 * but zeros after them.
 */
export function unpad(padded: Buffer): Buffer | null {
  if (padded.length < PADDING_FIRST_SIZE_BYTES) {
    return null;
  }
  const length = padded.readUInt32BE();
  const end = PADDING_LENGTH_PREFIX_BYTES + length;
  if (padded.length !== paddedSizeOf(length)) {
    return null;
  }
  const filler = padded.subarray(end);
  return filler.equals(Buffer.alloc(filler.length))
    ? Buffer.from(padded.subarray(PADDING_LENGTH_PREFIX_BYTES, end))
    : null;
}

/** The one spelling of base64 a member of an envelope has, decoded, or null for any other text. */
function decodeBase64(text: string): Buffer | null {
  const bytes = Buffer.from(text, 'base64');
  return bytes.toString('base64') === text ? bytes : null;
}

function stringMember(object: JsonObject, key: string): string | null {
  const value = memberOf(object, key);
  return typeof value === 'string' ? value : null;
}

/** A request's envelope as its body's text holds it, or null for a body that is no envelope. */
export function parseRequestEnvelope(text: string): RequestEnvelope | null {
  let parsed: JsonValue;
  try {
    parsed = parseJson(text);
  } catch (error) {
    if (error instanceof SyntaxError) {
      return null;
    }
    throw error;
  }
  if (!isJsonObject(parsed) || Object.keys(parsed).length !== 3) {
    return null;
  }
  const keyId = stringMember(parsed, 'key_id');
  const enc = stringMember(parsed, 'enc');
  const ciphertext = stringMember(parsed, 'ciphertext');
  return keyId === null || enc === null || ciphertext === null ? null : { key_id: keyId, enc, ciphertext };
}

/** The inner request a plaintext holds, or null for a plaintext that is not the padded form of exactly one. */
function parseInnerRequest(plaintext: Buffer): InnerRequest | null {
  const unpadded = unpad(plaintext);
  if (unpadded === null) {
    return null;
  }
  let parsed: JsonValue;
  try {
    parsed = parseJson(unpadded.toString('utf-8'));
  } catch (error) {
    if (error instanceof SyntaxError) {
      return null;
    }
    throw error;
  }
  if (!isJsonObject(parsed) || Object.keys(parsed).length !== 3) {
    return null;
  }
  const method = memberOf(parsed, 'method');
  const path = stringMember(parsed, 'path');
  const body = memberOf(parsed, 'body');
  if ((method !== 'GET' && method !== 'POST') || path === null || (body !== null && !isJsonObject(body))) {
    return null;
  }
  return { method, path, body };
}

/** A request the doorway opened, which is what its answer is sealed for. */
export interface OpenedRequest {
  readonly inner: InnerRequest;
  /** Seal the answer to this request. `nonce` is 32 bytes never used before, which only the cases fix. */
  seal(answer: InnerAnswer, nonce?: Buffer): AnswerEnvelope;
}

function sealAnswer(responseSecret: Buffer, enc: Buffer, answer: InnerAnswer, nonce: Buffer): AnswerEnvelope {
  const salt = Buffer.concat([enc, nonce]);
  const key = Buffer.from(hkdfSync('sha256', responseSecret, salt, RESPONSE_KEY_INFO, AES_256_KEY_BYTES));
  const aeadNonce = Buffer.from(hkdfSync('sha256', responseSecret, salt, RESPONSE_NONCE_INFO, AES_GCM_NONCE_BYTES));
  const cipher = createCipheriv('aes-256-gcm', key, aeadNonce);
  const plaintext = pad(Buffer.from(JSON.stringify({ status: answer.status, body: answer.body }), 'utf-8'));
  const ciphertext = Buffer.concat([cipher.update(plaintext), cipher.final(), cipher.getAuthTag()]);
  return { nonce: nonce.toString('base64'), ciphertext: ciphertext.toString('base64') };
}

/**
 * The key requests are encrypted to: an X25519 key pair a doorway makes when
 * it starts and keeps in memory alone, so nothing sealed to it can be opened
 * once the doorway has stopped.
 */
export class EnvelopeKey {
  private readonly suite: CipherSuite;
  private readonly privateKey: webcrypto.CryptoKey;
  /** The first 8 bytes of the SHA-256 of the public key, in hex. */
  readonly keyId: string;
  /** The 32 bytes of the public key, in base64. */
  readonly publicKey: string;

  private constructor(suite: CipherSuite, privateKey: webcrypto.CryptoKey, publicKey: Buffer) {
    this.suite = suite;
    this.privateKey = privateKey;
    this.keyId = createHash('sha256').update(publicKey).digest().subarray(0, KEY_ID_BYTES).toString('hex');
    this.publicKey = publicKey.toString('base64');
  }

  static async generate(): Promise<EnvelopeKey> {
    const suite = createSuite();
    const keyPair = await suite.kem.generateKeyPair();
    return new EnvelopeKey(
      suite,
      keyPair.privateKey,
      Buffer.from(await suite.kem.serializePublicKey(keyPair.publicKey))
    );
  }

  /** The key pair whose private half is the 32 bytes given, which only the cases fix. */
  static async fromPrivateKeyBytes(privateKeyBytes: Buffer): Promise<EnvelopeKey> {
    const suite = createSuite();
    const publicKey = createPublicKey(
      createPrivateKey({ key: Buffer.concat([X25519_PKCS8_PREFIX, privateKeyBytes]), format: 'der', type: 'pkcs8' })
    )
      .export({ format: 'der', type: 'spki' })
      .subarray(-X25519_KEY_BYTES);
    return new EnvelopeKey(suite, await suite.kem.deserializePrivateKey(privateKeyBytes), Buffer.from(publicKey));
  }

  /** The answer to the key request, at the doorway's clock. */
  keyAnswer(nowSeconds: number): SignedKeyAnswer {
    return { key_id: this.keyId, public_key: this.publicKey, suite: HPKE_SUITE_NAME, now: nowSeconds };
  }

  /**
   * Open a request's envelope, sealed for `audience` by the holder of the
   * key `signerKeyId` names. Resolves to null for an envelope that does not
   * open under this key for those two, or whose plaintext is no inner request.
   */
  async open(envelope: RequestEnvelope, audience: string, signerKeyId: string): Promise<OpenedRequest | null> {
    const enc = decodeBase64(envelope.enc);
    const ciphertext = decodeBase64(envelope.ciphertext);
    if (enc?.length !== X25519_KEY_BYTES || ciphertext === null) {
      return null;
    }
    const info = Buffer.concat([
      Buffer.from(HPKE_REQUEST_INFO_LABEL, 'utf-8'),
      INFO_SEPARATOR,
      Buffer.from(audience, 'utf-8'),
      INFO_SEPARATOR,
      Buffer.from(signerKeyId, 'utf-8'),
    ]);
    let recipient: RecipientContext;
    let plaintext: Buffer;
    try {
      recipient = await this.suite.createRecipientContext({ recipientKey: this.privateKey, enc, info });
      plaintext = Buffer.from(await recipient.open(ciphertext));
    } catch (error) {
      if (error instanceof HpkeError) {
        return null;
      }
      throw error;
    }
    const inner = parseInnerRequest(plaintext);
    if (inner === null) {
      return null;
    }
    const responseSecret = Buffer.from(
      await recipient.export(Buffer.from(HPKE_RESPONSE_EXPORT_LABEL, 'utf-8'), RESPONSE_SECRET_BYTES)
    );
    return {
      inner,
      seal: (answer, nonce = randomBytes(RESPONSE_NONCE_BYTES)) => sealAnswer(responseSecret, enc, answer, nonce),
    };
  }
}
