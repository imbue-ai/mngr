import { createHash, sign } from 'node:crypto';

import { fingerprintOf, parsePublicKeyLine, verifyEd25519, type AnswerKey } from './sshKeys.js';
import type { SignatureRefusalDetail } from './types.js';

/**
 * The signature profile of docs/signature_profile.md: the verifier of a
 * request, and the signers of an answer and of a stream's closing line.
 *
 * A fault here is a way for whoever reaches the signed listener to change
 * the machine's policy, so the verifier takes exactly one spelling of a
 * signed request, follows the profile's steps in the profile's order, and is
 * held to the profile's own cases (tests/vectors/signing/owner_exec_vectors.json).
 *
 * The one departure from that order is for a request whose body is too large
 * to read before its owner is known to have sent it: `verifyRequestHead`
 * runs every step but the digest, which is the only one that reads the body,
 * and the body is held to the digest once it has arrived.
 */

export const CONTENT_DIGEST_HEADER = 'Content-Digest';
export const AUDIENCE_HEADER = 'X-Exec-Audience';
export const PUBLIC_KEY_HEADER = 'X-Exec-Public-Key';
export const SIGNATURE_INPUT_HEADER = 'Signature-Input';
export const SIGNATURE_HEADER = 'Signature';

const REQUEST_TAG = 'imbue-owner-exec';
const RESPONSE_TAG = 'imbue-owner-exec-resp';
const STREAM_TAG = 'imbue-owner-exec-stream';
const SIGNATURE_LABEL = 'sig1';
const REQUEST_COMPONENTS = '("@method" "@path" "content-digest" "x-exec-audience" "x-exec-public-key")';
const RESPONSE_COMPONENTS = '("@status" "content-digest" "@method";req "@path";req "signature";key="sig1";req)';
const STREAM_COMPONENTS = '("stream-digest" "request-signature")';
const REQUEST_PARAMETER_NAMES = ['created', 'expires', 'nonce', 'tag', 'keyid'];
const ALGORITHM_PARAMETER_NAME = 'alg';
const ALGORITHM = 'ed25519';

/** How far a request's `created` may be from the doorway's clock, and how long a nonce is remembered at least. */
export const REQUEST_WINDOW_SECONDS = 60;
const LONGEST_REQUEST_LIFETIME_SECONDS = 300;
const NONCE_MIN_LENGTH = 16;
/**
 * How many nonces are remembered at once. Only a request that passed every
 * other step claims one, so reaching this takes an owner who sends that many
 * requests within a few minutes.
 */
const NONCE_CACHE_CAPACITY = 10_000;

// One parameter of a signature's input, in the one spelling a signer writes: a whole number, or a string with
// nothing escaped in it.
const PARAMETER_PATTERN = /;([a-z][a-z0-9_.*-]*)=(?:([0-9]{1,15})|"([\x20\x21\x23-\x5b\x5d-\x7e]*)")/y;
const SIGNATURE_PATTERN = /^sig1=:([A-Za-z0-9+/]+={0,2}):$/;
const ED25519_SIGNATURE_LENGTH_BYTES = 64;

/**
 * What the verifier reads of a request before its body. Each header is its
 * one value, and undefined when the request carries none or several.
 */
export interface SignedRequestHead {
  readonly method: string;
  /** The path the request names, with no query. */
  readonly path: string;
  readonly contentDigest: string | undefined;
  readonly audience: string | undefined;
  readonly publicKeyLine: string | undefined;
  readonly signatureInput: string | undefined;
  readonly signature: string | undefined;
}

/** A request as the verifier reads it whole. */
export interface SignedRequest extends SignedRequestHead {
  readonly body: Buffer;
}

/**
 * What a doorway makes of the audience a request names: the keys that may
 * sign for it, that it is not this doorway's, or that it is a workspace of
 * this doorway's with no web access.
 */
export type AudienceResolution =
  | {
      readonly kind: 'ACCEPTED';
      /** The 32 bytes of each Ed25519 key that may sign for the audience. */
      readonly authorizedKeys: readonly Buffer[];
      /** The host the audience names, where the doorway serves several, and undefined where it serves one. */
      readonly hostId: string | undefined;
    }
  | { readonly kind: 'WRONG_AUDIENCE' }
  | { readonly kind: 'WEB_ACCESS_CLOSED' };

export type RequestRefusal =
  | { readonly code: 'SIGNATURE_REFUSED'; readonly detail: SignatureRefusalDetail }
  | { readonly code: 'CLOCK_REFUSED' }
  | { readonly code: 'WEB_ACCESS_CLOSED' };

export type RequestVerdict =
  | {
      readonly isAccepted: true;
      /** The fingerprint of the key that signed, as the request's signature names it. */
      readonly keyId: string;
      readonly hostId: string | undefined;
    }
  | { readonly isAccepted: false; readonly refusal: RequestRefusal };

