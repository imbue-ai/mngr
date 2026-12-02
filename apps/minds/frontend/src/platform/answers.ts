// Readers of a result, for the call sites that tell the user what a
// response, or the lack of one, said.

import { TextResponseBody } from "./result";
import type { RequestResult } from "./result";

/** A successful answer's JSON, as reading it from the response gives it:
 * throws the parser's own error for an answer that is empty or not JSON. */
export function jsonOf(body: unknown): unknown {
  if (body instanceof TextResponseBody) return JSON.parse(body.error);
  if (body === null) return JSON.parse("");
  return body;
}

/** The result of a request that got no response, keeping what the failed
 * fetch said as its body's text. */
export function unansweredResult(thrown: unknown): RequestResult {
  return {
    ok: false,
    status: 0,
    body: new TextResponseBody(
      thrown instanceof Error ? thrown.message : String(thrown),
    ),
    answeredBy: "nobody",
  };
}

/** What the failed fetch said, for a request that got no response; "" when
 * the result does not carry it. */
export function noAnswerReasonOf(result: RequestResult): string {
  return !result.ok &&
    result.status === 0 &&
    result.body instanceof TextResponseBody
    ? result.body.error
    : "";
}
