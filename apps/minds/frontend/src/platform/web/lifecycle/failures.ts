// A failure as the lifecycle pages read one. The pages were written against
// the desktop's backend, which words a failure as `{"error": <sentence>}`
// with whatever else the page branches on beside it. The web's lifecycle
// client answers that shape too, whoever refused: the connector, the
// account's records, or the client itself.

import { connectorFailureOf } from "../../connector/failure";
import type { JsonObject, RequestOutcome } from "../../result";
import type { RecordFailure } from "../account/workspaceRecords";

export type FailedResult = { ok: false } & RequestOutcome;

const HTTP_CONFLICT = 409;
const HTTP_BAD_GATEWAY = 502;
const QUOTA_EXCEEDED_CODE = "quota_exceeded";

/** A refusal this client makes itself, before anything was sent. */
export function refused(
  status: number,
  error: string,
  fields: JsonObject = {},
): FailedResult {
  return { ok: false, status, body: { error, ...fields } };
}

/** A failed connector call with its sentence under `error`, and the
 * connector's code and other fields kept beside it. A request nothing
 * answered is handed on as it is. */
export function connectorRefusal(
  failed: RequestOutcome,
  fields: JsonObject = {},
): FailedResult {
  if (failed.status === 0) return { ok: false, ...failed };
  const failure = connectorFailureOf(failed);
  return {
    ok: false,
    status: failed.status,
    answeredBy: failed.answeredBy,
    body: {
      ...failure.fields,
      error: failure.message || `The request failed (HTTP ${failed.status}).`,
      ...(failure.code === null ? {} : { code: failure.code }),
      ...fields,
    },
  };
}

/** A record that could not be read or written, as a failed result. */
export function recordRefusal(failure: RecordFailure): FailedResult {
  return failure.kind === "REQUEST_FAILED"
    ? connectorRefusal(failure.outcome)
    : refused(HTTP_CONFLICT, failure.message, { reason: failure.kind });
}

/** The sentence a failed result carries, or `fallback` when it carries none. */
export function sentenceOf(failed: RequestOutcome, fallback: string): string {
  if (failed.status === 0) return fallback;
  return connectorFailureOf(failed).message || fallback;
}

/** A resize the connector refused, by the reason the settings page words:
 * the account's quota, a machine that is mid-start, or the size itself. */
export function resizeRefusalOf(failed: RequestOutcome): FailedResult {
  if (failed.status === 0) return { ok: false, ...failed };
  const { code, message } = connectorFailureOf(failed);
  if (code === QUOTA_EXCEEDED_CODE)
    return connectorRefusal(
      { ...failed, status: HTTP_CONFLICT },
      {
        error: "Your plan cannot hold this size right now.",
        reason: "PLAN_LIMIT",
        detail: message,
      },
    );
  if (failed.status === HTTP_CONFLICT)
    return connectorRefusal(failed, { reason: "OPERATION_IN_PROGRESS" });
  return connectorRefusal(
    { ...failed, status: HTTP_BAD_GATEWAY },
    {
      error: "This machine couldn't be resized to that size.",
      reason: "SIZE_REFUSED",
      detail: message,
    },
  );
}
