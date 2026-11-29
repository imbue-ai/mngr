// Requests several desktop methods send the same way.

import { unansweredResult } from "../answers";
import { requestJson } from "../result";
import type { RequestResult } from "../result";
import type { DesktopTransport } from "./transport";

/** `transport.request`, for a call site whose See details quotes why no
 * response arrived: the result of a request that got none keeps what the
 * failed fetch said (`noAnswerReasonOf`). */
export async function requestKeepingNoAnswerReason(
  transport: DesktopTransport,
  path: string,
  init: RequestInit,
): Promise<RequestResult> {
  let response: Response;
  try {
    response = await transport.raw(path, init);
  } catch (thrown) {
    return unansweredResult(thrown);
  }
  return requestJson(() => Promise.resolve(response), path, init);
}

/** The init of a post of form fields, as the pages that predate the JSON
 * routes send one. */
export function formPostInit(fields: Record<string, string>): RequestInit {
  return {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams(fields).toString(),
  };
}
