import {
  createDecipheriv,
  createHash,
  createPublicKey,
  generateKeyPairSync,
  hkdfSync,
  randomBytes,
  sign,
  verify,
  type KeyObject,
} from 'node:crypto';
import { readFileSync } from 'node:fs';
import type * as http from 'node:http';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { Aes256Gcm, CipherSuite, HkdfSha256 } from '@hpke/core';
import { DhkemX25519HkdfSha256 } from '@hpke/dhkem-x25519';

import {
  ENVELOPE_CONTENT_TYPE,
  HPKE_REQUEST_INFO_LABEL,
  HPKE_RESPONSE_EXPORT_LABEL,
  PADDING_FIRST_SIZE_BYTES,
  PADDING_LENGTH_PREFIX_BYTES,
  PADDING_STEP_BYTES,
  RESPONSE_KEY_INFO,
  RESPONSE_NONCE_INFO,
  SIGNED_ENVELOPE_PATH,
  SIGNED_KEY_PATH,
  type AnswerEnvelope,
  type InnerAnswer,
  type InnerRequest,
  type RequestEnvelope,
  type SignedKeyAnswer,
  type SignedRefusal,
} from '../src/signed/types.js';
import { requestOverTcp, type HttpAnswer } from './support.js';

/**
 * A client of the signed path, written for the tests apart from the
 * doorway's own code: it signs and seals as a web client's tab does, and
 * verifies and opens what comes back, so a test that drives the listener
 * with it holds both directions to the profile and to the envelope.
 */

const SPKI_PREFIX = Buffer.from('302a300506032b6570032100', 'hex');
const ED25519_KEY_BYTES = 32;
const GCM_TAG_BYTES = 16;
const RESPONSE_COMPONENTS = '("@status" "content-digest" "@method";req "@path";req "signature";key="sig1";req)';
const ANSWER_WINDOW_SECONDS = 300;

function sshString(value: Buffer): Buffer {
  const length = Buffer.alloc(4);
  length.writeUInt32BE(value.length);
  return Buffer.concat([length, value]);
}

function wireFormOf(publicKey: Buffer): Buffer {
  return Buffer.concat([sshString(Buffer.from('ssh-ed25519')), sshString(publicKey)]);
}

export function publicKeyLineOf(publicKey: Buffer): string {
  return `ssh-ed25519 ${wireFormOf(publicKey).toString('base64')}`;
}

export function keyIdOf(publicKey: Buffer): string {
  return `SHA256:${createHash('sha256').update(wireFormOf(publicKey)).digest('base64').replace(/=+$/, '')}`;
}

/** The 32 bytes of the key an `ssh-ed25519` line names. */
export function publicKeyOfLine(line: string): Buffer {
  const wireForm = Buffer.from(line.trim().split(/\s+/)[1] ?? '', 'base64');
  return wireForm.subarray(wireForm.length - ED25519_KEY_BYTES);
}

function contentDigestOf(body: Buffer): string {
  return `sha-256=:${createHash('sha256').update(body).digest('base64')}:`;
}

function verifyEd25519(publicKey: Buffer, message: string, signatureBase64: string): boolean {
  const key = createPublicKey({ key: Buffer.concat([SPKI_PREFIX, publicKey]), format: 'der', type: 'spki' });
  return verify(null, Buffer.from(message, 'utf-8'), key, Buffer.from(signatureBase64, 'base64'));
}

export interface SignedRequestHeaders {
  'Content-Digest': string;
  'X-Exec-Audience': string;
  'X-Exec-Public-Key': string;
  'Signature-Input': string;
  Signature: string;
}

/** An owner's key, as a tab holds the one of a workspace's record. */
export interface TestSigner {
  readonly privateKey: KeyObject;
  readonly publicKey: Buffer;
  readonly publicKeyLine: string;
  readonly keyId: string;
}

