// An account's master password on the desktop: the local backend holds each
// account's keys, so every operation is one of its routes under
// `/ui/api/accounts/<user_id>/master-password`. A write that completes
// answers the account's status after it, which is not read here: a page reads
// the status again.

import type { MasterPasswordRefusal as BackendRefusal } from "../../../generated/ui";
import type {
  AccountMasterPassword,
  MasterPasswordRefusal,
  MasterPasswordRefusalKind,
  MasterPasswordRemovalBlocker,
  MasterPasswordRemovalBlockerKind,
  MasterPasswordResult,
  MasterPasswordStatus,
} from "../../account/masterPassword";
import { TextResponseBody } from "../../result";
import type { JsonObject, RequestOutcome, RequestResult } from "../../result";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";

/** The kind a page reads for each refusal the backend answers. A refusal
 * the backend gains is one this map lacks, which fails the build. */
const KIND_BY_BACKEND_REFUSAL: {
  readonly [Refusal in BackendRefusal]: MasterPasswordRefusalKind;
} = {
  PASSWORD_TOO_SHORT: "PASSWORD_TOO_SHORT",
  WRONG_PASSWORD: "WRONG_PASSWORD",
  LOCKED: "LOCKED",
  KEY_NOT_CURRENT: "KEY_NOT_CURRENT",
  ALREADY_SET: "ALREADY_SET",
  NOT_SET: "NOT_SET",
  REMOVAL_BLOCKED: "REMOVAL_BLOCKED",
  BLOBS_KEPT_CHANGING: "BLOBS_KEPT_CHANGING",
  DEFAULT_KEY_UNAVAILABLE: "DEFAULT_KEY_UNAVAILABLE",
  DAMAGED_KEY_BUNDLE: "DAMAGED_KEY_BUNDLE",
  REQUEST_FAILED: "REQUEST_FAILED",
};

const BLOCKER_KINDS: ReadonlySet<string> = new Set<string>([
  "CONNECTION",
  "WORKSPACE",
  "DOCUMENT",
] satisfies MasterPasswordRemovalBlockerKind[]);

const UNREADABLE_ANSWER_SENTENCE =
  "The app answered with something this page cannot read.";

function isJsonObject(value: unknown): value is JsonObject {
  return (
    value !== null &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    !(value instanceof TextResponseBody)
  );
}

/** What stands in the way of a removal, out of the backend's answer. An
 * entry that is no blocker is left out. */
function removalBlockersOf(value: unknown): MasterPasswordRemovalBlocker[] {
  if (!Array.isArray(value)) return [];
  return value.filter(isJsonObject).flatMap((entry) => {
    const { kind, id, name, is_destroyed: isDestroyed } = entry;
    if (
      typeof kind !== "string" ||
      !BLOCKER_KINDS.has(kind) ||
      typeof id !== "string" ||
      typeof name !== "string"
    )
      return [];
    return [
      {
        kind: kind as MasterPasswordRemovalBlockerKind,
        id,
        name,
        isDestroyed: isDestroyed === true,
      },
    ];
  });
}

/** The status out of the backend's answer, or null for anything that is not
 * one. */
function statusOf(body: unknown): MasterPasswordStatus | null {
  if (!isJsonObject(body)) return null;
  switch (body["state"]) {
    case "NOT_SET":
      return { state: "NOT_SET" };
    case "LOCKED":
      return { state: "LOCKED" };
    case "REMOVED_ELSEWHERE":
      return { state: "REMOVED_ELSEWHERE" };
    case "SET":
      return {
        state: "SET",
        removalBlockers: removalBlockersOf(body["removal_blockers"]),
      };
    default:
      return null;
  }
}

/** A failed request as a refusal: the one the backend named, or a request
 * that failed for any answer that names none (no session, no such account,
 * a body the route does not take, or no answer at all). */
function refusalOf(failed: RequestOutcome): MasterPasswordRefusal {
  const body = isJsonObject(failed.body) ? failed.body : null;
  const sentence = body?.["error"];
  const message =
    typeof sentence === "string" && sentence !== ""
      ? sentence
      : `The request failed (HTTP ${failed.status}).`;
  const named = body?.["refusal"];
  const kind =
    typeof named === "string" && Object.hasOwn(KIND_BY_BACKEND_REFUSAL, named)
      ? KIND_BY_BACKEND_REFUSAL[named as BackendRefusal]
      : "REQUEST_FAILED";
  if (kind === "REQUEST_FAILED") return { kind, message, outcome: failed };
  if (kind === "REMOVAL_BLOCKED")
    return {
      kind,
      message,
      removalBlockers: removalBlockersOf(body?.["removal_blockers"]),
    };
  return { kind, message };
}

function doneOrRefused(result: RequestResult): MasterPasswordResult<null> {
  return result.ok
    ? { ok: true, value: null }
    : { ok: false, refusal: refusalOf(result) };
}

export function createDesktopMasterPassword(
  transport: DesktopTransport,
): AccountMasterPassword {
  const pathOf = (accountId: string, operation = ""): string =>
    `/ui/api/accounts/${segment(accountId)}/master-password${operation}`;

  const post = (path: string, password?: string): Promise<RequestResult> =>
    transport.json(
      path,
      password === undefined
        ? { method: "POST" }
        : {
            method: "POST",
            headers: JSON_HEADERS,
            body: JSON.stringify({ password }),
          },
    );

  return {
    async read(accountId) {
      const result = await transport.json(pathOf(accountId));
      if (!result.ok) return { ok: false, refusal: refusalOf(result) };
      const status = statusOf(result.body);
      if (status !== null) return { ok: true, value: status };
      return {
        ok: false,
        refusal: {
          kind: "REQUEST_FAILED",
          message: UNREADABLE_ANSWER_SENTENCE,
          outcome: {
            status: result.status,
            body: { error: UNREADABLE_ANSWER_SENTENCE },
            answeredBy: "backend",
          },
        },
      };
    },
    set: async (accountId, password) =>
      doneOrRefused(await post(pathOf(accountId, "/set"), password)),
    change: async (accountId, newPassword) =>
      doneOrRefused(await post(pathOf(accountId, "/change"), newPassword)),
    remove: async (accountId) =>
      doneOrRefused(await post(pathOf(accountId, "/remove"))),
    // The backend keeps an account's key on the device, so there is no
    // choice to remember it.
    unlock: async (accountId, password) =>
      doneOrRefused(await post(pathOf(accountId, "/unlock"), password)),
    confirmRemoval: async (accountId) =>
      doneOrRefused(await post(pathOf(accountId, "/confirm-removal"))),
  };
}
