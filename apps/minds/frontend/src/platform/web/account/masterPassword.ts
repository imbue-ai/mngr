// An account's master password on the web: the tab holds the one signed-in
// account's key and asks the connector itself, so every operation is the data
// key store's (dataKey.ts), answered in the shape and the vocabulary every
// platform uses.

import type {
  AccountMasterPassword,
  MasterPasswordRefusal,
  MasterPasswordRemovalBlocker,
  MasterPasswordResult,
  MasterPasswordStatus,
} from "../../account/masterPassword";
import { connectorResult, createConnectorApi } from "../../connector/api";
import { connectorFailureOf } from "../../connector/failure";
import type { Fetcher, RequestOutcome } from "../../result";
import { recordRefusal } from "../lifecycle/failures";
import {
  isDefaultKeyUnavailable,
  MASTER_PASSWORD_MIN_CODE_POINTS,
} from "./dataKey";
import type { DataKeyFailure, DataKeyResult, DataKeyStore } from "./dataKey";
import { findRemovalBlockers } from "./rekey";
import type { SealedBlobKeys } from "./rekey";
import type { WebSession } from "./session";
import type { WebWorkspaceRecords, WorkspaceRecord } from "./workspaceRecords";

const HTTP_UNAUTHORIZED = 401;
const HTTP_NOT_FOUND = 404;
const DESTROYED_STATE = "destroyed";
// The kind of the account document a cloud connection is kept in.
const CONNECTION_DOCUMENT_KIND = "connection";

const SENTENCE_BY_KIND: {
  readonly [Kind in Exclude<DataKeyFailure["kind"], "REQUEST_FAILED">]: string;
} = {
  PASSWORD_TOO_SHORT: `A master password has at least ${MASTER_PASSWORD_MIN_CODE_POINTS} characters.`,
  WRONG_PASSWORD: "That is not the account's master password.",
  LOCKED: "Enter the account's master password on this device first.",
  KEY_NOT_CURRENT:
    "The account's master password was set or changed on another device since it was entered here. Enter the current one, then try again.",
  DEFAULT_KEY_KEPT_CHANGING:
    "The account's key was replaced while its master password was being removed, so nothing was changed. Try again.",
  ALREADY_SET:
    "This account already has a master password. Enter it to unlock the account here.",
  NOT_SET: "This account has no master password.",
  REMOVAL_BLOCKED:
    "The master password protects material in this account, so it cannot be removed.",
  BLOBS_KEPT_CHANGING:
    "The account's records kept changing while its key was being changed, so nothing was changed. Try again.",
  DEFAULT_KEY_UNAVAILABLE:
    "Imbue Studio could not provide this account's key just now. Try again later.",
  DAMAGED_KEY_BUNDLE:
    "The account's stored key is damaged, so no password can unlock it. Change the master password from a device where the account is still unlocked, or contact support.",
};

export interface WebMasterPasswordDeps {
  /** Reaches the connector as the signed-in account. */
  readonly connector: Fetcher;
  readonly session: WebSession;
  readonly dataKey: DataKeyStore;
  readonly records: Pick<WebWorkspaceRecords, "list">;
}

function requestFailed(outcome: RequestOutcome): MasterPasswordRefusal {
  return {
    kind: "REQUEST_FAILED",
    message:
      outcome.status === 0
        ? "Imbue Studio could not be reached. Check your connection, then try again."
        : connectorFailureOf(outcome).message ||
          `The request failed (HTTP ${outcome.status}).`,
    outcome,
  };
}

/** An operation that threw, as the refusal it is answered with. Deriving a
 * key in the page and keeping one in the browser's storage can each fail
 * outright, and no method of the group rejects. */
function thrownRefusal(thrown: unknown): MasterPasswordRefusal {
  console.error("A master password operation stopped on an error", thrown);
  return {
    kind: "REQUEST_FAILED",
    message: thrown instanceof Error ? thrown.message : String(thrown),
    outcome: { status: 0, body: null },
  };
}

async function unlessThrown<T>(
  operation: () => Promise<MasterPasswordResult<T>>,
): Promise<MasterPasswordResult<T>> {
  try {
    return await operation();
  } catch (thrown) {
    return { ok: false, refusal: thrownRefusal(thrown) };
  }
}

/** What stands in the way of a removal, named from the account's records.
 * The web holds no name for a document, so each is named by its kind and
 * id. */
function namedBlockers(
  blockers: SealedBlobKeys,
  records: readonly WorkspaceRecord[],
): MasterPasswordRemovalBlocker[] {
  const recordByWorkspaceId = new Map(
    records.map((record) => [record.agent_id, record]),
  );
  const isConnection = (document: { kind: string }): boolean =>
    document.kind === CONNECTION_DOCUMENT_KIND;
  const connections = blockers.documents
    .filter(isConnection)
    .map((document): MasterPasswordRemovalBlocker => ({
      kind: "CONNECTION",
      id: document.docId,
      name: `${document.kind}/${document.docId}`,
      isDestroyed: false,
    }));
  const workspaces = blockers.workspaceIds.map(
    (workspaceId): MasterPasswordRemovalBlocker => {
      const record = recordByWorkspaceId.get(workspaceId);
      return {
        kind: "WORKSPACE",
        id: workspaceId,
        name: record?.display_name || workspaceId,
        isDestroyed: record?.state === DESTROYED_STATE,
      };
    },
  );
  const otherDocuments = blockers.documents
    .filter((document) => !isConnection(document))
    .map((document): MasterPasswordRemovalBlocker => {
      const name = `${document.kind}/${document.docId}`;
      return { kind: "DOCUMENT", id: name, name, isDestroyed: false };
    });
  return [...connections, ...workspaces, ...otherDocuments];
}