/** The nonces of the requests accepted lately, each remembered until its request could no longer be accepted. */
export class NonceCache {
  private readonly forgetAtByNonce = new Map<string, number>();
  private readonly capacity: number;

  constructor(capacity: number = NONCE_CACHE_CAPACITY) {
    this.capacity = capacity;
  }

  /**
   * Remember a nonce until `forgetAtSeconds`. Answers false for one that is
   * remembered already, and for any nonce while the cache is full: a request
   * whose nonce cannot be remembered cannot be told from one sent twice.
   */
  claim(nonce: string, nowSeconds: number, forgetAtSeconds: number): boolean {
    for (const [remembered, forgetAt] of this.forgetAtByNonce) {
      if (forgetAt <= nowSeconds) {
        this.forgetAtByNonce.delete(remembered);
      }
    }
    if (this.forgetAtByNonce.has(nonce) || this.forgetAtByNonce.size >= this.capacity) {
      return false;
    }
    this.forgetAtByNonce.set(nonce, forgetAtSeconds);
    return true;
  }
}

/** The RFC 9530 `Content-Digest` of a body. */
export function contentDigestOf(body: Buffer): string {
  return `sha-256=:${createHash('sha256').update(body).digest('base64')}:`;
}

/**
 * The base64 of a request's `sig1` signature, which an answer is bound to,
 * or null when the request carries no signature in the one form the profile
 * has.
 */
export function requestSignatureOf(signatureHeader: string | undefined): string | null {
  return SIGNATURE_PATTERN.exec(signatureHeader ?? '')?.[1] ?? null;
}

interface RequestParameters {
  /** Everything after `sig1=`, as the request spelled it, which is what the signature covers. */
  readonly text: string;
  readonly created: number;
  readonly expires: number;
  readonly nonce: string;
  readonly keyId: string;
}

/** The parameters of a request's signature, or null for an input that is not exactly the profile's. */
function parseSignatureInput(signatureInput: string | undefined): RequestParameters | null {
  const prefix = `${SIGNATURE_LABEL}=${REQUEST_COMPONENTS}`;
  if (signatureInput === undefined || !signatureInput.startsWith(prefix)) {
    return null;
  }
  const names: string[] = [];
  const wholeNumbers = new Map<string, number>();
  const strings = new Map<string, string>();
  let offset = prefix.length;
  while (offset < signatureInput.length) {
    PARAMETER_PATTERN.lastIndex = offset;
    const match = PARAMETER_PATTERN.exec(signatureInput);
    if (match?.[1] === undefined) {
      return null;
    }
    names.push(match[1]);
    if (match[2] !== undefined) {
      wholeNumbers.set(match[1], Number(match[2]));
    } else {
      strings.set(match[1], match[3] ?? '');
    }
    offset = PARAMETER_PATTERN.lastIndex;
  }
  const required = names.filter((name) => name !== ALGORITHM_PARAMETER_NAME);
  if (
    names.length - required.length > 1 ||
    required.length !== REQUEST_PARAMETER_NAMES.length ||
    required.some((name, index) => name !== REQUEST_PARAMETER_NAMES[index])
  ) {
    return null;
  }
  const created = wholeNumbers.get('created');
  const expires = wholeNumbers.get('expires');
  const nonce = strings.get('nonce');
  const keyId = strings.get('keyid');
  if (
    created === undefined ||
    expires === undefined ||
    nonce === undefined ||
    keyId === undefined ||
    strings.get('tag') !== REQUEST_TAG ||
    nonce.length < NONCE_MIN_LENGTH ||
    (names.includes(ALGORITHM_PARAMETER_NAME) && strings.get(ALGORITHM_PARAMETER_NAME) !== ALGORITHM)
  ) {
    return null;
  }
  return { text: signatureInput.slice(SIGNATURE_LABEL.length + 1), created, expires, nonce, keyId };
}

/** The 64 bytes of a request's signature, or null for a header that does not hold exactly them. */
function signatureBytesOf(signatureHeader: string | undefined): Buffer | null {
  const encoded = requestSignatureOf(signatureHeader);
  if (encoded === null) {
    return null;
  }
  const signature = Buffer.from(encoded, 'base64');
  return signature.length === ED25519_SIGNATURE_LENGTH_BYTES && signature.toString('base64') === encoded
    ? signature
    : null;
}

function signatureRefused(detail: SignatureRefusalDetail): RequestRefusal {
  return { code: 'SIGNATURE_REFUSED', detail };
}

