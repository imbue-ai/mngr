// The mirror of a workspace's backup credentials into its record, over the
// fake connector's records and a workspace that serves the backup routes.

import { createHash } from "node:crypto";
import { describe, expect, it } from "vitest";
import { forwardedResponse } from "../../../testing";
import {
  backupState,
  FakeBackupWorkspace,
  GET_CREDENTIALS,
} from "../../workspace/backups.testing";
import type { BackupState } from "../../workspace/backups";
import {
  FakeClock,
  FakeConnector,
  storedBundleOf,
} from "../fakeConnector.testing";
import {
  DATA_KEY,
  heldAccountKey,
  uncheckedSealingKey,
} from "../lifecycle/fakes.testing";
import { createBackupMirror } from "./backupMirror";
import type { AccountKeyState } from "./recordChanges";
import {
  decryptRecordSecrets,
  encryptRecordSecrets,
  withoutSealedFor,
} from "./recordSecrets";
import { createWebWorkspaceRecords } from "./workspaceRecords";
import type { WorkspaceRecord } from "./workspaceRecords";

const FIRST_ENV =
  "RESTIC_REPOSITORY=rest:https://backups.example.com/u/first/\nRESTIC_PASSWORD=one\n";
const SECOND_ENV =
  "RESTIC_REPOSITORY=rest:https://backups.example.com/u/second/\nRESTIC_PASSWORD=two\n";
const KEY =
  "-----BEGIN OPENSSH PRIVATE KEY-----\nk\n-----END OPENSSH PRIVATE KEY-----\n";

function digestOf(envText: string): string {
  return createHash("sha256").update(envText).digest("hex");
}

/** What a workspace answers of its backups when it uses `envText`. */
function stateUsing(envText: string | null): BackupState {
  return backupState({
    credentials_digest: envText === null ? "" : digestOf(envText),
    is_configured: envText !== null,
  });
}

/** One workspace on Imbue Cloud, its record, and a tab's mirror. The
 * account's key is `DATA_KEY`: the key of its bundle when it has a master
 * password (`PROTECTED`), and its default key when it has none. */
async function world(
  dataKey: () => Uint8Array | null = () => DATA_KEY,
  keyState: AccountKeyState = "PROTECTED",
) {
  const connector = new FakeConnector(new FakeClock());
  if (keyState === "PROTECTED") connector.keyBundle = storedBundleOf(DATA_KEY);
  else connector.defaultKey = DATA_KEY;
  const workspace = new FakeBackupWorkspace();
  const records = createWebWorkspaceRecords(
    connector.fetcher,
    heldAccountKey(dataKey, keyState),
    uncheckedSealingKey(dataKey, keyState),
  );
  const unlocked = createWebWorkspaceRecords(
    connector.fetcher,
    heldAccountKey(() => DATA_KEY, keyState),
    uncheckedSealingKey(() => DATA_KEY, keyState),
  );
  const id = connector.addMachine("garden").agent_id;
  // The record as a web create leaves it: the key, and no backup credentials.
  await unlocked.applyChange(id, {
    fields: { device_label: "web" },
    secrets: [{ action: "SET_SSH_KEY", ssh_private_key: KEY }],
  });
  let decryptCount = 0;
  const mirrored: string[] = [];
  const mirror = createBackupMirror({
    routes: workspace.routes,
    records: {
      ...records,
      secretsOf(record) {
        decryptCount += 1;
        return records.secretsOf(record);
      },
    },
    recordOf: (workspaceId) =>
      (connector.records.get(workspaceId) as WorkspaceRecord | undefined) ??
      null,
    heldKeyState: () => (dataKey() === null ? null : keyState),
    onMirrored: (workspaceId) => mirrored.push(workspaceId),
  });
  const answerCredentials = (envText: string): void =>
    workspace.answer(
      GET_CREDENTIALS,
      forwardedResponse({ env_text: envText, digest: digestOf(envText) }),
    );
  return {
    connector,
    workspace,
    mirror,
    id,
    mirrored,
    answerCredentials,
    decryptCount: () => decryptCount,
    revision: () => connector.records.get(id)?.["revision"] as number,
    /** The record's part as stored: its own contents, without the record
     * it names. */
    secrets: async () =>
      withoutSealedFor(
        await decryptRecordSecrets(
          DATA_KEY,
          connector.records.get(id)?.["encrypted_secrets"] as string,
        ),
      ),
    /** Have the record hold `envText` as the credentials in use. */
    holding: async (envText: string) => {
      await unlocked.applyChange(id, {
        secrets: [{ action: "SET_BACKUP_CREDENTIALS", restic_env: envText }],
      });
    },
  };
}

