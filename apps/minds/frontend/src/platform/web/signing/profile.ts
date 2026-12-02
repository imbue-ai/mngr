// The signatures by which a browser proves to a workspace's doorway that a
// request comes from the holder of the workspace's SSH key, and by which the
// doorway proves its answer with the answer key the workspace's record
// names: the strict profile of RFC 9421 and RFC 9530 that the owner-exec
// daemon defined.
//
// The profile is libs/doorway/docs/signature_profile.md, and its cases are
// libs/doorway/tests/vectors/signing/owner_exec_vectors.json, which the
// doorway's verifier is held to as well.

import * as ed from "@noble/ed25519";
import { base64ToBytes, bytesToBase64 } from "../account/secretbox";
import {
  opensshPublicKeyLine,
  parseOpensshEd25519PublicKeyLine,
  sshFingerprint,
} from "../account/sshKey";
import type { Ed25519Keypair } from "../account/sshKey";

export const REQUEST_TAG = "imbue-owner-exec";
export const RESPONSE_TAG = "imbue-owner-exec-resp";
export const STREAM_TAG = "imbue-owner-exec-stream";
export const CREATED_WINDOW_SECONDS = 60;

const REQUEST_COMPONENTS = [
  "@method",
  "@path",
  "content-digest",
  "x-exec-audience",
  "x-exec-public-key",
] as const;

const textEncoder = new TextEncoder();

function sfString(value: string): string {
  return `"${value.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"`;
}

async function sha256(data: Uint8Array): Promise<Uint8Array> {
  return new Uint8Array(
    await crypto.subtle.digest("SHA-256", data as BufferSource),
  );
}

/** The RFC 9530 `Content-Digest` header value of a body. */
export async function contentDigest(body: Uint8Array): Promise<string> {
  return `sha-256=:${bytesToBase64(await sha256(body))}:`;
}

/** What a request's signature is made over, and the `Signature-Input` header
 * that describes it. Exported so the cases can rebuild it from a signed
 * request's headers. */
export function requestSignatureBase(
  method: string,
  path: string,
  digestValue: string,
  audience: string,
  publicKeyLine: string,
  created: number,
  expires: number,
  nonce: string,
  keyId: string,
): { signatureInput: string; base: Uint8Array } {
  const params =
    `(${REQUEST_COMPONENTS.map(sfString).join(" ")})` +
    `;created=${created};expires=${expires};nonce=${sfString(nonce)}` +
    `;tag=${sfString(REQUEST_TAG)};keyid=${sfString(keyId)}`;
  const lines = [
    `"@method": ${method.toUpperCase()}`,
    `"@path": ${path}`,
    `"content-digest": ${digestValue}`,
    `"x-exec-audience": ${audience}`,
    `"x-exec-public-key": ${publicKeyLine.trim()}`,
    `"@signature-params": ${params}`,
  ];
  return {
    signatureInput: `sig1=${params}`,
    base: textEncoder.encode(lines.join("\n")),
  };
}

export interface SignedRequestHeaders {
  "Content-Digest": string;
  "X-Exec-Audience": string;
  "X-Exec-Public-Key": string;
  "Signature-Input": string;
  Signature: string;
}

/** Sign one request. `nowUnix` is the time in seconds, and `nonce` a value
 * never used before. */
export async function signRequest(
  keypair: Ed25519Keypair,
  method: string,
  path: string,
  body: Uint8Array,
  audience: string,
  nowUnix: number,
  nonce: string,
): Promise<{ headers: SignedRequestHeaders; signatureB64: string }> {
  const publicKeyLine = opensshPublicKeyLine(keypair.publicKey, "");
  const keyId = await sshFingerprint(keypair.publicKey);
  const digestValue = await contentDigest(body);
  const { signatureInput, base } = requestSignatureBase(
    method,
    path,
    digestValue,
    audience,
    publicKeyLine,
    nowUnix,
    nowUnix + CREATED_WINDOW_SECONDS,
    nonce,
    keyId,
  );
  const signatureB64 = bytesToBase64(await ed.signAsync(base, keypair.seed));
  return {
    headers: {
      "Content-Digest": digestValue,
      "X-Exec-Audience": audience,
      "X-Exec-Public-Key": publicKeyLine.trim(),
      "Signature-Input": signatureInput,
      Signature: `sig1=:${signatureB64}:`,
    },
    signatureB64,
  };
}

/** A request's `sig1` signature as the `:base64:` text of its `Signature`
 * header, which is what binds an answer to the request. */
export function requestSignatureMember(signatureHeader: string): string {
  const value = signatureHeader.trim();
  if (!value.startsWith("sig1=:") || !value.endsWith(":")) {
    throw new Error("Signature header is not a single sig1 byte-sequence");
  }
  return value.slice("sig1=".length);
}

/** What an answer's signature is made over. Exported for the tests, which
 * sign answers as a machine would. */
