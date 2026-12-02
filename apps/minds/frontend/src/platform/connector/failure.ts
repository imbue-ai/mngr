// Reading a failed connector call. The connector words a failure as
// `{"detail": ...}`, where the detail is a sentence or an object with a
// `code` and a `message`. On the desktop the request travels through a
// pass-through of the local backend, which may answer a failure of its own in
// the backend's shape, `{"error": ..., "code": ...}`.

import { TextResponseBody } from "../result";
import type { JsonObject, RequestOutcome } from "../result";

export interface ConnectorFailure {
  /** The failure's code, or null when it carried none. */
  code: string | null;
  /** The failure's own sentence, or "" when it carried none. */
  message: string;
  /** The fields beside the code and the message; empty when there are none. */
  fields: JsonObject;
}

const NO_FIELDS: JsonObject = {};

function stringOf(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function isObject(value: unknown): value is JsonObject {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** A failed connector call's code, sentence and other fields, whichever of
 * the shapes above its body took. */
export function connectorFailureOf(outcome: RequestOutcome): ConnectorFailure {
  const body = outcome.body;
  if (body === null) return { code: null, message: "", fields: NO_FIELDS };
  if (body instanceof TextResponseBody)
    return { code: null, message: body.error, fields: NO_FIELDS };
  const detail = body["detail"];
  // The backend's shape is known by its `error` sentence, and may carry a
  // `detail` beside it (what failed, verbatim), which is not the connector's.
  const isBackendShape = typeof body["error"] === "string";
  if (!isBackendShape && isObject(detail)) {
    const { code, message, ...fields } = detail;
    return {
      code: stringOf(code) || null,
      message: stringOf(message),
      fields,
    };
  }
  if (!isBackendShape && typeof detail === "string")
    return { code: null, message: detail, fields: NO_FIELDS };
  return {
    code: stringOf(body["code"]) || null,
    message: stringOf(body["error"]) || stringOf(body["message"]),
    fields: NO_FIELDS,
  };
}

/** Why a read of an account's state on the connector failed, by what the
 * user can do about it. */
export type ConnectorReadFailureKind =
  | "NOT_SIGNED_IN"
  | "NOT_CONFIGURED"
  | "SESSION_REJECTED"
  | "EMAIL_NOT_VERIFIED"
  | "CLIENT_TOO_OLD"
  | "FAILED";

// What the pass-through answers when it could not send the request at all.
const NOT_CONFIGURED_CODE = "NOT_CONFIGURED";
// The connector refused to refresh the account's session.
const SESSION_REJECTED_CODE = "SESSION_REJECTED";
const NO_SESSION_CODES: ReadonlySet<string> = new Set([
  "UNKNOWN_ACCOUNT",
  "SESSION_UNAVAILABLE",
]);

const CLIENT_TOO_OLD_STATUS = 426;
const EMAIL_NOT_VERIFIED_CODE = "email_not_verified";
// Refusals the connector states for a signed-in account: a 403 that carries
// one of these says nothing against the account's session.
const STATED_REFUSAL_CODES: ReadonlySet<string> = new Set([
  "quota_exceeded",
  "cleanup_grant_budget_exhausted",
  "account_suspended",
  "account_deleted",
]);

/** The kind of a failed read. Any 401 or 403 the connector did not give a
 * stated reason for means it no longer accepts the account's session. */
export function connectorReadFailureKindOf(
  outcome: RequestOutcome,
): ConnectorReadFailureKind {
  const { code } = connectorFailureOf(outcome);
  if (outcome.answeredBy !== "upstream") {
    if (code === NOT_CONFIGURED_CODE) return "NOT_CONFIGURED";
    if (code === SESSION_REJECTED_CODE) return "SESSION_REJECTED";
    if (code !== null && NO_SESSION_CODES.has(code)) return "NOT_SIGNED_IN";
    return "FAILED";
  }
  if (outcome.status === CLIENT_TOO_OLD_STATUS) return "CLIENT_TOO_OLD";
  if (code === EMAIL_NOT_VERIFIED_CODE) return "EMAIL_NOT_VERIFIED";
  if (code !== null && STATED_REFUSAL_CODES.has(code)) return "FAILED";
  if (outcome.status === 401 || outcome.status === 403)
    return "SESSION_REJECTED";
  return "FAILED";
}