/** What the first four steps make of a request that passes them, which the later steps go on from. */
interface IdentifiedRequest {
  readonly audience: string;
  readonly publicKeyLine: string;
  /** The 32 bytes of the key the request presents, which may sign for its audience. */
  readonly publicKey: Buffer;
  readonly parameters: RequestParameters;
  /** The 64 bytes of the request's signature. */
  readonly signature: Buffer;
  readonly hostId: string | undefined;
}

function isRefusal(outcome: IdentifiedRequest | RequestRefusal): outcome is RequestRefusal {
  return 'code' in outcome;
}

/** Steps 1 to 4: whose the request is, and that it is of this minute. None of them reads the body. */
function identifyRequest(
  request: SignedRequestHead,
  resolveAudience: (audience: string) => AudienceResolution,
  nowSeconds: number
): IdentifiedRequest | RequestRefusal {
  // 1. The audience is this doorway's own.
  if (request.audience === undefined) {
    return signatureRefused('WRONG_AUDIENCE');
  }
  const audience = resolveAudience(request.audience);
  if (audience.kind === 'WEB_ACCESS_CLOSED') {
    return { code: 'WEB_ACCESS_CLOSED' };
  }
  if (audience.kind === 'WRONG_AUDIENCE') {
    return signatureRefused('WRONG_AUDIENCE');
  }

  // 2. The key presented is an Ed25519 key that may sign for the audience.
  if (request.publicKeyLine === undefined) {
    return signatureRefused('MALFORMED');
  }
  const publicKey = parsePublicKeyLine(request.publicKeyLine);
  if (publicKey === null || !audience.authorizedKeys.some((authorized) => authorized.equals(publicKey))) {
    return signatureRefused('UNKNOWN_KEY');
  }

  // 3. One `sig1` signature over exactly the profile's components and parameters, by the key presented.
  const parameters = parseSignatureInput(request.signatureInput);
  const signature = signatureBytesOf(request.signature);
  if (parameters === null || signature === null || parameters.keyId !== fingerprintOf(publicKey)) {
    return signatureRefused('MALFORMED');
  }

  // 4. The request is of this minute, by the doorway's clock.
  const { created, expires } = parameters;
  if (!(created < expires && expires <= created + LONGEST_REQUEST_LIFETIME_SECONDS)) {
    return signatureRefused('MALFORMED');
  }
  if (Math.abs(nowSeconds - created) > REQUEST_WINDOW_SECONDS || nowSeconds >= expires) {
    return { code: 'CLOCK_REFUSED' };
  }
  return {
    audience: request.audience,
    publicKeyLine: request.publicKeyLine,
    publicKey,
    parameters,
    signature,
    hostId: audience.hostId,
  };
}

/** Step 5: whether the digest a request names is its body's. */
function isDigestOf(contentDigest: string | undefined, body: Buffer): contentDigest is string {
  return contentDigest === contentDigestOf(body);
}

/**
 * Step 5 for a body that was read after the steps that need none: null for
 * a body the digest is of, and the refusal for any other.
 */
export function verifyContentDigest(contentDigest: string | undefined, body: Buffer): RequestRefusal | null {
  return isDigestOf(contentDigest, body) ? null : signatureRefused('BAD_DIGEST');
}

/**
 * Steps 6 and 7: the signature verifies over the covered components, which
 * hold the digest the request names and not its body, and the nonce is new.
 */
function acceptSignature(
  request: SignedRequestHead,
  contentDigest: string,
  identified: IdentifiedRequest,
  nowSeconds: number,
  nonces: NonceCache
): RequestVerdict {
  const { publicKey, parameters, signature } = identified;
  // 6. The signature verifies over the covered components.
  const signatureBase = [
    `"@method": ${request.method}`,
    `"@path": ${request.path}`,
    `"content-digest": ${contentDigest}`,
    `"x-exec-audience": ${identified.audience}`,
    `"x-exec-public-key": ${identified.publicKeyLine}`,
    `"@signature-params": ${parameters.text}`,
  ].join('\n');
  if (!verifyEd25519(publicKey, Buffer.from(signatureBase, 'utf-8'), signature)) {
    return { isAccepted: false, refusal: signatureRefused('BAD_SIGNATURE') };
  }

  // 7. The nonce is new. It is remembered for as long as steps 4 to 6 would accept the request again.
  const forgetAtSeconds = Math.max(nowSeconds + REQUEST_WINDOW_SECONDS, parameters.expires);
  if (!nonces.claim(parameters.nonce, nowSeconds, forgetAtSeconds)) {
    return { isAccepted: false, refusal: signatureRefused('REPLAYED') };
  }
  return { isAccepted: true, keyId: parameters.keyId, hostId: identified.hostId };
}

/**
 * Verify one request, by the profile's steps in the profile's order. The
 * nonce is claimed last, so a request that fails an earlier step uses none up.
 */
