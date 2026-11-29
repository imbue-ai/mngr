// The account's workspace records at the connector, read and written from
// the tab. A record is written only as a change, by the rules of
// recordChanges.ts, through the connector's route keyed by workspace. Its
// encrypted part is opened and sealed here with the account's data key, which
// the connector never holds.
//
// `record-rewrite-cases.json` at the front end's root holds the exchanges
// with the connector that this and the desktop's record store are both
// tested against.

import type { components } from "../../../generated/connector";
import { connectorResult, createConnectorApi } from "../../connector/api";
import { connectorFailureOf } from "../../connector/failure";
import { outcomeOf } from "../../result";
import type { Fetcher, JsonObject, RequestOutcome } from "../../result";
import type { SealingKey } from "./dataKey";
import {
  applyRecordChange,
  RecordChangeError,
  RecordConflictError,
  RecordPayloadTooNewError,
  RecordTooNewError,
  SUPPORTED_RECORD_FORMAT,
} from "./recordChanges";
import type {
  RecordChange,
  RecordWrite,
  RecordWriteAnswer,
} from "./recordChanges";
import {
  decryptRecordSecrets,
  encryptRecordSecrets,
  UnreadableRecordSecretsError,
} from "./recordSecrets";
import type { RecordSecrets } from "./recordSecrets";

/** A workspace record as the connector answers it. The connector leaves
 * `record_format` out of an answer when it is 1. */
export type WorkspaceRecord = Omit<
  components["schemas"]["WorkspaceRecordResponse"],
  "record_format"
> & { record_format?: number };

const IMBUE_CLOUD_PROVIDER_PREFIX = "imbue_cloud";

/** Whether a record is of a workspace on a machine of Imbue Cloud's, which
 * the connector lists among the account's machines. Any other runs where the
 * desktop that made it put it, and the connector holds no machine for it. */
export function isImbueCloudRecord(record: WorkspaceRecord): boolean {
  return record.provider_kind.startsWith(IMBUE_CLOUD_PROVIDER_PREFIX);
}

const ACTIVE_STATE = "active";

/** Whether a record is the bare one the connector writes for a lease: active,
 * at revision 1, with no encrypted part and no device named. A web create's
 * claim writes the whole record, so a bare one is a desktop's create: one
 * under way, or one that desktop has yet to discard. */
export function isBareRecord(record: WorkspaceRecord): boolean {
  return (
    record.state === ACTIVE_STATE &&
    record.revision === 1 &&
    (record.encrypted_secrets ?? null) === null &&
    (record.device_label ?? "") === ""
  );
}

const LOCKED_MESSAGE =
  "Unlock the account with its master password to read or change this workspace's secrets.";
const REFUSED_STATUS = 409;
const RECORD_FORMAT_TOO_NEW_CODE = "record_format_too_new";

/** Why a record was not read or written, apart from a request that failed.
 *
 * - `LOCKED`: this tab does not hold the account's data key, or holds one
 *   the account no longer uses.
 * - `UNREADABLE_SECRETS`: the record's encrypted part cannot be read with
 *   this tab's key.
 * - `RECORD_TOO_NEW`: a newer client manages the record, and nothing is
 *   written to it.
 * - `PAYLOAD_TOO_NEW`: a newer client wrote the encrypted part, and no action
 *   is applied to it. A change that names only fields is still written.
 * - `CONFLICT`: the record kept changing under the write.
 * - `INVALID_CHANGE`: the change cannot be built, as with a new record that
 *   names no machine. */
export type RecordFailureKind =
  | "LOCKED"
  | "UNREADABLE_SECRETS"
  | "RECORD_TOO_NEW"
  | "PAYLOAD_TOO_NEW"
  | "CONFLICT"
  | "INVALID_CHANGE";

export type RecordFailure =
  | { readonly kind: RecordFailureKind; readonly message: string }
  | { readonly kind: "REQUEST_FAILED"; readonly outcome: RequestOutcome };

export type RecordResult<T> =
  | { readonly ok: true; readonly value: T }
  | { readonly ok: false; readonly failure: RecordFailure };