export function makeSigner(): TestSigner {
  const { privateKey, publicKey: publicKeyObject } = generateKeyPairSync('ed25519');
  const publicKey = Buffer.from(publicKeyObject.export({ format: 'der', type: 'spki' }).subarray(SPKI_PREFIX.length));
  return { privateKey, publicKey, publicKeyLine: publicKeyLineOf(publicKey), keyId: keyIdOf(publicKey) };
}

export interface RequestToSign {
  readonly method: string;
  readonly path: string;
  readonly body: Buffer;
  readonly audience: string;
  readonly created: number;
  /** When the request expires, which is 60 seconds after `created` when it is left out. */
  readonly expires?: number;
  readonly nonce?: string;
  /** The algorithm the signature names, which a signer of the profile leaves out. */
  readonly algorithm?: string;
}

/** Sign one request as the profile has it. */
export function signRequest(signer: TestSigner, request: RequestToSign): SignedRequestHeaders {
  const contentDigest = contentDigestOf(request.body);
  const nonce = request.nonce ?? randomBytes(18).toString('base64');
  const expires = request.expires ?? request.created + 60;
  const parameters =
    '("@method" "@path" "content-digest" "x-exec-audience" "x-exec-public-key")' +
    `;created=${String(request.created)};expires=${String(expires)};nonce="${nonce}"` +
    `;tag="imbue-owner-exec";keyid="${signer.keyId}"` +
    (request.algorithm === undefined ? '' : `;alg="${request.algorithm}"`);
  const signatureBase = [
    `"@method": ${request.method}`,
    `"@path": ${request.path}`,
    `"content-digest": ${contentDigest}`,
    `"x-exec-audience": ${request.audience}`,
    `"x-exec-public-key": ${signer.publicKeyLine}`,
    `"@signature-params": ${parameters}`,
  ].join('\n');
  return {
    'Content-Digest': contentDigest,
    'X-Exec-Audience': request.audience,
    'X-Exec-Public-Key': signer.publicKeyLine,
    'Signature-Input': `sig1=${parameters}`,
    Signature: `sig1=:${sign(null, Buffer.from(signatureBase, 'utf-8'), signer.privateKey).toString('base64')}:`,
  };
}

/**
 * Sign one request as of the clock's reading now, with no body when it is
 * given none: what a test that sends a request by hand signs.
 */
export function signRequestNow(
  signer: TestSigner,
  request: Pick<RequestToSign, 'method' | 'path' | 'audience'> & { readonly body?: Buffer }
): SignedRequestHeaders {
  return signRequest(signer, {
    ...request,
    body: request.body ?? Buffer.alloc(0),
    created: Math.floor(Date.now() / 1000),
  });
}

const SSH_FIXTURES_DIRECTORY = join(dirname(fileURLToPath(import.meta.url)), 'fixtures', 'ssh');

/** The text of one of the SSH keys the tests keep as files (`fixtures/ssh`). */
export function readSshFixture(name: string): string {
  return readFileSync(join(SSH_FIXTURES_DIRECTORY, name), 'utf-8');
}

export interface AnswerToVerify {
  readonly status: number;
  readonly body: Buffer;
  /** The answer's headers, by their names in lower case. */
  readonly headers: Readonly<Record<string, string | undefined>>;
}

export interface RequestAnswered {
  readonly method: string;
  readonly path: string;
  /** The request's `Signature` header. */
  readonly signatureHeader: string;
}

/**
 * Why an answer is not one `answerKey` signed for this request, or null for
 * one that is: the rules a web client's tab holds an answer to.
 */
