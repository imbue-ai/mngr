// The account's workspace records at the connector, read and written from
// the tab. A record is written only as a change, by the rules of
// recordChanges.ts, through the connector's route keyed by workspace. Its
// encrypted part is opened and sealed here with the account's data key. A
// write that carries the part names the key it was sealed under, and the
// connector refuses one sealed under a key that is not the account's.
//
// The default key of an account with no master password stops being the
// account's when the connector's secret is rotated. The connector then seals
// each part again itself, so the tab's only part is to read the key again:
// when a write is refused for naming the key it holds, after which the change
// is made once more, and when a part does not open under it.
//
// `record-rewrite-cases.json` at the front end's root holds the exchanges
// with the connector that this and the desktop's record store are both
// tested against.

import type { components } from "../../../generated/connector";
import { connectorResult, createConnectorApi } from "../../connector/api";
import { connectorFailureOf } from "../../connector/failure";
import { outcomeOf } from "../../result";
import type { Fetcher, JsonObject, RequestOutcome } from "../../result";
import { isDefaultKeyReplaced, isSameKey } from "./dataKey";
import type {
  CheckedSealingKey,
  HeldAccountKey,
  SealingKey,
} from "./dataKey";
import {
  applyRecordChange,
  isImbueCloudProviderKind,
  isRecordPartSealable,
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
  isRecordPartSealedFor,
  recordPartSealedFor,
  UnreadableRecordSecretsError,
  withoutSealedFor,
} from "./recordSecrets";
import type { RecordSecrets } from "./recordSecrets";

/** A workspace record as the connector answers it. The connector leaves
 * `record_format` out of an answer when it is 1. */
export type WorkspaceRecord = Omit<
  components["schemas"]["WorkspaceRecordResponse"],
  "record_format"
> & { record_format?: number };

/** Whether a record is of a workspace on a machine of Imbue Cloud's, which
 * the connector lists among the account's machines. Any other runs where the
 * desktop that made it put it, and the connector holds no machine for it. */
export function isImbueCloudRecord(record: WorkspaceRecord): boolean {
  return isImbueCloudProviderKind(record.provider_kind);
}

const UNNAMED_DEVICE_LABEL = "another computer";

/** What the device that runs a record's workspace is called, for a workspace
 * that is not on a machine of Imbue Cloud's: the name the desktop that made
 * it gave, or a plain one for a record that names none. */
export function hostingDeviceLabelOf(record: WorkspaceRecord): string {
  return record.device_label || UNNAMED_DEVICE_LABEL;
}

const OWN_CLOUD_LABELS: Readonly<Record<string, string>> = {
  aws: "AWS",
  gcp: "GCP",
  azure: "Azure",
  modal: "Modal",
};
const OWN_CLOUD_PROVIDER_KIND = new RegExp(
  `^(${Object.keys(OWN_CLOUD_LABELS).join("|")})_[0-9a-f]{32}$`,
);

/** What the cloud a record's workspace runs on is called, where that is a
 * cloud account of the user's own: its record names the connection to the
 * account, as the cloud and 32 hex digits. Null for any other record. */
export function ownCloudLabelOf(record: WorkspaceRecord): string | null {
  const named = OWN_CLOUD_PROVIDER_KIND.exec(record.provider_kind);
  return named === null ? null : OWN_CLOUD_LABELS[named[1]];
}

/** Where a record's workspace runs, as the words that follow "runs on", for
 * a workspace that is not on a machine of Imbue Cloud's: a cloud account of
 * the user's own, which is on no computer, or the computer that runs it. */
export function hostingPlaceOf(record: WorkspaceRecord): string {
  const ownCloud = ownCloudLabelOf(record);
  return ownCloud === null
    ? hostingDeviceLabelOf(record)
    : `your ${ownCloud} account`;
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
const KEY_NOT_CURRENT_MESSAGE =
  "The account's key is no longer the one this page holds, so this workspace's secrets were not saved.";
const REFUSED_STATUS = 409;
const RECORD_FORMAT_TOO_NEW_CODE = "record_format_too_new";
const REVISION_CONFLICT_CODE = "revision_conflict";
const KEY_NOT_CURRENT_CODE = "key_not_current";
const MASTER_PASSWORD_REQUIRED_CODE = "master_password_required";

/** Why a record was not read or written, apart from a request that failed.
 *
 * - `LOCKED`: this tab does not hold the account's data key, or holds one
 *   the account no longer uses.
 * - `KEY_NOT_CURRENT`: the connector refused the write because the key its
 *   encrypted part was sealed under had just stopped being the account's.
 *   Nothing was written.
 * - `UNREADABLE_SECRETS`: the record's encrypted part cannot be read with
 *   this tab's key. During a rotation of the connector's secret that is a
 *   part still under the default key from before it, which is left as stored
 *   and read once the connector has sealed it again.
 * - `RECORD_TOO_NEW`: a newer client manages the record, and nothing is
 *   written to it.
 * - `PAYLOAD_TOO_NEW`: a newer client wrote the encrypted part, and no action
 *   is applied to it. A change that names only fields is still written.
 * - `CONFLICT`: the record kept changing under the write.
 * - `INVALID_CHANGE`: the change cannot be built, as with a new record that
 *   names no machine. */
export type RecordFailureKind =
  | "LOCKED"
  | "KEY_NOT_CURRENT"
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
  /** Whether the change's actions on the encrypted part were left out,
   * because only a master password may protect what they would store: the
   * account has none, and the record is not an Imbue Cloud record. The
   * fields the change names were written all the same. */
  readonly isEncryptedPartLeftOut: boolean;
}

