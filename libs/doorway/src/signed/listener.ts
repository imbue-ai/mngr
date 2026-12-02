import type * as http from 'node:http';

import { describeError } from '../errors.js';
import { BodyTooLargeError, readBody } from '../http.js';
import type { Logger } from '../logging.js';
import { notFound, type OwnerAnswer, type OwnerCall } from '../owner.js';
import { SerialQueue } from '../serialQueue.js';
import { parseRequestEnvelope, type EnvelopeKey } from './envelope.js';
import {
  AUDIENCE_HEADER,
  CONTENT_DIGEST_HEADER,
  PUBLIC_KEY_HEADER,
  requestSignatureOf,
  SIGNATURE_HEADER,
  SIGNATURE_INPUT_HEADER,
  signAnswer,
  verifyContentDigest,
  verifyRequest,
  verifyRequestHead,
  type AnsweredRequest,
  type AudienceResolution,
  type NonceCache,
  type RequestRefusal,
  type RequestVerdict,
  type SignedRequestHead,
} from './profile.js';
import type { AnswerKey } from './sshKeys.js';
import {
  ENVELOPE_CONTENT_TYPE,
  KEY_CONTENT_TYPE,
  REFUSAL_CONTENT_TYPE,
  SIGNED_BODY_LIMIT_BYTES,
  SIGNED_ENVELOPE_PATH,
  SIGNED_KEY_PATH,
  SIGNED_LARGE_BODY_LIMIT_BYTES,
  SIGNED_OPERATION_PATHS,
  SIGNED_REFUSAL_STATUS,
  type InnerRequest,
  type SignedRefusal,
  type SignedRefusalCode,
} from './types.js';

/**
 * The signed listener: the one way a request from a web client's tab reaches
 * a doorway. The request crosses the workspace's container, which an agent
 * controls, so nothing of a request is acted on before the profile's
 * verifier has accepted it, and every answer a client acts on is signed.
 *
 * Anyone who reaches the listener can have it read a body of up to
 * `SIGNED_BODY_LIMIT_BYTES`, which is read before anything is checked. A
 * larger body is read only for a request that states its length and whose
 * headers its owner signed, and only one such request is handled at a time
 * (section 4.8 of specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md).
 */

const MILLISECONDS_PER_SECOND = 1000;
const CONTENT_LENGTH_HEADER = 'Content-Length';
const CONTENT_LENGTH_PATTERN = /^[0-9]{1,15}$/;

const REFUSAL_SENTENCE: Readonly<Record<SignedRefusalCode, string>> = {
  SIGNATURE_REFUSED: 'The request is not one its owner signed for this doorway.',
  CLOCK_REFUSED: 'The request was signed too long before or after the time on this doorway’s clock.',
  WEB_ACCESS_CLOSED: 'The workspace the request is for has no web access.',
  KEY_UNKNOWN: 'The request is encrypted to a key this doorway does not hold.',
  BAD_ENVELOPE: 'The request’s body is not an envelope this doorway can open.',
  BODY_TOO_LARGE: 'The request’s body is larger than this listener reads.',
  NOT_FOUND: 'The signed listener serves nothing there.',
};

export interface SignedListenerOptions {
  readonly logger: Logger;
  /** The key requests are encrypted to. */
  readonly envelopeKey: EnvelopeKey;
  readonly nonces: NonceCache;
  /** What this doorway makes of the audience a request names. */
  resolveAudience(audience: string): AudienceResolution;
  /** The key answers are signed with, as its file holds it now, or null when it cannot be read. */
  readAnswerKey(): AnswerKey | null;
  /** Tell the doorway that an answer could not be signed, for want of a key. */
  reportAnswerKeyUnreadable(): void;
  /** Carry out an inner request as the owner socket would have, and answer what it would have answered. */
  carryOut(call: OwnerCall): Promise<OwnerAnswer>;
}

/** The one value of a header, or undefined for a request that carries none or several. */
function headerOf(request: http.IncomingMessage, name: string): string | undefined {
  const values = request.headersDistinct[name.toLowerCase()];
  return values?.length === 1 ? values[0] : undefined;
}

function refusalOf(refused: RequestRefusal, nowSeconds: number): SignedRefusal {
  if (refused.code === 'SIGNATURE_REFUSED') {
    return { code: refused.code, error: REFUSAL_SENTENCE[refused.code], detail: refused.detail };
  }
  if (refused.code === 'CLOCK_REFUSED') {
    return { code: refused.code, error: REFUSAL_SENTENCE[refused.code], detail: null, now: nowSeconds };
  }
  return { code: refused.code, error: REFUSAL_SENTENCE[refused.code], detail: null };
}

