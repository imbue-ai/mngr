// The mirror of a workspace's backup credentials into its record, on the web.
//
// A workspace sets up its own backups and makes its repository's password
// itself, so the workspace holds the credentials that are right, and they
// flow from it to the record and never the other way. Each answer a
// workspace gives of its backup state carries a digest of the credentials it
// uses. The tab takes the same digest of what the record holds, and where the
// two differ it brings the record up to date: it reads the credentials and
// sets them, or archives the record's when the workspace uses none.
//
// The comparison needs an answer the workspace has just given. A workspace
// that is stopped, that cannot be reached, or that is too new for this build
// answers none, and nothing changes in its record.
//
// An account with no master password seals only the encrypted part of an
// Imbue Cloud record. The record of any other workspace takes no credentials
// then, so the workspace is not asked for them: they stay on the desktop that
// runs it.

import {
  backupCredentialsDigest,
  backupCredentialsToMirror,
} from "../../workspace/backups";
import type { BackupState } from "../../workspace/backups";
import type { WorkspaceRoutes } from "../../workspace/routes";
import {
  isRecordPartSealable,
  payloadFormatOf,
  SUPPORTED_PAYLOAD_FORMAT,
  SUPPORTED_RECORD_FORMAT,
} from "./recordChanges";
import type { AccountKeyState } from "./recordChanges";
import { isBareRecord } from "./workspaceRecords";
import type { WebWorkspaceRecords, WorkspaceRecord } from "./workspaceRecords";

const ACTIVE_STATE = "active";
const BACKUP_CREDENTIALS_KEY = "restic_env";

export interface BackupMirrorDeps {
  readonly routes: WorkspaceRoutes;
  readonly records: Pick<
    WebWorkspaceRecords,
    "list" | "secretsOf" | "applyChange"
  >;
  /** The workspace's record as the tab last read the account's records, or
   * null when it has read none of that workspace. */
  readonly recordOf: (workspaceId: string) => WorkspaceRecord | null;
  /** Which of the account's keys the tab holds, which credentials are
   * sealed into a record under: null when it holds none. */
  readonly heldKeyState: () => AccountKeyState | null;
  /** Called after a record was written. */
  readonly onMirrored?: (workspaceId: string) => void;
}

export interface BackupMirror {
  /** A workspace answered its backup state: bring its record up to date
   * with the credentials it says it uses. Resolves when that has ended. */
  workspaceAnswered(workspaceId: string, state: BackupState): Promise<void>;
}

export function createBackupMirror(deps: BackupMirrorDeps): BackupMirror {
  // The digest taken of a workspace's record at a revision, so that an
  // answer that finds neither side moved decrypts nothing.
  const digests = new Map<string, { revision: number; digest: string }>();
  // One at a time for a workspace: the answers of a workspace arrive in
  // order, and the last one stands.
  const underWay = new Map<string, Promise<void>>();

  async function recordDigestOf(
    record: WorkspaceRecord,
  ): Promise<string | null> {
    const kept = digests.get(record.agent_id);
    if (kept?.revision === record.revision) return kept.digest;
    // A record a newer client manages is one this build writes nothing to,
    // so the workspace is not asked for credentials there is nowhere to put.
    if ((record.record_format ?? 1) > SUPPORTED_RECORD_FORMAT) return null;
    const secrets = await deps.records.secretsOf(record);
    // A record this tab cannot open is one it writes no credentials to, and
    // so is one whose encrypted part a newer client wrote.
    if (!secrets.ok) return null;
    if (payloadFormatOf(secrets.value) > SUPPORTED_PAYLOAD_FORMAT) return null;
    const held = secrets.value?.[BACKUP_CREDENTIALS_KEY];
    const digest = await backupCredentialsDigest(
      typeof held === "string" ? held : null,
    );
    digests.set(record.agent_id, { revision: record.revision, digest });
    return digest;
  }

  async function mirror(
    workspaceId: string,
    credentialsDigest: string,
  ): Promise<void> {
    // A record with no encrypted part is read without the key, and the
    // credentials would then be asked for with nowhere to put them.
    const keyState = deps.heldKeyState();
    if (keyState === null) return;
    let record = deps.recordOf(workspaceId);
    if (record === null) {
      const listed = await deps.records.list();
      record = listed.ok
        ? (listed.value.find((each) => each.agent_id === workspaceId) ?? null)
        : null;
    }
    // A workspace under no record of the account's has nothing to mirror
    // into, and a bare record is a desktop's create, which that desktop
    // writes.
    if (
      record === null ||
      record.state !== ACTIVE_STATE ||
      isBareRecord(record)
    )
      return;
    if (!isRecordPartSealable(keyState, record.provider_kind)) return;
    const recordDigest = await recordDigestOf(record);
    if (recordDigest === null) return;
    const action = await backupCredentialsToMirror(
      deps.routes,
      workspaceId,
      credentialsDigest,
      recordDigest,
    );
    if (action === null) return;
    const applied = await deps.records.applyChange(workspaceId, {
      secrets: [action],
    });
    if (!applied.ok) {
      console.warn(
        `The backup credentials of ${workspaceId} could not be mirrored into its record`,
        applied.failure,
      );
      return;
    }
    const writtenSecrets = applied.value.writtenSecrets;
    if (writtenSecrets === null) {
      // Another client made the change first, and what it wrote is read at
      // the workspace's next answer.
      digests.delete(workspaceId);
      return;
    }
    const written = writtenSecrets[BACKUP_CREDENTIALS_KEY];
    digests.set(workspaceId, {
      revision: applied.value.record.revision,
      digest: await backupCredentialsDigest(
        typeof written === "string" ? written : null,
      ),
    });
    if (applied.value.isWritten) deps.onMirrored?.(workspaceId);
  }

  return {
    workspaceAnswered(workspaceId, state) {
      const earlier = underWay.get(workspaceId) ?? Promise.resolve();
      const next = earlier
        .then(() => mirror(workspaceId, state.credentials_digest))
        .catch((thrown: unknown) => {
          console.error(
            `Mirroring the backup credentials of ${workspaceId} stopped on an error`,
            thrown,
          );
        })
        .finally(() => {
          if (underWay.get(workspaceId) === next) underWay.delete(workspaceId);
        });
      underWay.set(workspaceId, next);
      return next;
    },
  };
}