/** What the record code asks of whatever holds the account's keys, beside
 * the key itself. */
export interface RecordKeyHooks {
  /** The account's default key as the connector answers it now, for a part
   * the default key the tab holds does not open; null where the tab holds no
   * default key, or it could not be read. */
  readonly defaultKeyReadAgain?: () => Promise<Uint8Array | null>;
  /** Called when the connector refuses a write for the key it names, before
   * the write is reported as not made: the tab's key is to be checked against
   * the account's at once, with its default key read again. */
  readonly onKeyNotCurrent?: () => Promise<void>;
}

/** The web's reading and writing of the account's workspace records. */
export interface WebWorkspaceRecords {
  /** Every record of the account, the destroyed ones included. */
  list(): Promise<RecordResult<readonly WorkspaceRecord[]>>;
  /** The contents of a record's encrypted part, with every field it holds
   * but the record it names; null for a record with none, and for one whose
   * part is not read with no master password. */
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

class KeyNotCurrentError extends Error {}

/** The connector refused a write's encrypted part for an account that has
 * no master password. */
class MasterPasswordRequiredError extends Error {}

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
  [KeyNotCurrentError, failed("KEY_NOT_CURRENT")],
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
 * signed-in account. `heldKey` answers the account's data key with the
 * account it is for and which of its keys it is, or null while the tab holds
 * none, and is what an encrypted part is opened with and judged by.
 * `sealingKey` answers the key an encrypted part is sealed under.
 *
 * A part is read only where the sealing rule lets one be sealed: with no
 * master password the tab's key is one the connector derives, so the part of
 * a record that is not an Imbue Cloud record is one no client sealed. A part
 * that names another record than the one it was found on is unreadable. */
export function createWebWorkspaceRecords(
  fetcher: Fetcher,
  heldKey: () => HeldAccountKey | null,
  sealingKey: SealingKey,
  hooks: RecordKeyHooks = {},
): WebWorkspaceRecords {
  const api = createConnectorApi(fetcher);
  // The parts the default key was read again for, by workspace, with the
  // revision each was at. One read serves a part until its record moves: a
  // part that still does not open is under a key the tab cannot have.
  const revisionReadAgainForByWorkspaceId = new Map<string, number>();

  function requiredHeldKey(): HeldAccountKey {
    const held = heldKey();
    if (held === null) throw new LockedError(LOCKED_MESSAGE);
    return held;
  }

  async function checkedSealingKey(): Promise<CheckedSealingKey | null> {
    const checked = await sealingKey();
    if (!checked.ok) throw new RequestFailedError(checked);
    return checked.body;
  }

  /** Another key to try on a part that `triedKey`, the tab's default key,
   * did not open; null when there is none. A tab that only reads is told
   * nothing of a rotation of the connector's secret, so the part may be under
   * a default key it has yet to read. */
  async function anotherKeyFor(
    record: WorkspaceRecord,
    triedKey: Uint8Array,
  ): Promise<Uint8Array | null> {
    if (
      revisionReadAgainForByWorkspaceId.get(record.agent_id) === record.revision
    )
      return null;
    const readAgain = (await hooks.defaultKeyReadAgain?.()) ?? null;
    if (readAgain === null) return null;
    revisionReadAgainForByWorkspaceId.set(record.agent_id, record.revision);
    return isSameKey(readAgain, triedKey) ? null : readAgain;
  }

  /** The contents of a record's part, the record it names included; null
   * for a record with none and for one whose part is not read at all. */
  async function decryptedSecretsOf(
    record: WorkspaceRecord,
  ): Promise<RecordSecrets | null> {
    const encrypted = record.encrypted_secrets ?? null;
    if (encrypted === null) return null;
    const held = requiredHeldKey();
    if (!isRecordPartSealable(held.keyState, record.provider_kind)) return null;
    let secrets: RecordSecrets;
    try {
      secrets = await decryptRecordSecrets(held.key, encrypted);
    } catch (error) {
      if (!(error instanceof UnreadableRecordSecretsError)) throw error;
      const anotherKey = await anotherKeyFor(record, held.key);
      if (anotherKey === null) throw error;
      secrets = await decryptRecordSecrets(anotherKey, encrypted);
    }
    if (!isRecordPartSealedFor(secrets, held.userId, record.agent_id))
      throw new UnreadableRecordSecretsError(
        "the record's secrets were sealed for another record",
      );
    return secrets;
  }

  /** Send one write. `sealing` is the account's key as it was checked for
   * this change, or null for a tab that holds none. */
  async function sendWrite(
    workspaceId: string,
    write: RecordWrite,
    sealing: CheckedSealingKey | null,
  ): Promise<RecordWriteAnswer<WorkspaceRecord>> {
    const body: Record<string, unknown> = { ...write.record };
    if (write.isSecretsNamed && write.secrets !== null) {
      if (sealing === null) throw new LockedError(LOCKED_MESSAGE);
      body["encrypted_secrets"] = await encryptRecordSecrets(
        sealing.key,
        recordPartSealedFor(
          write.secrets,
          sealing.userId,
          workspaceId,
          typeof write.record["provider_kind"] === "string"
            ? write.record["provider_kind"]
            : "",
        ),
      );
      body["sealing_key_check"] = sealing.keyCheck;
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
    if (refusal.code === KEY_NOT_CURRENT_CODE) {
      await hooks.onKeyNotCurrent?.();
      throw new KeyNotCurrentError(KEY_NOT_CURRENT_MESSAGE);
    }
    if (refusal.code === MASTER_PASSWORD_REQUIRED_CODE)
      throw new MasterPasswordRequiredError(refusal.message);
    const stored = refusal.fields["stored"];
    // CLEANUP: a connector from before it named this refusal sends no code
    // with it. Drop the `null` reading once every tier's connector names
    // `revision_conflict` for a record, as it does for a document.
    const isRecordMoved =
      refusal.code === REVISION_CONFLICT_CODE || refusal.code === null;
    if (!isRecordMoved || !isJsonObject(stored))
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
      const secrets = await decryptedSecretsOf(record);
      return {
        ok: true,
        value: secrets === null ? null : withoutSealedFor(secrets),
      };
    } catch (error) {
      const failure = failureOf(error);
      if (failure === null) throw error;
      return { ok: false, failure };
    }
  }

  /** Apply `change` once. `sealing` is the account's key as it was checked
   * for the change, or null for a change with no action and for a tab that
   * holds no key. */
  async function applyChangeUnder(
    workspaceId: string,
    change: RecordChange,
    sealing: CheckedSealingKey | null,
  ): Promise<RecordResult<AppliedRecordChange>> {
    const listed = await list();
    if (!listed.ok) return listed;
    const stored =
      listed.value.find((each) => each.agent_id === workspaceId) ?? null;
    const hasActions = (change.secrets ?? []).length > 0;
    const fieldsAlone: RecordChange = { fields: change.fields };
    const providerKind =
      change.fields?.provider_kind ?? stored?.provider_kind ?? "";
    const isPartSealable =
      sealing === null || isRecordPartSealable(sealing.keyState, providerKind);
    const write = (applied: RecordChange) =>
      applyRecordChange(
        workspaceId,
        stored,
        applied,
        // A change with no action never opens the encrypted part, so it
        // is written from a locked tab and to a part this tab cannot read.
        (record) =>
          (applied.secrets ?? []).length > 0
            ? decryptedSecretsOf(record)
            : null,
        (planned) => sendWrite(workspaceId, planned, sealing),
      );
    // For a record the sealing rule excludes, no action on the encrypted
    // part is owed: the secrets stay where they are.
    let isEncryptedPartLeftOut = hasActions && !isPartSealable;
    let outcome;
    try {
      outcome = await write(isEncryptedPartLeftOut ? fieldsAlone : change);
    } catch (error) {
      if (!(error instanceof MasterPasswordRequiredError)) throw error;
      // The connector holds the same rule. The write is sent again
      // without the part, so that what it names beside the part lands.
      isEncryptedPartLeftOut = true;
      outcome = await write(fieldsAlone);
    }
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
        isEncryptedPartLeftOut,
      },
    };
  }

  return {
    list,
    secretsOf,

    async applyChange(workspaceId, change) {
      const hasActions = (change.secrets ?? []).length > 0;
      try {
        // The key is checked once for a change, before anything is read: the
        // rule that says whether the part may be sealed at all needs the
        // account's key state. A tab that holds no key is told so where it
        // comes to need one.
        const sealing = hasActions ? await checkedSealingKey() : null;
        try {
          return await applyChangeUnder(workspaceId, change, sealing);
        } catch (error) {
          if (!(error instanceof KeyNotCurrentError) || sealing === null)
            throw error;
          // The refusal had the tab check its key. A tab that check left
          // holding none is locked. Where it found the default key
          // replaced, the change is made once more, under the key the tab
          // now holds.
          if (heldKey() === null) throw error;
          const sealingNow = await checkedSealingKey();
          if (sealingNow === null || !isDefaultKeyReplaced(sealing, sealingNow))
            throw error;
          return await applyChangeUnder(workspaceId, change, sealingNow);
        }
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