export function verifyRequest(
  request: SignedRequest,
  resolveAudience: (audience: string) => AudienceResolution,
  nowSeconds: number,
  nonces: NonceCache
): RequestVerdict {
  const identified = identifyRequest(request, resolveAudience, nowSeconds);
  if (isRefusal(identified)) {
    return { isAccepted: false, refusal: identified };
  }
  if (!isDigestOf(request.contentDigest, request.body)) {
    return { isAccepted: false, refusal: signatureRefused('BAD_DIGEST') };
  }
  return acceptSignature(request, request.contentDigest, identified, nowSeconds, nonces);
}

/**
 * Verify a request by every step that needs no body, in the profile's order,
 * and claim its nonce: for a request whose body is too large to read before
 * its owner is known to have sent it. The signature covers the digest the
 * request names, so a request that passes is one its owner signed for a body
 * of that digest, and its body is then held to it with
 * `verifyContentDigest`.
 *
 * The nonce is claimed before the body is read, so the same headers sent a
 * second time are refused with nothing of the second body read. A body that
 * then fails its digest has used its nonce up, which a request that is
 * verified whole never does.
 */
export function verifyRequestHead(
  request: SignedRequestHead,
  resolveAudience: (audience: string) => AudienceResolution,
  nowSeconds: number,
  nonces: NonceCache
): RequestVerdict {
  const identified = identifyRequest(request, resolveAudience, nowSeconds);
  if (isRefusal(identified)) {
    return { isAccepted: false, refusal: identified };
  }
  // A request that names no digest names none its body could be held to.
  if (request.contentDigest === undefined) {
    return { isAccepted: false, refusal: signatureRefused('BAD_DIGEST') };
  }
  return acceptSignature(request, request.contentDigest, identified, nowSeconds, nonces);
}

/** The request an answer is bound to. */
export interface AnsweredRequest {
  readonly method: string;
  readonly path: string;
  /** The base64 of the request's `sig1` signature. */
  readonly signature: string;
}

/** The headers that sign an answer. */
export interface AnswerSignatureHeaders {
  readonly [CONTENT_DIGEST_HEADER]: string;
  readonly [SIGNATURE_INPUT_HEADER]: string;
  readonly [SIGNATURE_HEADER]: string;
}

/**
 * Sign an answer: its status and its body's digest, bound to the method, the
 * path and the signature of the request it answers, so that it cannot be
 * passed off as the answer to another.
 */
export function signAnswer(
  key: AnswerKey,
  status: number,
  body: Buffer,
  request: AnsweredRequest,
  createdSeconds: number
): AnswerSignatureHeaders {
  const contentDigest = contentDigestOf(body);
  const signedAt = `created=${String(createdSeconds)}`;
  const parameters = `${RESPONSE_COMPONENTS};${signedAt};tag="${RESPONSE_TAG}";keyid="${key.keyId}"`;
  const signatureBase = [
    `"@status": ${String(status)}`,
    `"content-digest": ${contentDigest}`,
    `"@method";req: ${request.method}`,
    `"@path";req: ${request.path}`,
    `"signature";key="sig1";req: :${request.signature}:`,
    `"@signature-params": ${parameters}`,
  ].join('\n');
  const signature = sign(null, Buffer.from(signatureBase, 'utf-8'), key.privateKey).toString('base64');
  return {
    [CONTENT_DIGEST_HEADER]: contentDigest,
    [SIGNATURE_INPUT_HEADER]: `${SIGNATURE_LABEL}=${parameters}`,
    [SIGNATURE_HEADER]: `${SIGNATURE_LABEL}=:${signature}:`,
  };
}

/** The last line of a streamed answer: the signature over every byte before it. */
export interface StreamTrailer {
  readonly type: 'signature';
  readonly created: number;
  readonly keyid: string;
  readonly tag: typeof STREAM_TAG;
  /** The base64 of the signature. */
  readonly signature: string;
}

/**
 * Sign the closing line of a stream: the digest of every byte sent before
 * it, bound to the signature of the request the stream answers. No operation
 * streams yet, and the one that first does signs its stream with this.
 */
export function signStreamTrailer(
  key: AnswerKey,
  streamBytes: Buffer,
  requestSignature: string,
  createdSeconds: number
): StreamTrailer {
  const signedAt = `created=${String(createdSeconds)}`;
  const signatureBase = [
    `"stream-digest": ${contentDigestOf(streamBytes)}`,
    `"request-signature": :${requestSignature}:`,
    `"@signature-params": ${STREAM_COMPONENTS};${signedAt};keyid="${key.keyId}";tag="${STREAM_TAG}"`,
  ].join('\n');
  return {
    type: 'signature',
    created: createdSeconds,
    keyid: key.keyId,
    tag: STREAM_TAG,
    signature: sign(null, Buffer.from(signatureBase, 'utf-8'), key.privateKey).toString('base64'),
  };
}