/** How a change to a record ended. */
export interface AppliedRecordChange {
  /** The record as it now stands: as the connector answered the write, or as
   * it was read when it already held everything the change asks for. */
  readonly record: WorkspaceRecord;
  /** Whether a write was needed. */
  readonly isWritten: boolean;
  /** The encrypted part's contents as written, or null when the write did
   * not carry it. */
  readonly writtenSecrets: RecordSecrets | null;
}

/** The web's reading and writing of the account's workspace records. */
export interface WebWorkspaceRecords {
  /** Every record of the account, the destroyed ones included. */
  list(): Promise<RecordResult<readonly WorkspaceRecord[]>>;
  /** The contents of a record's encrypted part, with every field it holds;
   * null for a record with none. */
  secretsOf(
    record: WorkspaceRecord,
  ): Promise<RecordResult<RecordSecrets | null>>;
  /** Apply one change to a workspace's record: the fields it names and its
   * actions on the encrypted part. A write the connector refuses because the
   * record moved is built again on the record it answered. A change with no
   * action is written whether or not the tab holds the data key. */
  applyChange(
    workspaceId: string,
    change: RecordChange,
  ): Promise<RecordResult<AppliedRecordChange>>;
  /** Take a record off the account's list without giving up its backups: the
   * connector keeps one that holds anything to recover as destroyed. It
   * refuses while the workspace's machine is still leased, which a write of
   * the record as destroyed is not: the connector releases the machine of a
   * record that stays destroyed. */
  retire(record: WorkspaceRecord): Promise<RecordResult<null>>;
}

class LockedError extends Error {}

class RequestFailedError extends Error {
  constructor(readonly outcome: RequestOutcome) {
    super("the connector did not accept the request");
  }
}

function failed(kind: RecordFailureKind) {
  return (message: string): RecordFailure => ({ kind, message });
}

// The more specific error comes first, as a payload that is too new is also
// a record that is.
const FAILURE_BY_ERROR: readonly (readonly [
  new (...args: never[]) => Error,
  (message: string) => RecordFailure,
])[] = [
  [LockedError, failed("LOCKED")],
  [UnreadableRecordSecretsError, failed("UNREADABLE_SECRETS")],
  [RecordPayloadTooNewError, failed("PAYLOAD_TOO_NEW")],
  [RecordTooNewError, failed("RECORD_TOO_NEW")],
  [RecordConflictError, failed("CONFLICT")],
  [RecordChangeError, failed("INVALID_CHANGE")],
];

/** The failure an error stands for, or null for one that is a defect. */
function failureOf(error: unknown): RecordFailure | null {
  if (error instanceof RequestFailedError)
    return { kind: "REQUEST_FAILED", outcome: error.outcome };
  if (!(error instanceof Error)) return null;
  const known = FAILURE_BY_ERROR.find(([type]) => error instanceof type);
  return known === undefined ? null : known[1](error.message);
}

