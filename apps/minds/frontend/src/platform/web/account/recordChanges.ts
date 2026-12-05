// The rules by which a workspace record is written when more than one client
// writes it, as the desktop's backend has them in
// imbue/minds/desktop_client/workspace_record_changes.py. Every desktop
// signed in to the account writes the record, and so does this tab, each from
// a copy that can be a minute old. So a writer never sends its copy. It sends
// a change:
//
// 1. A write is a change applied to the record as stored.
// 2. A write the connector refuses because the record moved is built again,
//    from the same change and the record the refusal answered, a bounded
//    number of times. What was built before the refusal is never sent again.
// 3. A field of the encrypted part is set or moved only by an action that
//    means it. No action removes backup credentials outright: the ones taken
//    out of use move to `restic_env_archived`, since each holds the only
//    password that opens its repository.
// 4. `FILL_MISSING` sets a field the record lacks and leaves every field it
//    has.
// 5. Outside the encrypted part a change names the fields it changes, and the
//    connector keeps what it stores for the others.
//
// Whether a client may write a record's encrypted part at all is the sealing
// rule (`isRecordPartSealable`): an account with no master password seals
// under a key the connector can derive, so only the part of an Imbue Cloud
// record, whose machine Imbue's operators can read anyway, is sealed for it.
//
// `record-write-cases.json` at the front end's root holds the cases both
// implementations are tested against.

import { ended, moved, writeRebuildingOnRefusal } from "../../rebuiltWrite";
import type { JsonObject } from "../../result";
import { repositoryOfEnv } from "../../workspace/resticEnv";
import type { RecordSecrets } from "./recordSecrets";

/** The newest record format this build writes. */
export const SUPPORTED_RECORD_FORMAT = 1;

/** The newest format of the encrypted part this build understands. Format 2
 * added `host_access`; a payload without it is still written as format 1. */
export const SUPPORTED_PAYLOAD_FORMAT = 2;

export const RECORD_TOO_NEW_MESSAGE =
  "This workspace was managed by a newer version of Imbue Studio; reload the page to manage it.";

const FIRST_REVISION = 1;
const HOST_ACCESS_PAYLOAD_FORMAT = 2;

const BACKUP_CREDENTIALS_KEY = "restic_env";
// The credentials of the repositories a workspace used before, as a map from
// a repository's address (`repositoryOfEnv`) to the text of its restic.env.
const ARCHIVED_BACKUP_CREDENTIALS_KEY = "restic_env_archived";
/** The field of a record's encrypted part that names the public half of the
 * key the workspace's doorway signs answers with. */
export const DOORWAY_ANSWER_KEY = "doorway_answer_key";

// The fields a request to the connector must carry, whether or not the change
// names them.
const REQUIRED_WIRE_FIELDS = [
  "host_id",
  "display_name",
  "provider_kind",
  "state",
] as const;
const VALUE_OF_ABSENT_REQUIRED_FIELD: Readonly<Record<string, string>> = {
  display_name: "",
  provider_kind: "",
  state: "active",
};

// The provider a leased machine's record names: this spelling alone, or
// followed by an underscore and the account.
export const IMBUE_CLOUD_PROVIDER_KIND = "imbue_cloud";

/** Which key an account's blobs are sealed under.
 *
 * - `DEFAULT`: no master password. The key is the default key, which the
 *   connector derives for the account's signed-in owner.
 * - `PROTECTED`: a master password. The key is a random one that only that
 *   password unwraps. */
export type AccountKeyState = "DEFAULT" | "PROTECTED";

/** Whether a record's provider is Imbue Cloud, in either spelling the
 * connector writes on a leased machine's record. */
export function isImbueCloudProviderKind(providerKind: string): boolean {
  return (
    providerKind === IMBUE_CLOUD_PROVIDER_KIND ||
    providerKind.startsWith(`${IMBUE_CLOUD_PROVIDER_KIND}_`)
  );
}