export function createWebMasterPassword(
  deps: WebMasterPasswordDeps,
): AccountMasterPassword {
  const { session, dataKey, records } = deps;
  const api = createConnectorApi(deps.connector);

  /** The refusal of an operation on an account the tab is not for, or null
   * for the one signed-in account. */
  function notThisAccount(accountId: string): MasterPasswordRefusal | null {
    const signedInId = session.accountId();
    if (signedInId !== "" && accountId === signedInId) return null;
    const [status, error] =
      signedInId === ""
        ? [HTTP_UNAUTHORIZED, "You are signed out of Imbue Studio."]
        : [HTTP_NOT_FOUND, "No signed-in account has that id."];
    return {
      kind: "REQUEST_FAILED",
      message: error,
      outcome: { status, body: { error } },
    };
  }

  /** What stands in the way by name, or the read that failed. */
  async function removalBlockers(
    blockers: SealedBlobKeys,
  ): Promise<MasterPasswordResult<MasterPasswordRemovalBlocker[]>> {
    const listed = await records.list();
    return listed.ok
      ? { ok: true, value: namedBlockers(blockers, listed.value) }
      : { ok: false, refusal: requestFailed(recordRefusal(listed.failure)) };
  }

  async function refusalOf(
    failure: DataKeyFailure,
  ): Promise<MasterPasswordRefusal> {
    if (failure.kind === "REQUEST_FAILED")
      return requestFailed(failure.outcome);
    const message = SENTENCE_BY_KIND[failure.kind];
    // A page reads it as the refusal every platform answers for a rekey
    // refused for its key, and the sentence says which key.
    if (failure.kind === "DEFAULT_KEY_KEPT_CHANGING")
      return { kind: "KEY_NOT_CURRENT", message };
    if (failure.kind !== "REMOVAL_BLOCKED")
      return { kind: failure.kind, message };
    const named = await removalBlockers(failure.blockers);
    // A list of names that could not be read leaves the removal blocked all
    // the same, by what the ids say.
    return {
      kind: "REMOVAL_BLOCKED",
      message,
      removalBlockers: named.ok
        ? named.value
        : namedBlockers(failure.blockers, []),
    };
  }

  function ended(
    accountId: string,
    operation: () => Promise<DataKeyResult>,
  ): Promise<MasterPasswordResult<null>> {
    return unlessThrown(async () => {
      const refusal = notThisAccount(accountId);
      if (refusal !== null) return { ok: false, refusal };
      const result = await operation();
      return result.ok
        ? { ok: true, value: null }
        : { ok: false, refusal: await refusalOf(result.failure) };
    });
  }

  async function read(
    accountId: string,
  ): Promise<MasterPasswordResult<MasterPasswordStatus>> {
    const refusal = notThisAccount(accountId);
    if (refusal !== null) return { ok: false, refusal };
    const loaded = await dataKey.loadForAccount(accountId);
    if (!loaded.ok)
      return {
        ok: false,
        refusal: isDefaultKeyUnavailable(loaded)
          ? {
              kind: "DEFAULT_KEY_UNAVAILABLE",
              message: SENTENCE_BY_KIND.DEFAULT_KEY_UNAVAILABLE,
            }
          : requestFailed(loaded),
      };
    if (loaded.body.keyState === "DEFAULT")
      return { ok: true, value: { state: "NOT_SET" } };
    if (loaded.body.keyState === "REMOVED_ELSEWHERE")
      return { ok: true, value: { state: "REMOVED_ELSEWHERE" } };
    if (loaded.body.key === null)
      return { ok: true, value: { state: "LOCKED" } };
    const sealed = await connectorResult(api.GET("/sync/sealed-blobs"));
    if (!sealed.ok) return { ok: false, refusal: requestFailed(sealed) };
    const named = await removalBlockers(
      await findRemovalBlockers(sealed.body, [loaded.body.key]),
    );
    return named.ok
      ? { ok: true, value: { state: "SET", removalBlockers: named.value } }
      : named;
  }

  return {
    read: (accountId) => unlessThrown(() => read(accountId)),
    set: (accountId, password) =>
      ended(accountId, () => dataKey.setPassword(accountId, password)),
    change: (accountId, newPassword) =>
      ended(accountId, () => dataKey.changePassword(accountId, newPassword)),
    remove: (accountId) =>
      ended(accountId, () => dataKey.removePassword(accountId)),
    unlock: (accountId, password, isRemembered) =>
      ended(accountId, () => dataKey.unlock(accountId, password, isRemembered)),
    confirmRemoval: (accountId) =>
      ended(accountId, () => dataKey.confirmRemoval(accountId)),
  };
}
