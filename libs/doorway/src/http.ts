import { chmodSync, rmSync } from 'node:fs';
import type * as http from 'node:http';

import { DoorwayError } from './errors.js';

const OWNER_ONLY_SOCKET_UMASK = 0o177;
const OWNER_ONLY_SOCKET_MODE = 0o600;
// How often a server that is closing drops the connections that fell idle.
const IDLE_CONNECTION_SWEEP_MILLISECONDS = 100;

/**
 * How long before an agent listener that could not be bound is tried again:
 * its address may not be on the machine yet, as at a boot where docker has
 * not brought its bridge up, or its port may still be held by what ran before.
 */
export const LISTEN_RETRY_INTERVAL_MILLISECONDS = 5_000;

/** A request's body is larger than its route reads. */
export class BodyTooLargeError extends DoorwayError {
  constructor(limitBytes: number) {
    super(`The request's body is larger than the ${String(limitBytes)} bytes this route reads.`);
  }
}

export type ListenTarget =
  | { readonly kind: 'address'; readonly host: string; readonly port: number }
  | { readonly kind: 'socket'; readonly path: string };

export function sendJson(response: http.ServerResponse, status: number, body: unknown): void {
  const text = JSON.stringify(body);
  response.writeHead(status, {
    'Content-Type': 'application/json',
    'Content-Length': Buffer.byteLength(text),
  });
  response.end(text);
}

export function sendText(response: http.ServerResponse, status: number, text: string): void {
  response.writeHead(status, {
    'Content-Type': 'text/plain; charset=utf-8',
    'Content-Length': Buffer.byteLength(text),
  });
  response.end(text);
}

/** The whole body of a request, refused past `limitBytes`. */
export async function readBody(request: http.IncomingMessage, limitBytes: number): Promise<Buffer> {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of request) {
    const buffer = chunk as Buffer;
    size += buffer.length;
    if (size > limitBytes) {
      throw new BodyTooLargeError(limitBytes);
    }
    chunks.push(buffer);
  }
  return Buffer.concat(chunks);
}

/** Resolves once the server accepts connections, and rejects with the error that kept it from listening. */
export function listen(server: http.Server, target: ListenTarget): Promise<void> {
  return new Promise((resolve, reject) => {
    const onError = (error: Error): void => {
      server.off('listening', onListening);
      reject(error);
    };
    const onListening = (): void => {
      server.off('error', onError);
      resolve();
    };
    server.once('error', onError);
    server.once('listening', onListening);
    if (target.kind === 'address') {
      server.listen(target.port, target.host);
    } else {
      server.listen(target.path);
    }
  });
}

/**
 * Listen on a socket file only its owner can open, which is what makes a
 * request on it the owner's: nothing else is asked of the caller. A socket a
 * previous run left behind is removed first, or it would keep this one from
 * binding.
 */
export async function listenOnOwnerOnlySocket(server: http.Server, socketPath: string): Promise<void> {
  rmSync(socketPath, { force: true });
  const previousUmask = process.umask(OWNER_ONLY_SOCKET_UMASK);
  try {
    await listen(server, { kind: 'socket', path: socketPath });
  } finally {
    process.umask(previousUmask);
  }
  chmodSync(socketPath, OWNER_ONLY_SOCKET_MODE);
}

/**
 * Stop accepting connections, run `beforeWaiting`, give the requests that
 * are being served until the deadline, and then end the connections that are
 * still open. Resolves when the server has closed.
 */
export async function closeServer(
  server: http.Server,
  beforeWaiting: () => Promise<void>,
  deadlineMilliseconds: number
): Promise<void> {
  if (!server.listening) {
    await beforeWaiting();
    return;
  }
  let isClosed = false;
  const closed = new Promise<void>((resolve) => {
    server.close(() => {
      isClosed = true;
      resolve();
    });
  });
  await beforeWaiting();
  if (!isClosed && deadlineMilliseconds > 0) {
    // A connection kept alive for a request that has since been answered
    // would hold the server open until the deadline.
    const idleSweep = setInterval(() => {
      server.closeIdleConnections();
    }, IDLE_CONNECTION_SWEEP_MILLISECONDS);
    let deadlineTimer: NodeJS.Timeout | undefined;
    const deadline = new Promise<void>((resolve) => {
      deadlineTimer = setTimeout(resolve, deadlineMilliseconds);
    });
    try {
      await Promise.race([closed, deadline]);
    } finally {
      clearInterval(idleSweep);
      clearTimeout(deadlineTimer);
    }
  }
  server.closeAllConnections();
  await closed;
}

/** The port a server listening on an address was given, which differs from the one asked for when that was 0. */
export function boundPortOf(server: http.Server): number {
  const address = server.address();
  if (address === null || typeof address === 'string') {
    throw new DoorwayError('The server is not listening on an address.');
  }
  return address.port;
}