export function describeAnswerFault(
  answer: AnswerToVerify,
  request: RequestAnswered,
  answerKey: Buffer,
  nowSeconds: number
): string | null {
  const signatureInput = answer.headers['signature-input'];
  const signature = /^sig1=:([A-Za-z0-9+/=]+):$/.exec(answer.headers['signature'] ?? '')?.[1];
  const contentDigest = answer.headers['content-digest'];
  if (signatureInput === undefined || signature === undefined || contentDigest === undefined) {
    return 'the answer lacks a header of its signature';
  }
  const created = /;created=([0-9]+);/.exec(signatureInput)?.[1];
  const expectedInput = `sig1=${RESPONSE_COMPONENTS};created=${created ?? ''};tag="imbue-owner-exec-resp";keyid="${keyIdOf(answerKey)}"`;
  if (created === undefined || signatureInput !== expectedInput) {
    return 'the signature input is not the profile’s, or names another key';
  }
  if (Math.abs(nowSeconds - Number(created)) > ANSWER_WINDOW_SECONDS) {
    return 'the answer was not signed lately';
  }
  if (contentDigest !== contentDigestOf(answer.body)) {
    return 'the digest is not the body’s';
  }
  const signatureBase = [
    `"@status": ${String(answer.status)}`,
    `"content-digest": ${contentDigest}`,
    `"@method";req: ${request.method}`,
    `"@path";req: ${request.path}`,
    `"signature";key="sig1";req: ${request.signatureHeader.slice('sig1='.length)}`,
    `"@signature-params": ${expectedInput.slice('sig1='.length)}`,
  ].join('\n');
  return verifyEd25519(answerKey, signatureBase, signature) ? null : 'the signature does not verify';
}

export interface StreamTrailerToVerify {
  readonly created: number;
  readonly keyid: string;
  readonly tag: string;
  readonly signature: string;
}

/** Why a stream's closing line is not `answerKey`'s over these bytes for this request, or null for one that is. */
export function describeStreamTrailerFault(
  streamBytes: Buffer,
  requestSignature: string,
  trailer: StreamTrailerToVerify,
  answerKey: Buffer,
  nowSeconds: number
): string | null {
  if (trailer.tag !== 'imbue-owner-exec-stream' || trailer.keyid !== keyIdOf(answerKey)) {
    return 'the closing line names another tag or another key';
  }
  if (Math.abs(nowSeconds - trailer.created) > ANSWER_WINDOW_SECONDS) {
    return 'the stream was not signed lately';
  }
  const signatureBase = [
    `"stream-digest": ${contentDigestOf(streamBytes)}`,
    `"request-signature": :${requestSignature}:`,
    `"@signature-params": ("stream-digest" "request-signature");created=${String(trailer.created)}` +
      `;keyid="${trailer.keyid}";tag="${trailer.tag}"`,
  ].join('\n');
  return verifyEd25519(answerKey, signatureBase, trailer.signature) ? null : 'the signature does not verify';
}

function createSuite(): CipherSuite {
  return new CipherSuite({ kem: new DhkemX25519HkdfSha256(), kdf: new HkdfSha256(), aead: new Aes256Gcm() });
}

/** The padded form of some bytes, as the contract states it. */
export function padForTest(bytes: Buffer): Buffer {
  let size = PADDING_FIRST_SIZE_BYTES;
  while (size < PADDING_LENGTH_PREFIX_BYTES + bytes.length) {
    size = size < PADDING_STEP_BYTES ? size * 2 : size + PADDING_STEP_BYTES;
  }
  return Buffer.concat([
    Buffer.from([bytes.length >>> 24, (bytes.length >>> 16) & 0xff, (bytes.length >>> 8) & 0xff, bytes.length & 0xff]),
    bytes,
    Buffer.alloc(size - PADDING_LENGTH_PREFIX_BYTES - bytes.length),
  ]);
}

function unpadForTest(padded: Buffer): Buffer {
  return padded.subarray(PADDING_LENGTH_PREFIX_BYTES, PADDING_LENGTH_PREFIX_BYTES + padded.readUInt32BE());
}

export interface SealedRequest {
  readonly envelope: RequestEnvelope;
  /** The padded plaintext that was sealed. */
  readonly paddedRequest: Buffer;
  /** Open the answer to this request, and answer its padded plaintext. Rejects for one sealed for another request. */
  openAnswerPadded(answer: AnswerEnvelope): Buffer;
  openAnswer(answer: AnswerEnvelope): InnerAnswer;
}

