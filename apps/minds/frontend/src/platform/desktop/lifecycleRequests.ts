// The requests the lifecycle models send, and the init of each.

import { TextResponseBody } from "../result";
import type { RequestResult } from "../result";
import { JSON_HEADERS } from "./paths";
import type { DesktopTransport } from "./transport";

export function lifecycleGet(
  transport: DesktopTransport,
  path: string,
): Promise<RequestResult> {
  return transport.request(path, { credentials: "same-origin" });
}

export function lifecyclePost(
  transport: DesktopTransport,
  path: string,
  body: unknown,
): Promise<RequestResult> {
  return transport.request(path, {
    method: "POST",
    credentials: "same-origin",
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
  });
}

export function lifecycleDelete(
  transport: DesktopTransport,
  path: string,
): Promise<RequestResult> {
  return transport.request(path, {
    method: "DELETE",
    credentials: "same-origin",
  });
}

/** A read's answer as the lifecycle polls take it: the JSON of a success, and
 * null for a failure of any kind, a success whose body was not JSON included. */
export function answerOrNull(result: RequestResult): unknown | null {
  return result.ok && !(result.body instanceof TextResponseBody)
    ? result.body
    : null;
}

/** One frame of an operation's log stream; null for a frame that is not JSON
 * (a keepalive). */
export function logFrameOf<Frame>(data: string): Frame | null {
  try {
    return JSON.parse(data) as Frame;
  } catch {
    return null;
  }
}
