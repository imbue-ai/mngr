// How an owner's operation reaches whatever carries it out. A group of the
// machine client is written once over a sender, so the request a page sends
// is the same whichever of them answers it.

import { requestJson } from "../result";
import type { ClientResult, Fetcher, RequestResult } from "../result";
import { operationPath } from "./operations";
import type { OperationName } from "./operations";
import type { Shape } from "./shapes";

export interface SendOptions {
  /** Whether the request is to outlive the page that sent it. */
  readonly isKeptAlive?: boolean;
}

export interface OperationSender {
  /** A read: the operation's own answer. */
  read(workspaceId: string, operation: OperationName): Promise<RequestResult>;
  /** Everything else: one JSON object as the body. */
  send(
    workspaceId: string,
    operation: OperationName,
    body: unknown,
    options?: SendOptions,
  ): Promise<RequestResult>;
}

/** How a request reaches the owner side of the doorway of one workspace's machine. */
export type MachineDoorwayFetcher = (workspaceId: string) => Fetcher;

export const DOORWAY_OWNER_PREFIX = "/doorway/v1";

export function jsonPost(body: unknown, options: SendOptions = {}): RequestInit {
  return {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    ...(options.isKeptAlive === true ? { keepalive: true } : {}),
  };
}

/** The doorway's own routes, which a machine serves for each operation its
 * status names. */
export function createDoorwaySender(
  doorwayFetcher: MachineDoorwayFetcher,
): OperationSender {
  const pathOf = (operation: OperationName): string =>
    `${DOORWAY_OWNER_PREFIX}/${operationPath(operation)}`;
  return {
    read: (workspaceId, operation) =>
      requestJson(doorwayFetcher(workspaceId), pathOf(operation)),
    send: (workspaceId, operation, body, options) =>
      requestJson(
        doorwayFetcher(workspaceId),
        pathOf(operation),
        jsonPost(body, options),
      ),
  };
}

/** A successful answer read in its shape. One that is not of that shape is a
 * failure: nothing behind the client reads an answer it cannot read. */
export function readAnswer<T>(
  result: RequestResult,
  shape: Shape<T>,
): ClientResult<T> {
  if (!result.ok) return result;
  if (!shape(result.body))
    return {
      ok: false,
      status: 502,
      body: { error: "The machine's answer could not be read." },
      answeredBy: "upstream",
    };
  return { ok: true, status: result.status, body: result.body };
}

/** The `code` a refusal names itself by, or null when it names none. */
export function refusalCodeOf(result: RequestResult): string | null {
  if (result.ok || result.body === null) return null;
  const code = (result.body as { code?: unknown }).code;
  return typeof code === "string" && code !== "" ? code : null;
}