export interface SealOptions {
  /** The doorway's public key, in base64, and its id. */
  readonly publicKey: string;
  readonly keyId: string;
  readonly audience: string;
  readonly signerKeyId: string;
  /** What HPKE's sender derives its ephemeral key from, which only the cases fix. */
  readonly ephemeralKeyMaterial?: Buffer;
  /** Bytes to seal in place of the padded form of the inner request. */
  readonly plaintext?: Buffer;
}

/** Seal one inner request to a doorway's key, as a tab does. */
export async function sealRequest(inner: InnerRequest, options: SealOptions): Promise<SealedRequest> {
  const suite = createSuite();
  const info = Buffer.concat([
    Buffer.from(HPKE_REQUEST_INFO_LABEL),
    Buffer.from([0]),
    Buffer.from(options.audience),
    Buffer.from([0]),
    Buffer.from(options.signerKeyId),
  ]);
  const sender = await suite.createSenderContext({
    recipientPublicKey: await suite.kem.deserializePublicKey(Buffer.from(options.publicKey, 'base64')),
    info,
    ekm: options.ephemeralKeyMaterial ?? randomBytes(32),
  });
  const paddedRequest = padForTest(
    Buffer.from(JSON.stringify({ method: inner.method, path: inner.path, body: inner.body }), 'utf-8')
  );
  const enc = Buffer.from(sender.enc);
  const ciphertext = Buffer.from(await sender.seal(options.plaintext ?? paddedRequest));
  const responseSecret = Buffer.from(await sender.export(Buffer.from(HPKE_RESPONSE_EXPORT_LABEL), 32));
  const openAnswerPadded = (answer: AnswerEnvelope): Buffer => {
    const salt = Buffer.concat([enc, Buffer.from(answer.nonce, 'base64')]);
    const key = Buffer.from(hkdfSync('sha256', responseSecret, salt, RESPONSE_KEY_INFO, 32));
    const nonce = Buffer.from(hkdfSync('sha256', responseSecret, salt, RESPONSE_NONCE_INFO, 12));
    const sealed = Buffer.from(answer.ciphertext, 'base64');
    const decipher = createDecipheriv('aes-256-gcm', key, nonce);
    decipher.setAuthTag(sealed.subarray(sealed.length - GCM_TAG_BYTES));
    return Buffer.concat([decipher.update(sealed.subarray(0, sealed.length - GCM_TAG_BYTES)), decipher.final()]);
  };
  return {
    envelope: { key_id: options.keyId, enc: enc.toString('base64'), ciphertext: ciphertext.toString('base64') },
    paddedRequest,
    openAnswerPadded,
    openAnswer: (answer) => JSON.parse(unpadForTest(openAnswerPadded(answer)).toString('utf-8')) as InnerAnswer,
  };
}

/** Where a test reaches a signed listener, and as whom. */
export interface SignedTarget {
  readonly port: number;
  readonly audience: string;
  readonly signer: TestSigner;
  /** The 32 bytes of the key the doorway's answers are held to. */
  readonly answerKey: Buffer;
  /** The clock requests are signed by, in seconds, which is this computer's when it is left out. */
  readonly now?: () => number;
}

export interface SignedExchange {
  readonly answer: HttpAnswer;
  readonly bodyBytes: Buffer;
  /** Why the answer is not one the answer key signed for the request, or null when it is. */
  readonly fault: string | null;
  readonly requestHeaders: SignedRequestHeaders;
}

function nowOf(target: SignedTarget): number {
  return target.now?.() ?? Math.floor(Date.now() / 1000);
}

/** An answer's headers, each as its one value, which is how `describeAnswerFault` reads them. */
export function answerHeadersOf(answer: HttpAnswer): Record<string, string | undefined> {
  const headers: Record<string, string | undefined> = {};
  for (const [name, value] of Object.entries(answer.headers satisfies http.IncomingHttpHeaders)) {
    headers[name] = Array.isArray(value) ? value.join(', ') : value;
  }
  return headers;
}