export function responseSignatureBase(
  statusCode: number,
  digestValue: string,
  requestMethod: string,
  requestPath: string,
  requestSignatureMemberValue: string,
  created: number,
  keyId: string,
): { signatureInput: string; base: Uint8Array } {
  const params =
    '("@status" "content-digest" "@method";req "@path";req "signature";key="sig1";req)' +
    `;created=${created};tag=${sfString(RESPONSE_TAG)};keyid=${sfString(keyId)}`;
  const lines = [
    `"@status": ${statusCode}`,
    `"content-digest": ${digestValue}`,
    `"@method";req: ${requestMethod.toUpperCase()}`,
    `"@path";req: ${requestPath}`,
    `"signature";key="sig1";req: ${requestSignatureMemberValue}`,
    `"@signature-params": ${params}`,
  ];
  return {
    signatureInput: `sig1=${params}`,
    base: textEncoder.encode(lines.join("\n")),
  };
}

/** What a stream's closing signature is made over. Exported for the tests,
 * which sign streams as a machine would. */
export async function streamTrailerBase(
  streamBytes: Uint8Array,
  requestSignatureB64: string,
  keyId: string,
  created: number,
): Promise<Uint8Array> {
  const lines = [
    `"stream-digest": sha-256=:${bytesToBase64(await sha256(streamBytes))}:`,
    `"request-signature": :${requestSignatureB64}:`,
    '"@signature-params": ("stream-digest" "request-signature")' +
      `;created=${created};keyid=${sfString(keyId)};tag=${sfString(STREAM_TAG)}`,
  ];
  return textEncoder.encode(lines.join("\n"));
}

function parseParam(signatureInput: string, name: string): string | null {
  const match = signatureInput.match(new RegExp(`;${name}=("?)([^;"]*)\\1`));
  return match ? match[2] : null;
}

/** The key a workspace's doorway signs its answers with, as the workspace's
 * record names it: a key the doorway made for itself, on the workspace's
 * machine or on the user's computer. */
export interface PinnedAnswerKey {
  publicKey: Uint8Array;
  keyId: string;
}

export async function pinnedAnswerKeyFromLine(
  line: string,
): Promise<PinnedAnswerKey> {
  const publicKey = parseOpensshEd25519PublicKeyLine(line);
  return { publicKey, keyId: await sshFingerprint(publicKey) };
}

/** Check that an answer was signed by the pinned answer key, for this request
 * and this body. Throws when anything does not hold.
 *
 * The answer's `created` is held to no clock: an answer is bound to its
 * request's signature, whose nonce the signer made, so one that answers a
 * request just signed is new by that binding, whatever the verifier's own
 * clock says. */
export async function verifyResponse(
  statusCode: number,
  responseHeaders: Headers,
  responseBody: Uint8Array,
  request: { method: string; path: string; signatureHeader: string },
  answerKey: PinnedAnswerKey,
): Promise<void> {
  const signatureInput = responseHeaders.get("Signature-Input");
  const signatureHeader = responseHeaders.get("Signature");
  const digestHeader = responseHeaders.get("Content-Digest");
  if (!signatureInput || !signatureHeader || !digestHeader) {
    throw new Error("response is missing signature/digest headers");
  }
  if (!signatureInput.includes(`tag="${RESPONSE_TAG}"`)) {
    throw new Error("response signature tag is wrong");
  }
  if (!signatureInput.includes(`keyid="${answerKey.keyId}"`)) {
    throw new Error("response keyid does not match the pinned answer key");
  }
  const created = Number(parseParam(signatureInput, "created"));
  if (digestHeader.trim() !== (await contentDigest(responseBody))) {
    throw new Error("response Content-Digest does not match the body");
  }
  const { base } = responseSignatureBase(
    statusCode,
    digestHeader,
    request.method,
    request.path,
    requestSignatureMember(request.signatureHeader),
    created,
    answerKey.keyId,
  );
  const signature = base64ToBytes(
    signatureHeader.trim().slice("sig1=:".length, -1),
  );
  if (!(await ed.verifyAsync(signature, base, answerKey.publicKey))) {
    throw new Error("response signature does not verify");
  }
}

/** The last line of a streamed answer: the machine's signature over every
 * line before it. */
export interface StreamTrailer {
  type: "signature";
  created: number;
  keyid: string;
  tag: string;
  signature: string;
}

/** Check that a stream's closing signature was made by the pinned answer key
 * over exactly these bytes, for this request. Throws when anything does not
 * hold. Its `created` is held to no clock, as an answer's is. */
export async function verifyStreamTrailer(
  streamBytes: Uint8Array,
  requestSignatureB64: string,
  trailer: StreamTrailer,
  answerKey: PinnedAnswerKey,
): Promise<void> {
  if (trailer.tag !== STREAM_TAG)
    throw new Error("stream trailer tag is wrong");
  if (trailer.keyid !== answerKey.keyId) {
    throw new Error(
      "stream trailer keyid does not match the pinned answer key",
    );
  }
  const base = await streamTrailerBase(
    streamBytes,
    requestSignatureB64,
    answerKey.keyId,
    trailer.created,
  );
  const signature = base64ToBytes(trailer.signature);
  if (!(await ed.verifyAsync(signature, base, answerKey.publicKey))) {
    throw new Error("stream trailer signature does not verify");
  }
}
