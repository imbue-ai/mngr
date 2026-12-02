import type * as http from 'node:http';

import { describeError } from './errors.js';
import { readBody, sendJson } from './http.js';
import type { Logger } from './logging.js';
import { DOORWAY_HOST_HEADER } from './operations/types.js';

/**
 * The owner side: what a client of the machine's owner is served, apart from
 * the routes agents use. It holds the status operation, the owner's
 * operations, and on a machine the five documents.
 */
export const OWNER_PATH_PREFIX = '/doorway/v1/';
// A request names a path alone, which is read against this.
const OWNER_URL_BASE = 'http://doorway';
export const STATUS_PATH = `${OWNER_PATH_PREFIX}status`;
// CLEANUP: goes with the five documents (see documents/document.ts).
export const LEGACY_DOCUMENT_PATH_PREFIX = `${OWNER_PATH_PREFIX}legacy/`;

/** One route of the owner side. Resolves to whether it answered the request. */
export type OwnerRoute = (
  request: http.IncomingMessage,
  response: http.ServerResponse,
  pathname: string
) => Promise<boolean>;

/**
 * A request to the owner side, apart from how it arrived: on the owner
 * socket, or inside an envelope of the signed listener.
 */
export interface OwnerCall {
  readonly method: string;
  readonly pathname: string;
  /**
   * The host the call names, where a doorway serves several: the header's
   * value on the socket, and the host of the audience on the signed listener.
   */
  readonly hostId: string | undefined;
  /** The text of the call's body. Rejects with `BodyTooLargeError` for one above `limitBytes`. */
  readBodyText(limitBytes: number): Promise<string>;
}

/** What the owner side answers a call: a status and one JSON value. */
export interface OwnerAnswer {
  readonly status: number;
  readonly body: unknown;
}

/**
 * One part of the owner side that answers a call whole, however the call
 * arrived. Resolves to null for a call that is not its own.
 */
export type OwnerAnswerer = (call: OwnerCall) => Promise<OwnerAnswer | null>;

/**
 * A refusal in the form every refusal of the owner side has: a word to act
 * on, a sentence, and what latchkey itself said, when it said anything.
 */
export function ownerError(status: number, code: string, message: string, detail: string | null = null): OwnerAnswer {
  return { status, body: { code, error: message, detail } };
}

export function sendOwnerError(
  response: http.ServerResponse,
  status: number,
  code: string,
  message: string,
  detail: string | null = null
): void {
  const answer = ownerError(status, code, message, detail);
  sendJson(response, answer.status, answer.body);
}

/** What the owner side answers a call for a path it serves nothing at. */
export function notFound(pathname: string): OwnerAnswer {
  return ownerError(404, 'NOT_FOUND', `The doorway serves nothing at ${pathname}.`);
}

function internalError(): OwnerAnswer {
  return ownerError(500, 'INTERNAL_ERROR', 'The doorway failed to answer the request.');
}

function ownerCallOf(request: http.IncomingMessage, pathname: string): OwnerCall {
  const hostId = request.headers[DOORWAY_HOST_HEADER.toLowerCase()];
  return {
    method: request.method ?? '',
    pathname,
    hostId: typeof hostId === 'string' ? hostId : undefined,
    readBodyText: async (limitBytes) => (await readBody(request, limitBytes)).toString('utf-8'),
  };
}

/** The route of the owner socket that an answerer's answers are sent on. */
export function ownerRouteOf(answerer: OwnerAnswerer): OwnerRoute {
  return async (request, response, pathname) => {
    const answer = await answerer(ownerCallOf(request, pathname));
    if (answer === null) {
      return false;
    }
    sendJson(response, answer.status, answer.body);
    return true;
  };
}

/**
 * Answers a call that did not arrive on the owner socket as the socket would
 * have: each answerer is offered the call in order, a call none answers is a
 * 404, and one that throws is a 500.
 */
export function createOwnerCarrier(
  answerers: readonly OwnerAnswerer[],
  logger: Logger
): (call: OwnerCall) => Promise<OwnerAnswer> {
  return async (call) => {
    try {
      for (const answerer of answerers) {
        const answer = await answerer(call);
        if (answer !== null) {
          return answer;
        }
      }
    } catch (error) {
      logger.error(`An owner request failed: ${describeError(error)}`);
      return internalError();
    }
    return notFound(call.pathname);
  };
}

/**
 * The request listener of an owner side: each route is offered the
 * request in order, and a request no route answers is a 404. A route that
 * throws answers 500 when nothing was sent yet.
 */
export function createOwnerRequestListener(
  routes: readonly OwnerRoute[],
  logger: Logger
): (request: http.IncomingMessage, response: http.ServerResponse) => void {
  const handle = async (request: http.IncomingMessage, response: http.ServerResponse): Promise<void> => {
    const target = request.url ?? '/';
    if (!URL.canParse(target, OWNER_URL_BASE)) {
      sendOwnerError(response, 400, 'BAD_REQUEST', 'The request names no path the doorway can read.');
      return;
    }
    const pathname = new URL(target, OWNER_URL_BASE).pathname;
    for (const route of routes) {
      if (await route(request, response, pathname)) {
        return;
      }
    }
    const answer = notFound(pathname);
    sendJson(response, answer.status, answer.body);
  };
  return (request, response) => {
    handle(request, response).catch((error: unknown) => {
      logger.error(`An owner request failed: ${describeError(error)}`);
      if (response.headersSent) {
        response.destroy();
      } else {
        const answer = internalError();
        sendJson(response, answer.status, answer.body);
      }
    });
  };
}

/** What answers the status operation, over whatever reads the status now. */
export function createStatusAnswerer(readStatus: () => Promise<unknown>): OwnerAnswerer {
  return async (call) => {
    if (call.pathname !== STATUS_PATH) {
      return null;
    }
    return call.method === 'GET'
      ? { status: 200, body: await readStatus() }
      : ownerError(405, 'METHOD_NOT_ALLOWED', 'The status is read with GET.');
  };
}