/** Send one signed request, and say whether its answer is signed for it. */
export async function exchangeSigned(
  target: SignedTarget,
  method: string,
  path: string,
  body: string,
  overrides: { readonly headers?: Readonly<Record<string, string>>; readonly sign?: Partial<RequestToSign> } = {}
): Promise<SignedExchange> {
  const bodyBytes = Buffer.from(body, 'utf-8');
  const requestHeaders = signRequest(target.signer, {
    method,
    path,
    body: bodyBytes,
    audience: target.audience,
    created: nowOf(target),
    ...overrides.sign,
  });
  const sentHeaders = { ...requestHeaders, ...overrides.headers };
  const answer = await requestOverTcp('127.0.0.1', target.port, {
    method,
    path,
    headers: {
      ...sentHeaders,
      ...(method === 'POST' ? { 'Content-Type': ENVELOPE_CONTENT_TYPE } : {}),
    },
    body: method === 'POST' ? body : undefined,
  });
  const answerBytes = Buffer.from(answer.body, 'utf-8');
  return {
    answer,
    bodyBytes: answerBytes,
    fault: describeAnswerFault(
      { status: answer.status, body: answerBytes, headers: answerHeadersOf(answer) },
      { method, path, signatureHeader: sentHeaders.Signature },
      target.answerKey,
      nowOf(target)
    ),
    requestHeaders,
  };
}

/** Read the doorway's encryption key, as a tab does before its first request. */
export async function readSignedKey(target: SignedTarget): Promise<SignedKeyAnswer> {
  const exchange = await exchangeSigned(target, 'GET', SIGNED_KEY_PATH, '');
  if (exchange.answer.status !== 200 || exchange.fault !== null) {
    throw new Error(
      `The key was answered ${String(exchange.answer.status)}: ${exchange.fault ?? exchange.answer.body}`
    );
  }
  return JSON.parse(exchange.answer.body) as SignedKeyAnswer;
}

export interface CarriedOperation {
  /** The status outside the envelope. */
  readonly outerStatus: number;
  readonly contentType: string | undefined;
  /** Why the outer answer is not signed for the request, or null when it is. */
  readonly fault: string | null;
  /** What the envelope held, or null for an outer refusal. */
  readonly inner: InnerAnswer | null;
  /** The outer refusal, or null when the doorway opened the request. */
  readonly refusal: SignedRefusal | null;
  /** The size of the answer's plaintext once padded, or null for an outer refusal. */
  readonly paddedAnswerBytes: number | null;
}

/** Send one operation over the signed path, end to end: read the key, seal, sign, send, verify and open. */
export async function carryOperation(
  target: SignedTarget,
  inner: InnerRequest,
  key?: SignedKeyAnswer
): Promise<CarriedOperation> {
  const keyAnswer = key ?? (await readSignedKey(target));
  const sealed = await sealRequest(inner, {
    publicKey: keyAnswer.public_key,
    keyId: keyAnswer.key_id,
    audience: target.audience,
    signerKeyId: target.signer.keyId,
  });
  const exchange = await exchangeSigned(target, 'POST', SIGNED_ENVELOPE_PATH, JSON.stringify(sealed.envelope));
  const contentType = exchange.answer.headers['content-type'];
  if (exchange.answer.status !== 200) {
    return {
      outerStatus: exchange.answer.status,
      contentType,
      fault: exchange.fault,
      inner: null,
      refusal: JSON.parse(exchange.answer.body) as SignedRefusal,
      paddedAnswerBytes: null,
    };
  }
  const answerEnvelope = JSON.parse(exchange.answer.body) as AnswerEnvelope;
  return {
    outerStatus: 200,
    contentType,
    fault: exchange.fault,
    inner: sealed.openAnswer(answerEnvelope),
    refusal: null,
    paddedAnswerBytes: sealed.openAnswerPadded(answerEnvelope).length,
  };
}