/** Whether a client may seal a record's encrypted part: any record's with a
 * master password, else an Imbue Cloud record's alone. */
export function isRecordPartSealable(
  keyState: AccountKeyState,
  providerKind: string,
): boolean {
  switch (keyState) {
    case "PROTECTED":
      return true;
    case "DEFAULT":
      return isImbueCloudProviderKind(providerKind);
  }
}

/** The material by which a machine a desktop adopted is reached: its
 * per-host files and host-key pins, in the layout of the provider that made
 * it. */
export interface HostAccessMaterial {
  readonly layout: string;
  readonly files: Readonly<Record<string, string>>;
  readonly pins: Readonly<Record<string, string>>;
}

/** One action on a record's encrypted part, with the values it carries. */
export type RecordSecretsAction =
  | {
      readonly action: "SET_SSH_KEY";
      /** The private key that opens the machine. */
      readonly ssh_private_key: string;
      /** known_hosts lines that pin the machine's key. */
      readonly ssh_known_hosts?: string | null;
    }
  | {
      readonly action: "SET_HOST_ACCESS";
      readonly host_access: HostAccessMaterial;
      readonly ssh_private_key?: string | null;
      readonly ssh_known_hosts?: string | null;
    }
  | {
      /** The workspace uses these credentials. The ones they replace move to
       * the archive under their repository when that repository is another,
       * and are dropped when it is the same: the new ones hold the same
       * password. */
      readonly action: "SET_BACKUP_CREDENTIALS";
      /** The backup credentials, as the text of restic.env. */
      readonly restic_env: string;
    }
  | {
      /** The workspace uses no credentials: the ones in use move to the
       * archive under their repository. */
      readonly action: "ARCHIVE_BACKUP_CREDENTIALS";
    }
  | {
      /** The workspace's doorway signs its answers with this key, which a
       * web client checks them against. */
      readonly action: "SET_DOORWAY_ANSWER_KEY";
      /** The public half of the key, as an `ssh-ed25519` line. */
      readonly doorway_answer_key: string;
    }
  | {
      /** What a client's periodic sync does with what it holds. */
      readonly action: "FILL_MISSING";
      readonly restic_env?: string | null;
      /** The credentials of repositories the workspace used before, as the
       * text of each one's restic.env by its repository's address. */
      readonly restic_env_archived?: Readonly<Record<string, string>> | null;
      readonly ssh_private_key?: string | null;
      readonly ssh_known_hosts?: string | null;
      readonly host_access?: HostAccessMaterial | null;
    };

export type RecordSecretsActionKind = RecordSecretsAction["action"];

const ACTION_KINDS: { readonly [Kind in RecordSecretsActionKind]: true } = {
  SET_SSH_KEY: true,
  SET_HOST_ACCESS: true,
  SET_BACKUP_CREDENTIALS: true,
  ARCHIVE_BACKUP_CREDENTIALS: true,
  SET_DOORWAY_ANSWER_KEY: true,
  FILL_MISSING: true,
};

/** Every action this build can apply. */
export const RECORD_SECRETS_ACTION_KINDS = Object.keys(
  ACTION_KINDS,
) as readonly RecordSecretsActionKind[];

/** The fields outside the encrypted part that a change names: the ones given
 * a value, null included. A field left out, or undefined, is not named. */
export interface RecordFieldsChange {
  /** The machine the workspace runs on. */
  readonly host_id?: string;
  readonly display_name?: string;
  readonly color?: string | null;
  /** The mngr provider instance name. */
  readonly provider_kind?: string;
  /** The install that hosts a local workspace. */
  readonly hosting_device_id?: string | null;
  readonly device_label?: string;
  /** "active" or "destroyed". */
  readonly state?: string;
  /** The machine a restored workspace came from. */
  readonly restored_from_host_id?: string | null;
  /** Where the workspace's backups live. No answer of the connector carries
   * it, so a change that names it always writes it. */
  readonly backup_bucket?: string | null;
}