/** The length a request states for its body, or undefined for a request that states none. */
function statedBodyLengthOf(request: http.IncomingMessage): number | undefined {
  const stated = headerOf(request, CONTENT_LENGTH_HEADER);
  return stated !== undefined && CONTENT_LENGTH_PATTERN.test(stated) ? Number(stated) : undefined;
}

/** The doorway's clock, in seconds since the epoch. */
function readClock(): number {
  return Math.floor(Date.now() / MILLISECONDS_PER_SECOND);
}

function ownerCallOf(inner: InnerRequest, hostId: string | undefined): OwnerCall {
  return {
    method: inner.method,
    pathname: inner.path,
    hostId,
    readBodyText: async (limitBytes) => {
      const text = JSON.stringify(inner.body);
      if (Buffer.byteLength(text, 'utf-8') > limitBytes) {
        throw new BodyTooLargeError(limitBytes);
      }
      return text;
    },
  };
}

/** The request listener of a signed listener's server. */
export function createSignedRequestListener(
  options: SignedListenerOptions
): (request: http.IncomingMessage, response: http.ServerResponse) => void {
  const { logger, envelopeKey } = options;
  const carriedPaths: ReadonlySet<string> = new Set(SIGNED_OPERATION_PATHS);
  // The requests whose bodies are above what is read unchecked take turns, so that the doorway holds one such body.
  const largeRequests = new SerialQueue();

  /** Answer a request whose answer cannot be signed, for want of a key: with nothing a client acts on. */
  const sendUnsignable = (response: http.ServerResponse): void => {
    options.reportAnswerKeyUnreadable();
    response.writeHead(503, { 'Content-Length': 0 }).end();
  };

  /**
   * Send an answer, signed for the request it answers. A request that
   * carried no signature to bind an answer to is answered unsigned, which no
   * client acts on.
   */
  const send = (
    response: http.ServerResponse,
    status: number,
    contentType: string,
    body: unknown,
    answered: AnsweredRequest | null,
    // The key to sign with, where it was read before the answer was made; the key as its file holds it now otherwise.
    heldAnswerKey: AnswerKey | null = null
  ): void => {
    const bytes = Buffer.from(JSON.stringify(body), 'utf-8');
    const headers: http.OutgoingHttpHeaders = {
      'Content-Type': contentType,
      'Content-Length': bytes.length,
      'Cache-Control': 'no-store',
    };
    if (answered !== null) {
      const answerKey = heldAnswerKey ?? options.readAnswerKey();
      if (answerKey === null) {
        sendUnsignable(response);
        return;
      }
      Object.assign(headers, signAnswer(answerKey, status, bytes, answered, readClock()));
    }
    response.writeHead(status, headers).end(bytes);
  };

  const handle = async (request: http.IncomingMessage, response: http.ServerResponse): Promise<void> => {
    const target = request.url ?? '';
    const queryIndex = target.indexOf('?');
    const path = queryIndex === -1 ? target : target.slice(0, queryIndex);
    const method = request.method ?? '';
    const signatureHeader = headerOf(request, SIGNATURE_HEADER);
    const requestSignature = requestSignatureOf(signatureHeader);
    const answered = requestSignature === null ? null : { method, path, signature: requestSignature };
    const refuse = (refusal: SignedRefusal): void => {
      send(response, SIGNED_REFUSAL_STATUS[refusal.code], REFUSAL_CONTENT_TYPE, refusal, answered);
    };
    const refuseAs = (code: 'NOT_FOUND' | 'BODY_TOO_LARGE' | 'BAD_ENVELOPE'): void => {
      refuse({ code, error: REFUSAL_SENTENCE[code], detail: null });
    };

    const isKeyRequest = method === 'GET' && target === SIGNED_KEY_PATH;
    if (!isKeyRequest && !(method === 'POST' && target === SIGNED_ENVELOPE_PATH)) {
      refuseAs('NOT_FOUND');
      return;
    }
    const audience = headerOf(request, AUDIENCE_HEADER);
    const head: SignedRequestHead = {
      method,
      path,
      contentDigest: headerOf(request, CONTENT_DIGEST_HEADER),
      audience,
      publicKeyLine: headerOf(request, PUBLIC_KEY_HEADER),
      signatureInput: headerOf(request, SIGNATURE_INPUT_HEADER),
      signature: signatureHeader,
    };

    /**
     * Read the request's body, to at most `limitBytes`. Resolves to null
     * for a body that could not be read, which is answered here.
     */
    const readRequestBody = async (limitBytes: number): Promise<Buffer | null> => {
      try {
        return await readBody(request, limitBytes);
      } catch (error) {
        if (error instanceof BodyTooLargeError) {
          // The rest of the body is never read, so the connection is of no further use.
          response.setHeader('Connection', 'close');
          refuseAs('BODY_TOO_LARGE');
          return null;
        }
        if (!request.complete) {
          // The sender hung up before its body had arrived: nobody is left to answer, and it is no fault of the
          // doorway's to log as one.
          response.destroy();
          return null;
        }
        throw error;
      }
    };

    /** Answer a request the verifier accepted whole: its body is the one its owner signed for. */
    const answerAccepted = async (
      body: Buffer,
      accepted: Extract<RequestVerdict, { isAccepted: true }>,
      nowSeconds: number
    ): Promise<void> => {
      if (isKeyRequest) {
        send(response, 200, KEY_CONTENT_TYPE, envelopeKey.keyAnswer(nowSeconds), answered);
        return;
      }
      const envelope = parseRequestEnvelope(body.toString('utf-8'));
      if (envelope === null) {
        refuseAs('BAD_ENVELOPE');
        return;
      }
      if (envelope.key_id !== envelopeKey.keyId) {
        refuse({
          code: 'KEY_UNKNOWN',
          error: REFUSAL_SENTENCE.KEY_UNKNOWN,
          detail: null,
          key: envelopeKey.keyAnswer(nowSeconds),
        });
        return;
      }
      const opened = await envelopeKey.open(envelope, audience ?? '', accepted.keyId);
      if (opened === null) {
        refuseAs('BAD_ENVELOPE');
        return;
      }
      const { inner } = opened;
      // An operation is carried out only while its answer can be signed: its sender acts on a signed answer
      // alone, and would otherwise take a change the doorway made for one it did not make. The key read here
      // signs the answer, so one that cannot be read once the operation is over still answers what was done.
      const answerKey = options.readAnswerKey();
      if (answerKey === null) {
        sendUnsignable(response);
        return;
      }
      const answer = carriedPaths.has(inner.path)
        ? await options.carryOut(ownerCallOf(inner, accepted.hostId))
        : notFound(inner.path);
      // The operation's own status travels inside, so that whoever carries the answer cannot tell a refusal from it.
      send(response, 200, ENVELOPE_CONTENT_TYPE, opened.seal(answer), answered, answerKey);
    };

    const statedBodyLength = statedBodyLengthOf(request);
    if (statedBodyLength !== undefined && statedBodyLength > SIGNED_BODY_LIMIT_BYTES) {
      // Every refusal below is given with the body unread, so the connection is of no further use.
      if (statedBodyLength > SIGNED_LARGE_BODY_LIMIT_BYTES) {
        response.setHeader('Connection', 'close');
        refuseAs('BODY_TOO_LARGE');
        return;
      }
      // The request is held to the moment it arrived: its body may take long, and waits its turn before that.
      const arrivedSeconds = readClock();
      const verdict = verifyRequestHead(head, (named) => options.resolveAudience(named), arrivedSeconds, options.nonces);
      if (!verdict.isAccepted) {
        response.setHeader('Connection', 'close');
        refuse(refusalOf(verdict.refusal, arrivedSeconds));
        return;
      }
      await largeRequests.run(async () => {
        const largeBody = await readRequestBody(statedBodyLength);
        if (largeBody === null) {
          return;
        }
        const nowSeconds = readClock();
        const digestRefusal = verifyContentDigest(head.contentDigest, largeBody);
        if (digestRefusal !== null) {
          refuse(refusalOf(digestRefusal, nowSeconds));
          return;
        }
        await answerAccepted(largeBody, verdict, nowSeconds);
      });
      return;
    }

    const body = await readRequestBody(SIGNED_BODY_LIMIT_BYTES);
    if (body === null) {
      return;
    }
    // Read once the body has arrived, however long that took: this is the moment the request is held to.
    const nowSeconds = readClock();
    const verdict = verifyRequest(
      { ...head, body },
      (named) => options.resolveAudience(named),
      nowSeconds,
      options.nonces
    );
    if (!verdict.isAccepted) {
      refuse(refusalOf(verdict.refusal, nowSeconds));
      return;
    }
    await answerAccepted(body, verdict, nowSeconds);
  };

  return (request, response) => {
    handle(request, response).catch((error: unknown) => {
      logger.error(`A signed request failed: ${describeError(error)}`);
      if (response.headersSent) {
        response.destroy();
      } else {
        response.writeHead(500, { 'Content-Length': 0 }).end();
      }
    });
  };
}