function isJsonObject(value: unknown): value is JsonObject {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** The account's records over `fetcher`, which reaches the connector as the
 * signed-in account. `dataKey` answers the account's data key, or null while
 * the tab is locked, and is what an encrypted part is opened with.
 * `sealingKey` answers the key an encrypted part is sealed under. */
export function createWebWorkspaceRecords(
  fetcher: Fetcher,
  dataKey: () => Uint8Array | null,
  sealingKey: SealingKey,
): WebWorkspaceRecords {
  const api = createConnectorApi(fetcher);

  function requiredDataKey(): Uint8Array {
    const dek = dataKey();
    if (dek === null) throw new LockedError(LOCKED_MESSAGE);
    return dek;
  }

  async function requiredSealingKey(): Promise<Uint8Array> {
    const checked = await sealingKey();
    if (!checked.ok) throw new RequestFailedError(checked);
    if (checked.body === null) throw new LockedError(LOCKED_MESSAGE);
    return checked.body;
  }

  async function decryptedSecretsOf(
    record: WorkspaceRecord,
  ): Promise<RecordSecrets | null> {
    const encrypted = record.encrypted_secrets ?? null;
    if (encrypted === null) return null;
    return decryptRecordSecrets(requiredDataKey(), encrypted);
  }

  async function sendWrite(
    workspaceId: string,
    write: RecordWrite,
  ): Promise<RecordWriteAnswer<WorkspaceRecord>> {
    const body: Record<string, unknown> = { ...write.record };
    if (write.isSecretsNamed && write.secrets !== null) {
      body["encrypted_secrets"] = await encryptRecordSecrets(
        await requiredSealingKey(),
        write.secrets,
      );
    }
    const result = await connectorResult(
      api.PUT("/sync/records/by-workspace/{workspace_id}", {
        params: { path: { workspace_id: workspaceId } },
        // The request carries the fields the write names and no others: the
        // connector keeps what it stores for a field a request leaves out.
        body: body as components["schemas"]["WorkspaceRecordModel"],
      }),
    );
    if (result.ok) return { kind: "STORED", record: result.body };
    if (result.status !== REFUSED_STATUS) throw new RequestFailedError(result);
    const refusal = connectorFailureOf(result);
    if (refusal.code === RECORD_FORMAT_TOO_NEW_CODE)
      throw new RecordTooNewError();
    const stored = refusal.fields["stored"];
    if (refusal.code !== null || !isJsonObject(stored))
      throw new RequestFailedError(result);
    return { kind: "REFUSED", storedRecord: stored as WorkspaceRecord };
  }

  async function list(): Promise<RecordResult<readonly WorkspaceRecord[]>> {
    const result = await connectorResult(api.GET("/sync/records"));
    // The list is read entry by entry: an answer that holds none is no
    // answer, and one entry that is no record does not hide the others.
    const entries: unknown = result.ok ? result.body?.records : null;
    if (!Array.isArray(entries)) {
      return {
        ok: false,
        failure: { kind: "REQUEST_FAILED", outcome: outcomeOf(result) },
      };
    }
    const records = entries.filter(isJsonObject);
    if (records.length !== entries.length) {
      console.warn(
        `Skipped ${entries.length - records.length} workspace record(s) the connector answered that are not objects`,
      );
    }
    return { ok: true, value: records as WorkspaceRecord[] };
  }

  async function secretsOf(
    record: WorkspaceRecord,
  ): Promise<RecordResult<RecordSecrets | null>> {
    try {
      return { ok: true, value: await decryptedSecretsOf(record) };
    } catch (error) {
      const failure = failureOf(error);
      if (failure === null) throw error;
      return { ok: false, failure };
    }
  }

  return {
    list,
    secretsOf,

    async applyChange(workspaceId, change) {
      const listed = await list();
      if (!listed.ok) return listed;
      const stored =
        listed.value.find((each) => each.agent_id === workspaceId) ?? null;
      const hasActions = (change.secrets ?? []).length > 0;
      try {
        const outcome = await applyRecordChange(
          workspaceId,
          stored,
          change,
          // A change with no action never opens the encrypted part, so it is
          // written from a locked tab and to a part this tab cannot read.
          (record) => (hasActions ? decryptedSecretsOf(record) : null),
          (write) => sendWrite(workspaceId, write),
        );
        if (outcome.storedRecord === null)
          throw new Error(
            `Applying a change to ${workspaceId} ended with no record`,
          );
        return {
          ok: true,
          value: {
            record: outcome.storedRecord,
            isWritten: outcome.writeCount > 0,
            writtenSecrets: outcome.writtenSecrets,
          },
        };
      } catch (error) {
        const failure = failureOf(error);
        if (failure === null) throw error;
        return { ok: false, failure };
      }
    },

    async retire(record) {
      if ((record.record_format ?? 1) > SUPPORTED_RECORD_FORMAT)
        return {
          ok: false,
          failure: failed("RECORD_TOO_NEW")(new RecordTooNewError().message),
        };
      const result = await connectorResult(
        api.POST("/sync/records/by-workspace/{workspace_id}/retire", {
          params: { path: { workspace_id: record.agent_id } },
        }),
      );
      return result.ok
        ? { ok: true, value: null }
        : { ok: false, failure: { kind: "REQUEST_FAILED", outcome: result } };
    },
  };
}