const FIELD_NAMES: {
  readonly [Name in keyof Required<RecordFieldsChange>]: true;
} = {
  host_id: true,
  display_name: true,
  color: true,
  provider_kind: true,
  hosting_device_id: true,
  device_label: true,
  state: true,
  restored_from_host_id: true,
  backup_bucket: true,
};

/** One change to a workspace record. */
export interface RecordChange {
  readonly fields?: RecordFieldsChange;
  /** Actions on the encrypted part, in order. */
  readonly secrets?: readonly RecordSecretsAction[];
}

/** The request one change makes of a stored record. */
export interface RecordWrite {
  /** False when the stored record already holds everything the change asks
   * for. */
  readonly isNeeded: boolean;
  /** The fields to send, apart from the encrypted part. */
  readonly record: JsonObject;
  /** Whether the request carries the encrypted part. */
  readonly isSecretsNamed: boolean;
  /** The encrypted part's contents, when the request carries it. */
  readonly secrets: RecordSecrets | null;
}

/** What the connector answered a write with: the record it stored, or, when
 * it refused the write because the revision had moved, the record it holds. */
export type RecordWriteAnswer<StoredRecord extends JsonObject> =
  | { readonly kind: "STORED"; readonly record: StoredRecord }
  | { readonly kind: "REFUSED"; readonly storedRecord: StoredRecord };

/** How applying a change ended. */
export interface RecordWriteOutcome<StoredRecord extends JsonObject> {
  /** The record after the last write, or as it stood when no write was
   * needed. */
  readonly storedRecord: StoredRecord | null;
  /** Whether the connector answered that record, to a write or a refusal;
   * false for the caller's own. */
  readonly isStoredRecordAnswered: boolean;
  /** The encrypted part's contents as the last write sent them, or null when
   * it sent none. */
  readonly writtenSecrets: RecordSecrets | null;
  /** How many writes the connector accepted. */
  readonly writeCount: 0 | 1;
}

/** A change that cannot be built: a new record with no machine, or an action
 * with no value. */
export class RecordChangeError extends Error {}

/** The record's format is above what this build knows, so nothing is written
 * to it. */
export class RecordTooNewError extends Error {
  constructor() {
    super(RECORD_TOO_NEW_MESSAGE);
  }
}

/** The format of the record's encrypted part is above what this build knows,
 * so no action is applied to it. The record's other fields can still be
 * written, since a write that leaves the encrypted part out keeps it as
 * stored. */
export class RecordPayloadTooNewError extends RecordTooNewError {}

/** The record kept moving under a change for every write the client is
 * allowed. */
export class RecordConflictError extends Error {}

/** A change names an action or a field this build was not written for. It
 * is a defect in the caller, never something a user did. */
export class UnknownRecordChangeError extends Error {}

export function isJsonEqual(left: unknown, right: unknown): boolean {
  if (left === right) return true;
  if (Array.isArray(left) || Array.isArray(right)) {
    return (
      Array.isArray(left) &&
      Array.isArray(right) &&
      left.length === right.length &&
      left.every((item, i) => isJsonEqual(item, right[i]))
    );
  }
  if (
    left === null ||
    right === null ||
    typeof left !== "object" ||
    typeof right !== "object"
  )
    return false;
  const leftObject = left as JsonObject;
  const rightObject = right as JsonObject;
  const leftKeys = Object.keys(leftObject);
  return (
    leftKeys.length === Object.keys(rightObject).length &&
    leftKeys.every(
      (key) =>
        Object.hasOwn(rightObject, key) &&
        isJsonEqual(leftObject[key], rightObject[key]),
    )
  );
}

/** The format an encrypted part is stamped with; one with no stamp is
 * format 1. */
export function payloadFormatOf(secrets: RecordSecrets | null): number {
  const stamped = secrets?.["payload_format"];
  return typeof stamped === "number" && Number.isInteger(stamped) ? stamped : 1;
}