describe("the mirror of a workspace's backup credentials", () => {
  it("reads the credentials and sets them in the record when the workspace's digest differs from the record's", async () => {
    const { mirror, id, answerCredentials, secrets, workspace, mirrored } =
      await world();
    answerCredentials(FIRST_ENV);

    await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));

    expect(await secrets()).toEqual({
      payload_format: 1,
      ssh_private_key: KEY,
      restic_env: FIRST_ENV,
    });
    expect(workspace.lines).toEqual([GET_CREDENTIALS]);
    expect(mirrored).toEqual([id]);
  });

  it("reads no credentials and writes nothing when the digests match, and decrypts nothing at a revision it has seen", async () => {
    const { mirror, id, holding, workspace, revision, decryptCount, mirrored } =
      await world();
    await holding(FIRST_ENV);
    const before = revision();

    await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));
    const decryptedOnce = decryptCount();
    await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));

    expect(workspace.lines).toEqual([]);
    expect(revision()).toBe(before);
    expect(decryptedOnce).toBe(1);
    expect(decryptCount()).toBe(1);
    expect(mirrored).toEqual([]);
  });

  it("archives the credentials it replaces under their repository when the workspace moved to another", async () => {
    const { mirror, id, holding, answerCredentials, secrets } = await world();
    await holding(FIRST_ENV);
    answerCredentials(SECOND_ENV);

    await mirror.workspaceAnswered(id, stateUsing(SECOND_ENV));

    expect(await secrets()).toMatchObject({
      restic_env: SECOND_ENV,
      restic_env_archived: {
        "rest:https://backups.example.com/u/first": FIRST_ENV,
      },
    });
  });

  it("archives the record's credentials when the workspace uses none, and asks the workspace for nothing more", async () => {
    const { mirror, id, holding, secrets, workspace } = await world();
    await holding(FIRST_ENV);

    await mirror.workspaceAnswered(id, stateUsing(null));

    expect(await secrets()).toEqual({
      payload_format: 1,
      ssh_private_key: KEY,
      restic_env_archived: {
        "rest:https://backups.example.com/u/first": FIRST_ENV,
      },
    });
    expect(workspace.lines).toEqual([]);
  });

  it("takes a workspace's answers one at a time, so the last one stands", async () => {
    const { mirror, id, answerCredentials, secrets } = await world();
    answerCredentials(FIRST_ENV);

    const first = mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));
    const second = mirror.workspaceAnswered(id, stateUsing(null));
    await Promise.all([first, second]);

    expect(await secrets()).toEqual({
      payload_format: 1,
      ssh_private_key: KEY,
      restic_env_archived: {
        "rest:https://backups.example.com/u/first": FIRST_ENV,
      },
    });
  });

  it("writes nothing when the workspace uses none and the record holds none", async () => {
    const { mirror, id, revision } = await world();
    const before = revision();

    await mirror.workspaceAnswered(id, stateUsing(null));

    expect(revision()).toBe(before);
  });

  it("follows the record after its own write without decrypting it again, and mirrors the next change", async () => {
    const { mirror, id, answerCredentials, secrets, decryptCount } =
      await world();
    answerCredentials(FIRST_ENV);
    await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));
    const decrypted = decryptCount();

    await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));
    expect(decryptCount()).toBe(decrypted);

    await mirror.workspaceAnswered(id, stateUsing(null));
    expect((await secrets())["restic_env"]).toBeUndefined();
  });

  it("writes nothing when the credentials cannot be read from the workspace, and keeps the ones the record holds", async () => {
    const { mirror, id, workspace, answerCredentials, secrets, revision } =
      await world();
    answerCredentials(FIRST_ENV);
    await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));
    const before = revision();
    const held = await secrets();
    workspace.answer(GET_CREDENTIALS, "UNANSWERED");

    await mirror.workspaceAnswered(id, stateUsing(SECOND_ENV));

    expect(revision()).toBe(before);
    expect(await secrets()).toEqual(held);
    expect(held["restic_env"]).toBe(FIRST_ENV);
  });

  it("writes nothing to a bare record, which is a desktop's create, or to a destroyed one", async () => {
    const { connector, mirror, answerCredentials } = await world();
    answerCredentials(FIRST_ENV);
    const bare = connector.addMachine("desktop-made").agent_id;
    const gone = connector.addMachine("gone").agent_id;
    connector.writeRecord(gone, { state: "destroyed", device_label: "web" });

    await mirror.workspaceAnswered(bare, stateUsing(FIRST_ENV));
    await mirror.workspaceAnswered(gone, stateUsing(FIRST_ENV));

    expect(connector.records.get(bare)?.["revision"]).toBe(1);
    expect(connector.records.get(gone)?.["revision"]).toBe(2);
    expect(
      connector
        .lines()
        .filter(
          (line) =>
            line === `PUT /sync/records/by-workspace/${bare}` ||
            line === `PUT /sync/records/by-workspace/${gone}`,
        ),
    ).toEqual([]);
  });

  it("writes nothing from a tab that does not hold the account's data key", async () => {
    const { mirror, id, answerCredentials, revision, workspace } = await world(
      () => null,
    );
    answerCredentials(FIRST_ENV);
    const before = revision();

    await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));

    expect(revision()).toBe(before);
    expect(workspace.lines).toEqual([]);
  });

  it("asks the workspace for no credentials from a locked tab when the record has no encrypted part, and sets them from an unlocked one", async () => {
    const locked = await world(() => null);
    const unlocked = await world();

    for (const { connector, id, answerCredentials } of [locked, unlocked]) {
      // A record whose secrets were cleared: it opens without the key.
      connector.writeRecord(id, { encrypted_secrets: null });
      answerCredentials(FIRST_ENV);
    }
    const before = locked.revision();
    const requestsBefore = locked.connector.lines().length;

    await locked.mirror.workspaceAnswered(locked.id, stateUsing(FIRST_ENV));
    await unlocked.mirror.workspaceAnswered(unlocked.id, stateUsing(FIRST_ENV));

    expect(locked.workspace.lines).toEqual([]);
    expect(locked.connector.lines()).toHaveLength(requestsBefore);
    expect(locked.revision()).toBe(before);
    expect(unlocked.workspace.lines).toEqual([GET_CREDENTIALS]);
    expect(await unlocked.secrets()).toEqual({
      payload_format: 1,
      restic_env: FIRST_ENV,
    });
  });

  it("asks a workspace that is not on Imbue Cloud for no credentials while the account has no master password, and opens and writes nothing", async () => {
    const {
      connector,
      mirror,
      id,
      answerCredentials,
      revision,
      workspace,
      decryptCount,
      mirrored,
    } = await world(() => DATA_KEY, "DEFAULT");
    // A workspace a desktop runs itself and gave web access.
    connector.writeRecord(id, { provider_kind: "docker" });
    answerCredentials(FIRST_ENV);
    const before = revision();
    const requestsBefore = connector.lines().length;

    await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));

    // The credentials stay on the desktop that runs the workspace.
    expect(workspace.lines).toEqual([]);
    expect(decryptCount()).toBe(0);
    expect(connector.lines()).toHaveLength(requestsBefore);
    expect(revision()).toBe(before);
    expect(mirrored).toEqual([]);
  });

  it("mirrors an Imbue Cloud workspace's credentials under the default key of an account with no master password", async () => {
    const { connector, mirror, id, answerCredentials, secrets, workspace } =
      await world(() => DATA_KEY, "DEFAULT");
    answerCredentials(FIRST_ENV);

    await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));

    expect(workspace.lines).toEqual([GET_CREDENTIALS]);
    expect(await secrets()).toMatchObject({ restic_env: FIRST_ENV });
    expect(connector.keyBundle).toBeNull();
  });

  it("mirrors the credentials of a workspace that is not on Imbue Cloud once the account has a master password", async () => {
    const { connector, mirror, id, answerCredentials, secrets, workspace } =
      await world();
    connector.writeRecord(id, { provider_kind: "docker" });
    answerCredentials(FIRST_ENV);

    await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));

    expect(workspace.lines).toEqual([GET_CREDENTIALS]);
    expect(await secrets()).toMatchObject({ restic_env: FIRST_ENV });
  });

  it("asks the workspace for no credentials when a newer client manages the record or wrote its encrypted part", async () => {
    const newerRecord = await world();
    newerRecord.connector.writeRecord(newerRecord.id, { record_format: 2 });
    const newerPayload = await world();
    newerPayload.connector.writeRecord(newerPayload.id, {
      encrypted_secrets: await encryptRecordSecrets(DATA_KEY, {
        payload_format: 3,
        ssh_private_key: KEY,
      }),
    });

    for (const { mirror, id, answerCredentials, revision, workspace } of [
      newerRecord,
      newerPayload,
    ]) {
      answerCredentials(FIRST_ENV);
      const before = revision();

      await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));

      // The credentials are a secret, and there is nowhere to put them.
      expect(workspace.lines).toEqual([]);
      expect(revision()).toBe(before);
    }
  });

  it("writes nothing more when another client has already set the same credentials", async () => {
    const { connector, mirror, id, holding, answerCredentials, revision } =
      await world();
    answerCredentials(FIRST_ENV);
    // What this tab last listed is from before the other client's write.
    const stale = { ...connector.records.get(id) };
    await holding(FIRST_ENV);
    const afterOther = revision();
    const staleMirror = createBackupMirror({
      routes: new FakeBackupWorkspaceWith(FIRST_ENV).routes,
      records: createWebWorkspaceRecords(
        connector.fetcher,
        heldAccountKey(() => DATA_KEY, "PROTECTED"),
        uncheckedSealingKey(() => DATA_KEY, "PROTECTED"),
      ),
      recordOf: () => stale as unknown as WorkspaceRecord,
      heldKeyState: () => "PROTECTED",
    });

    await staleMirror.workspaceAnswered(id, stateUsing(FIRST_ENV));
    await mirror.workspaceAnswered(id, stateUsing(FIRST_ENV));

    expect(revision()).toBe(afterOther);
  });
});

/** A workspace that answers `envText` as the credentials it uses. */
class FakeBackupWorkspaceWith extends FakeBackupWorkspace {
  constructor(envText: string) {
    super();
    this.answer(
      GET_CREDENTIALS,
      forwardedResponse({ env_text: envText, digest: digestOf(envText) }),
    );
  }
}