function requiredActionValue(
  action: RecordSecretsActionKind,
  value: unknown,
  name: string,
): unknown {
  if (value === null || value === undefined) {
    throw new RecordChangeError(`${action} needs a value for ${name}`);
  }
  return value;
}

function fillIfLacking(
  payload: Record<string, unknown>,
  name: string,
  value: unknown,
): void {
  const isLacking = payload[name] === null || payload[name] === undefined;
  if (value !== null && value !== undefined && isLacking) payload[name] = value;
}

function setIfGiven(
  payload: Record<string, unknown>,
  name: string,
  value: unknown,
): void {
  if (value !== null && value !== undefined) payload[name] = value;
}

function isJsonObject(value: unknown): value is JsonObject {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** Keep `archivedByRepository` in the payload's archive, each replacing an
 * earlier entry of its repository. */
function archiveBackupCredentials(
  payload: Record<string, unknown>,
  archivedByRepository: Readonly<Record<string, string>>,
): void {
  if (Object.keys(archivedByRepository).length === 0) return;
  const stored = payload[ARCHIVED_BACKUP_CREDENTIALS_KEY];
  payload[ARCHIVED_BACKUP_CREDENTIALS_KEY] = {
    ...(isJsonObject(stored) ? stored : {}),
    ...archivedByRepository,
  };
}

/** Put `resticEnv` in use, archiving the credentials it replaces when they
 * open another repository. Replaced credentials of the same repository are
 * dropped: the new ones hold the same password. */
function setBackupCredentials(
  payload: Record<string, unknown>,
  resticEnv: string,
): void {
  const replaced = payload[BACKUP_CREDENTIALS_KEY];
  if (
    typeof replaced === "string" &&
    repositoryOfEnv(replaced) !== repositoryOfEnv(resticEnv)
  )
    archiveBackupCredentials(payload, {
      [repositoryOfEnv(replaced)]: replaced,
    });
  payload[BACKUP_CREDENTIALS_KEY] = resticEnv;
}

function moveBackupCredentialsToTheArchive(
  payload: Record<string, unknown>,
): void {
  const inUse = payload[BACKUP_CREDENTIALS_KEY];
  if (typeof inUse !== "string") return;
  archiveBackupCredentials(payload, { [repositoryOfEnv(inUse)]: inUse });
  delete payload[BACKUP_CREDENTIALS_KEY];
}

/** Fill the credentials in use, and each archived repository, where the
 * payload holds none for that repository.
 *
 * Credentials whose repository the payload has archived are not put back in
 * use: that repository was taken out of use, and a copy some device still
 * holds must not bring it back. */
function fillBackupCredentials(
  payload: Record<string, unknown>,
  resticEnv: string | null | undefined,
  archivedByRepository: Readonly<Record<string, string>> | null | undefined,
): void {
  const storedArchive = payload[ARCHIVED_BACKUP_CREDENTIALS_KEY];
  const archivedRepositories = new Set(
    isJsonObject(storedArchive) ? Object.keys(storedArchive) : [],
  );
  const inUse = payload[BACKUP_CREDENTIALS_KEY];
  if (
    resticEnv !== null &&
    resticEnv !== undefined &&
    (inUse === null || inUse === undefined) &&
    !archivedRepositories.has(repositoryOfEnv(resticEnv))
  )
    payload[BACKUP_CREDENTIALS_KEY] = resticEnv;
  archiveBackupCredentials(
    payload,
    Object.fromEntries(
      Object.entries(archivedByRepository ?? {}).filter(
        ([repository]) => !archivedRepositories.has(repository),
      ),
    ),
  );
}

/** The encrypted part after `actions`, with every key the actions do not
 * touch kept as stored. The format stamp is raised to what the result holds
 * and never lowered, and is left as stored when the actions changed nothing. */
export function applySecretsActions(
  storedSecrets: RecordSecrets | null,
  actions: readonly RecordSecretsAction[],
): RecordSecrets {
  const stored: RecordSecrets = storedSecrets ?? {};
  const payload: Record<string, unknown> = { ...stored };
  for (const action of actions) {
    switch (action.action) {
      case "SET_BACKUP_CREDENTIALS":
        setBackupCredentials(
          payload,
          requiredActionValue(
            action.action,
            action.restic_env,
            BACKUP_CREDENTIALS_KEY,
          ) as string,
        );
        break;
      case "ARCHIVE_BACKUP_CREDENTIALS":
        moveBackupCredentialsToTheArchive(payload);
        break;
      case "SET_SSH_KEY":
        payload["ssh_private_key"] = requiredActionValue(
          action.action,
          action.ssh_private_key,
          "ssh_private_key",
        );
        setIfGiven(payload, "ssh_known_hosts", action.ssh_known_hosts);
        break;
      case "SET_HOST_ACCESS":
        payload["host_access"] = requiredActionValue(
          action.action,
          action.host_access,
          "host_access",
        );
        setIfGiven(payload, "ssh_private_key", action.ssh_private_key);
        setIfGiven(payload, "ssh_known_hosts", action.ssh_known_hosts);
        break;
      case "SET_DOORWAY_ANSWER_KEY":
        // No action removes the key, so one that carries none, or an empty one, is refused.
        payload[DOORWAY_ANSWER_KEY] = requiredActionValue(
          action.action,
          action.doorway_answer_key === "" ? null : action.doorway_answer_key,
          DOORWAY_ANSWER_KEY,
        );
        break;
      case "FILL_MISSING":
        fillBackupCredentials(
          payload,
          action.restic_env,
          action.restic_env_archived,
        );
        fillIfLacking(payload, "ssh_private_key", action.ssh_private_key);
        fillIfLacking(payload, "ssh_known_hosts", action.ssh_known_hosts);
        fillIfLacking(payload, "host_access", action.host_access);
        break;
      default:
        throw new UnknownRecordChangeError(
          `This build has no rule for the action ${JSON.stringify((action as { action: unknown }).action)} on a record's encrypted part`,
        );
    }
  }
  if (isJsonEqual(payload, stored)) return stored;
  const hasHostAccess =
    payload["host_access"] !== null && payload["host_access"] !== undefined;
  payload["payload_format"] = Math.max(
    payloadFormatOf(stored),
    hasHostAccess ? HOST_ACCESS_PAYLOAD_FORMAT : 1,
  );
  return payload;
}

function namedFieldsOf(fields: RecordFieldsChange | undefined): JsonObject {
  const named: Record<string, unknown> = {};
  for (const [name, value] of Object.entries(fields ?? {})) {
    if (!Object.hasOwn(FIELD_NAMES, name)) {
      throw new UnknownRecordChangeError(
        `A change cannot name the field ${JSON.stringify(name)} of a record`,
      );
    }
    if (value !== undefined) named[name] = value;
  }
  return named;
}

function revisionOf(record: JsonObject): number {
  const revision = Object.hasOwn(record, "revision") ? record["revision"] : 0;
  if (typeof revision !== "number" || !Number.isInteger(revision)) {
    throw new Error(
      `A record's revision is a whole number, got ${JSON.stringify(revision)}`,
    );
  }
  return revision;
}

/** The request that applies `change` to the stored record.
 *
 * `storedRecord` is the record as the connector answered it, or null when
 * the account has none for this workspace. `storedSecrets` is its encrypted
 * part, decrypted, or null when it has none.
 *
 * Throws `RecordTooNewError` for a record whose format is above what this
 * build knows, and `RecordPayloadTooNewError` for a change to an encrypted
 * part whose format is. */
export function planRecordWrite(
  agentId: string,
  storedRecord: JsonObject | null,
  storedSecrets: RecordSecrets | null,
  change: RecordChange,
): RecordWrite {
  const stored: JsonObject = storedRecord ?? {};
  const storedFormat = Object.hasOwn(stored, "record_format")
    ? stored["record_format"]
    : 1;
  if (
    typeof storedFormat === "number" &&
    Number.isInteger(storedFormat) &&
    storedFormat > SUPPORTED_RECORD_FORMAT
  )
    throw new RecordTooNewError();
  const actions = change.secrets ?? [];
  if (
    actions.length > 0 &&
    payloadFormatOf(storedSecrets) > SUPPORTED_PAYLOAD_FORMAT
  )
    throw new RecordPayloadTooNewError();

  const named = namedFieldsOf(change.fields);
  const changed = Object.entries(named).filter(
    ([name, value]) =>
      !Object.hasOwn(stored, name) || !isJsonEqual(stored[name], value),
  );

  const record: Record<string, unknown> = { agent_id: agentId };
  for (const name of REQUIRED_WIRE_FIELDS) {
    if (Object.hasOwn(named, name)) record[name] = named[name];
    else if (Object.hasOwn(stored, name)) record[name] = stored[name];
    else if (Object.hasOwn(VALUE_OF_ABSENT_REQUIRED_FIELD, name))
      record[name] = VALUE_OF_ABSENT_REQUIRED_FIELD[name];
    else
      throw new RecordChangeError(
        `A new record for ${agentId} needs a value for ${name}`,
      );
  }
  for (const [name, value] of changed) record[name] = value;
  if (storedRecord === null) {
    record["revision"] = FIRST_REVISION;
  } else {
    record["revision"] = revisionOf(stored) + 1;
    // A request without the field reads as format 1, which the connector
    // refuses for a record stored at a higher one.
    if (storedFormat !== 1) record["record_format"] = storedFormat;
  }

  const secrets = applySecretsActions(storedSecrets, actions);
  const isSecretsNamed = !isJsonEqual(secrets, storedSecrets ?? {});
  return {
    isNeeded: storedRecord === null || changed.length > 0 || isSecretsNamed,
    record,
    isSecretsNamed,
    secrets: isSecretsNamed ? secrets : null,
  };
}

/** Apply `change` to the stored record, building the write again each time
 * the connector refuses it.
 *
 * `readSecrets` reads the encrypted part of a record the connector answered,
 * and answers null for a record with none. `sendWrite` sends one request.
 *
 * Throws `RecordConflictError` when the record is still moving after
 * `REWRITE_LIMIT` rebuilt writes. */
export async function applyRecordChange<StoredRecord extends JsonObject>(
  agentId: string,
  storedRecord: StoredRecord | null,
  change: RecordChange,
  readSecrets: (
    record: StoredRecord,
  ) => RecordSecrets | null | Promise<RecordSecrets | null>,
  sendWrite: (
    write: RecordWrite,
  ) =>
    RecordWriteAnswer<StoredRecord> | Promise<RecordWriteAnswer<StoredRecord>>,
): Promise<RecordWriteOutcome<StoredRecord>> {
  return writeRebuildingOnRefusal<
    StoredRecord | null,
    RecordWriteOutcome<StoredRecord>
  >(
    storedRecord,
    async (current, refusalCount) => {
      const secrets = current !== null ? await readSecrets(current) : null;
      const write = planRecordWrite(agentId, current, secrets, change);
      if (!write.isNeeded)
        return ended({
          storedRecord: current,
          isStoredRecordAnswered: refusalCount > 0,
          writtenSecrets: null,
          writeCount: 0,
        });
      const answer = await sendWrite(write);
      if (answer.kind !== "STORED") return moved(answer.storedRecord);
      return ended({
        storedRecord: answer.record,
        isStoredRecordAnswered: true,
        writtenSecrets: write.secrets,
        writeCount: 1,
      });
    },
    () => {
      throw new RecordConflictError(
        `The record of ${agentId} kept changing while it was written; the change was not saved`,
      );
    },
  );
}
