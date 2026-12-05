// The web's record reading and writing over a fake of the connector's record
// routes, which keeps the connector's rules: a write is accepted only at the
// stored revision plus one, a refusal answers the stored record, a field a
// request leaves out keeps its stored value, and no answer carries
// `backup_bucket` or the key a write named.

import { afterEach, describe, expect, it, vi } from "vitest";
import { jsonResponse } from "../../../testing";
import type { Fetcher, JsonObject } from "../../result";
import { UnknownRecordChangeError } from "./recordChanges";
import type { RecordChange, RecordSecretsAction } from "./recordChanges";
import { OWNER_USER_ID } from "../fakeConnector.testing";
import {
  heldAccountKey,
  uncheckedSealingKey,
} from "../lifecycle/fakes.testing";
import type { SealingKey } from "./dataKey";
import {
  decryptRecordSecrets,
  encryptRecordSecrets,
  recordPartSealedFor,
  withoutSealedFor,
} from "./recordSecrets";
import { keyCheckOf } from "./secretbox";
import { createWebWorkspaceRecords } from "./workspaceRecords";
import type {
  RecordKeyHooks,
  RecordResult,
  WebWorkspaceRecords,
} from "./workspaceRecords";

const WORKSPACE = "agent-0123456789abcdef0123456789abcdef";
const HOST = "host-0123456789abcdef0123456789abcdef";
const DEK = Uint8Array.from({ length: 32 }, (_, i) => i);
const OTHER_DEK = new Uint8Array(32).fill(9);
const DEFAULT_KEY = new Uint8Array(32).fill(5);
const PRIVATE_KEY =
  "-----BEGIN OPENSSH PRIVATE KEY-----\nclient\n-----END OPENSSH PRIVATE KEY-----\n";
const HOST_ACCESS = {
  layout: "imbue_cloud",
  files: { ssh_key: PRIVATE_KEY },
  pins: { known_hosts: "[203.0.113.7]:2222 ssh-ed25519 AAAA\n" },
};

type StoredRecord = Record<string, unknown>;

interface Sent {
  method: string;
  path: string;
  body: JsonObject | null;
}

interface FakeConnector {
  fetcher: Fetcher;
  sent: Sent[];
  /** The writes sent, in order. */
  writes(): Sent[];
  /** The record the connector holds for the workspace, with the fields no
   * answer carries. */
  stored(): StoredRecord;
  /** Have another client write the stored record, at the next revision,
   * just before each of the next `times` writes is looked at. */
  writeFromAnotherClient(
    change: (stored: StoredRecord) => StoredRecord,
    times: number,
  ): void;
  /** Answer the next write with this instead of looking at it. */
  answerNextWriteWith(status: number, body: unknown): void;
  /** Answer every listing with this. */
  answerListingsWith(status: number, body: unknown): void;
}

function wireOf(stored: StoredRecord): StoredRecord {
  const { backup_bucket: _backupBucket, ...wire } = stored;
  if (wire["record_format"] === 1) delete wire["record_format"];
  return wire;
}

function fakeConnector(initial: StoredRecord | null): FakeConnector {
  let stored = initial;
  let otherClientsChange: (stored: StoredRecord) => StoredRecord = (record) =>
    record;
  let otherClientsWritesLeft = 0;
  let nextWriteAnswer: Response | null = null;
  let listingAnswer: (() => Response) | null = null;
  const sent: Sent[] = [];

  function put(sentBody: JsonObject): Response {
    const { sealing_key_check: _namedKey, ...body } = sentBody;
    if (stored !== null && otherClientsWritesLeft > 0) {
      otherClientsWritesLeft -= 1;
      stored = {
        ...otherClientsChange(stored),
        revision: (stored["revision"] as number) + 1,
      };
    }
    if (nextWriteAnswer !== null) {
      const answer = nextWriteAnswer;
      nextWriteAnswer = null;
      return answer;
    }
    if (stored === null) {
      stored = {
        color: null,
        hosting_device_id: null,
        device_label: "",
        restored_from_host_id: null,
        encrypted_secrets: null,
        record_format: 1,
        created_at: "2026-11-25T10:00:00Z",
        updated_at: "2026-11-25T10:00:00Z",
        destroyed_at: null,
        ...body,
      };
      return jsonResponse(wireOf(stored));
    }
    const sentFormat = (body["record_format"] as number | undefined) ?? 1;
    if (sentFormat < (stored["record_format"] as number)) {
      return jsonResponse(
        {
          detail: {
            code: "record_format_too_new",
            message: "This record was written by a newer client",
            stored: wireOf(stored),
          },
        },
        409,
      );
    }
    if (body["revision"] !== (stored["revision"] as number) + 1) {
      return jsonResponse(
        { detail: { message: "revision conflict", stored: wireOf(stored) } },
        409,
      );
    }
    stored = { ...stored, ...body };
    return jsonResponse(wireOf(stored));
  }

  const fetcher: Fetcher = async (path, init) => {
    const method = init?.method ?? "GET";
    const body =
      typeof init?.body === "string"
        ? (JSON.parse(init.body) as JsonObject)
        : null;
    sent.push({ method, path, body });
    if (path === "/sync/records" && method === "GET") {
      if (listingAnswer !== null) return listingAnswer();
      return jsonResponse({
        records: stored === null ? [] : [wireOf(stored)],
        shared_agent_ids: [],
        shared_with_me_matches: null,
      });
    }
    if (
      path === `/sync/records/by-workspace/${WORKSPACE}` &&
      method === "PUT" &&
      body !== null
    )
      return put(body);
    throw new Error(`unexpected request: ${method} ${path}`);
  };

  return {
    fetcher,
    sent,
    writes: () => sent.filter((request) => request.method === "PUT"),
    stored: () => {
      if (stored === null) throw new Error("the connector holds no record");
      return stored;
    },
    writeFromAnotherClient: (change, times) => {
      otherClientsChange = change;
      otherClientsWritesLeft = times;
    },
    answerNextWriteWith: (status, body) => {
      nextWriteAnswer = jsonResponse(body, status);
    },
    answerListingsWith: (status, body) => {
      listingAnswer = () => jsonResponse(body, status);
    },
  };
}

async function storedRecord(
  secrets: JsonObject | null,
  extra: StoredRecord = {},
): Promise<StoredRecord> {
  return {
    host_id: HOST,
    agent_id: WORKSPACE,
    display_name: "notes",
    color: "#3366ff",
    provider_kind: "imbue_cloud_alice-example-com",
    hosting_device_id: null,
    device_label: "laptop",
    state: "active",
    restored_from_host_id: null,
    backup_bucket: "alice/notes",
    encrypted_secrets:
      secrets === null ? null : await encryptRecordSecrets(DEK, secrets),
    revision: 3,
    record_format: 1,
    created_at: "2026-11-01T10:00:00Z",
    updated_at: "2026-11-02T10:00:00Z",
    destroyed_at: null,
    ...extra,
  };
}

function unlocked(connector: FakeConnector): WebWorkspaceRecords {
  return createWebWorkspaceRecords(
    connector.fetcher,
    heldAccountKey(() => DEK, "PROTECTED"),
    uncheckedSealingKey(() => DEK, "PROTECTED"),
  );
}

function locked(connector: FakeConnector): WebWorkspaceRecords {
  return createWebWorkspaceRecords(
    connector.fetcher,
    () => null,
    uncheckedSealingKey(() => null, "PROTECTED"),
  );
}

/** A tab that holds the key, where the check of it against the account's
 * stored bundle answers `sealingKey`. */
function holdingKeyChecked(
  connector: FakeConnector,
  sealingKey: SealingKey,
): WebWorkspaceRecords {
  return createWebWorkspaceRecords(
    connector.fetcher,
    heldAccountKey(() => DEK, "PROTECTED"),
    sealingKey,
  );
}

/** A tab of an account with no master password, which holds its default
 * key. */
function holdingDefaultKey(connector: FakeConnector): WebWorkspaceRecords {
  return createWebWorkspaceRecords(
    connector.fetcher,
    heldAccountKey(() => DEFAULT_KEY, "DEFAULT"),
    uncheckedSealingKey(() => DEFAULT_KEY, "DEFAULT"),
  );
}

/** A tab of an account with a master password, which holds its key. */
function unlockedWith(
  connector: FakeConnector,
  hooks: RecordKeyHooks,
): WebWorkspaceRecords {
  return createWebWorkspaceRecords(
    connector.fetcher,
    heldAccountKey(() => DEK, "PROTECTED"),
    uncheckedSealingKey(() => DEK, "PROTECTED"),
    hooks,
  );
}

function refusalOf(code: string): unknown {
  return { detail: { code, message: `refused: ${code}` } };
}

function valueOf<T>(result: RecordResult<T>): T {
  if (!result.ok)
    throw new Error(`expected a result, got ${JSON.stringify(result.failure)}`);
  return result.value;
}

function failureKindOf<T>(result: RecordResult<T>): string {
  if (result.ok) throw new Error("expected a failure, got a result");
  return result.failure.kind;
}

/** The stored part as it was sealed, the record it names included. */
async function partStoredAt(connector: FakeConnector): Promise<JsonObject> {
  return decryptRecordSecrets(
    DEK,
    connector.stored()["encrypted_secrets"] as string,
  );
}

/** The stored part's own contents, without the record it names. */
async function secretsStoredAt(connector: FakeConnector): Promise<JsonObject> {
  return withoutSealedFor(await partStoredAt(connector));
}

const SET_BACKUP_CREDENTIALS: RecordChange = {
  secrets: [{ action: "SET_BACKUP_CREDENTIALS", restic_env: "export A=1\n" }],
};

afterEach(() => {
  vi.restoreAllMocks();
});

describe("listing the account's records", () => {
  it("answers the records the connector holds", async () => {
    const connector = fakeConnector(await storedRecord(null));

    const records = valueOf(await unlocked(connector).list());

    expect(records.map((record) => record.agent_id)).toEqual([WORKSPACE]);
  });

  it("skips an entry that is no record, and says so", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const connector = fakeConnector(null);
    connector.answerListingsWith(200, {
      records: ["not a record", wireOf(await storedRecord(null))],
    });

    const records = valueOf(await unlocked(connector).list());

    expect(records.map((record) => record.agent_id)).toEqual([WORKSPACE]);
    expect(warn).toHaveBeenCalledOnce();
  });

  it("reports a listing the connector refused, with what it answered", async () => {
    const connector = fakeConnector(null);
    connector.answerListingsWith(401, { detail: "Not signed in" });

    const result = await unlocked(connector).list();

    expect(result).toMatchObject({
      ok: false,
      failure: { kind: "REQUEST_FAILED", outcome: { status: 401 } },
    });
  });

  it("reports an answer with no list in it as a failed request", async () => {
    const connector = fakeConnector(null);
    connector.answerListingsWith(200, { unexpected: true });

    expect(failureKindOf(await unlocked(connector).list())).toBe(
      "REQUEST_FAILED",
    );
  });
});

/** The encrypted part of the one record the connector lists, as `records`
 * reads it. */
async function listedSecrets(records: WebWorkspaceRecords) {
  const [record] = valueOf(await records.list());
  return records.secretsOf(record);
}

describe("reading a record's encrypted part", () => {
  it("answers every field of it, the ones this build does not know included", async () => {
    const secrets = {
      payload_format: 1,
      restic_env: "export A=1\n",
      something_a_later_client_keeps: ["backups"],
    };
    const connector = fakeConnector(await storedRecord(secrets));

    expect(valueOf(await listedSecrets(unlocked(connector)))).toStrictEqual(
      secrets,
    );
  });

  it("answers null for a record with no encrypted part", async () => {
    const connector = fakeConnector(await storedRecord(null));

    expect(valueOf(await listedSecrets(unlocked(connector)))).toBeNull();
  });

  it("says that the tab is locked when it holds no data key", async () => {
    const connector = fakeConnector(await storedRecord({ restic_env: "x" }));

    expect(failureKindOf(await listedSecrets(locked(connector)))).toBe(
      "LOCKED",
    );
  });

  it("says that an encrypted part written under another key cannot be read", async () => {
    const connector = fakeConnector(
      await storedRecord(null, {
        encrypted_secrets: await encryptRecordSecrets(OTHER_DEK, { a: 1 }),
      }),
    );

    expect(failureKindOf(await listedSecrets(unlocked(connector)))).toBe(
      "UNREADABLE_SECRETS",
    );
  });
});

describe("applying a change to a workspace's record", () => {
  it("writes through the route keyed by workspace, with the fields the change names and the four the connector requires", async () => {
    const connector = fakeConnector(await storedRecord(null));

    const applied = valueOf(
      await unlocked(connector).applyChange(WORKSPACE, {
        fields: { display_name: "journal" },
      }),
    );

    expect(connector.writes()).toEqual([
      {
        method: "PUT",
        path: `/sync/records/by-workspace/${WORKSPACE}`,
        body: {
          agent_id: WORKSPACE,
          host_id: HOST,
          display_name: "journal",
          provider_kind: "imbue_cloud_alice-example-com",
          state: "active",
          revision: 4,
        },
      },
    ]);
    expect(applied.isWritten).toBe(true);
    expect(applied.record.display_name).toBe("journal");
    expect(applied.record.revision).toBe(4);
    // What the request left out is what the connector had.
    expect(connector.stored()["color"]).toBe("#3366ff");
    expect(connector.stored()["backup_bucket"]).toBe("alice/notes");
  });

  it("sends the backup location when the change names it", async () => {
    const connector = fakeConnector(await storedRecord(null));

    await unlocked(connector).applyChange(WORKSPACE, {
      fields: { backup_bucket: "alice/journal" },
    });

    expect(connector.writes()[0].body?.["backup_bucket"]).toBe("alice/journal");
    expect(connector.stored()["backup_bucket"]).toBe("alice/journal");
  });

  it("writes a new workspace's first revision with its SSH key encrypted under the data key", async () => {
    const connector = fakeConnector(null);

    const applied = valueOf(
      await unlocked(connector).applyChange(WORKSPACE, {
        fields: { host_id: HOST, display_name: "notes", provider_kind: "p" },
        secrets: [{ action: "SET_SSH_KEY", ssh_private_key: PRIVATE_KEY }],
      }),
    );

    const [write] = connector.writes();
    expect(write.body?.["revision"]).toBe(1);
    expect(write.body?.["state"]).toBe("active");
    expect(await secretsStoredAt(connector)).toStrictEqual({
      payload_format: 1,
      ssh_private_key: PRIVATE_KEY,
    });
    expect(applied.writtenSecrets).toStrictEqual({
      payload_format: 1,
      ssh_private_key: PRIVATE_KEY,
    });
  });

  it("writes nothing when the record already holds what the change asks for", async () => {
    const connector = fakeConnector(
      await storedRecord({ payload_format: 1, restic_env: "export A=1\n" }),
    );

    const applied = valueOf(
      await unlocked(connector).applyChange(WORKSPACE, {
        fields: { display_name: "notes" },
        secrets: SET_BACKUP_CREDENTIALS.secrets,
      }),
    );

    expect(connector.writes()).toEqual([]);
    expect(applied.isWritten).toBe(false);
    expect(applied.record.revision).toBe(3);
  });

  it("keeps every field of the encrypted part that it does not know, and the format it read", async () => {
    const connector = fakeConnector(
      await storedRecord({
        payload_format: 2,
        host_access: HOST_ACCESS,
        from_a_newer_client: { kept: true },
      }),
    );

    await unlocked(connector).applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS);

    expect(await secretsStoredAt(connector)).toStrictEqual({
      payload_format: 2,
      host_access: HOST_ACCESS,
      from_a_newer_client: { kept: true },
      restic_env: "export A=1\n",
    });
  });

  it("writes payload format 2 for the material that reaches a machine a desktop adopted", async () => {
    const connector = fakeConnector(
      await storedRecord({ payload_format: 1, restic_env: "export A=1\n" }),
    );

    await unlocked(connector).applyChange(WORKSPACE, {
      secrets: [{ action: "SET_HOST_ACCESS", host_access: HOST_ACCESS }],
    });

    expect(await secretsStoredAt(connector)).toStrictEqual({
      payload_format: 2,
      restic_env: "export A=1\n",
      host_access: HOST_ACCESS,
    });
  });

  it("builds a refused write again on the record the refusal answered, so both clients' changes stand", async () => {
    const connector = fakeConnector(
      await storedRecord({ payload_format: 1, ssh_private_key: PRIVATE_KEY }),
    );
    // A desktop renames the workspace between this tab's read and its write.
    connector.writeFromAnotherClient(
      (stored) => ({ ...stored, display_name: "renamed on the desktop" }),
      1,
    );

    const applied = valueOf(
      await unlocked(connector).applyChange(WORKSPACE, {
        fields: { color: "#000000" },
        secrets: SET_BACKUP_CREDENTIALS.secrets,
      }),
    );

    expect(connector.writes().map((write) => write.body?.["revision"])).toEqual(
      [4, 5],
    );
    expect(connector.writes()[1].body?.["display_name"]).toBe(
      "renamed on the desktop",
    );
    expect(applied.record.display_name).toBe("renamed on the desktop");
    expect(applied.record.color).toBe("#000000");
    expect(await secretsStoredAt(connector)).toStrictEqual({
      payload_format: 1,
      ssh_private_key: PRIVATE_KEY,
      restic_env: "export A=1\n",
    });
  });

  it("applies its action to the secrets the other client wrote, and never sends its earlier encrypted part again", async () => {
    const connector = fakeConnector(
      await storedRecord({ payload_format: 1, ssh_private_key: PRIVATE_KEY }),
    );
    const desktopsSecrets = await encryptRecordSecrets(DEK, {
      payload_format: 2,
      ssh_private_key: PRIVATE_KEY,
      host_access: HOST_ACCESS,
    });
    connector.writeFromAnotherClient(
      (stored) => ({ ...stored, encrypted_secrets: desktopsSecrets }),
      1,
    );

    await unlocked(connector).applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS);

    expect(await secretsStoredAt(connector)).toStrictEqual({
      payload_format: 2,
      ssh_private_key: PRIVATE_KEY,
      host_access: HOST_ACCESS,
      restic_env: "export A=1\n",
    });
  });

  it("gives up on a record that keeps moving, after the first write and three rebuilt ones", async () => {
    const connector = fakeConnector(await storedRecord(null));
    connector.writeFromAnotherClient((stored) => stored, 4);

    const result = await unlocked(connector).applyChange(WORKSPACE, {
      fields: { display_name: "journal" },
    });

    expect(failureKindOf(result)).toBe("CONFLICT");
    // Each write is built on the revision the last refusal answered.
    expect(connector.writes().map((write) => write.body?.["revision"])).toEqual(
      [4, 5, 6, 7],
    );
    expect(connector.stored()["display_name"]).toBe("notes");
  });

  it("writes nothing to a record whose format is above what this build knows, and says a newer client manages it", async () => {
    const connector = fakeConnector(
      await storedRecord(null, { record_format: 2 }),
    );

    const result = await unlocked(connector).applyChange(WORKSPACE, {
      fields: { display_name: "journal" },
    });

    expect(result).toMatchObject({
      ok: false,
      failure: {
        kind: "RECORD_TOO_NEW",
        message: expect.stringContaining("newer version"),
      },
    });
    expect(connector.writes()).toEqual([]);
  });

  it("reads the connector's own refusal of a record format as the same thing", async () => {
    const connector = fakeConnector(await storedRecord(null));
    connector.answerNextWriteWith(409, {
      detail: { code: "record_format_too_new", message: "update the app" },
    });

    const result = await unlocked(connector).applyChange(WORKSPACE, {
      fields: { display_name: "journal" },
    });

    expect(failureKindOf(result)).toBe("RECORD_TOO_NEW");
    expect(connector.writes()).toHaveLength(1);
  });

  it("applies no action to an encrypted part whose format is above what this build knows", async () => {
    const connector = fakeConnector(
      await storedRecord({ payload_format: 3, restic_env: "theirs" }),
    );

    const result = await unlocked(connector).applyChange(
      WORKSPACE,
      SET_BACKUP_CREDENTIALS,
    );

    expect(failureKindOf(result)).toBe("PAYLOAD_TOO_NEW");
    expect(connector.writes()).toEqual([]);
  });

  it("still renames and destroys such a workspace, without sending the encrypted part", async () => {
    const connector = fakeConnector(
      await storedRecord({ payload_format: 3, restic_env: "theirs" }),
    );
    const encryptedBefore = connector.stored()["encrypted_secrets"];

    const applied = valueOf(
      await unlocked(connector).applyChange(WORKSPACE, {
        fields: { display_name: "journal", state: "destroyed" },
      }),
    );

    expect(applied.record.state).toBe("destroyed");
    expect(connector.writes()[0].body).not.toHaveProperty("encrypted_secrets");
    expect(connector.stored()["encrypted_secrets"]).toBe(encryptedBefore);
  });

  it("writes a change that names only fields from a locked tab", async () => {
    const connector = fakeConnector(await storedRecord({ restic_env: "x" }));

    const applied = valueOf(
      await locked(connector).applyChange(WORKSPACE, {
        fields: { display_name: "journal" },
      }),
    );

    expect(applied.record.display_name).toBe("journal");
  });

  it("applies no action from a locked tab", async () => {
    const connector = fakeConnector(await storedRecord({ restic_env: "x" }));

    const result = await locked(connector).applyChange(
      WORKSPACE,
      SET_BACKUP_CREDENTIALS,
    );

    expect(failureKindOf(result)).toBe("LOCKED");
    expect(connector.writes()).toEqual([]);
  });

  it("seals nothing under a key that is no longer the account's, and says the tab is locked", async () => {
    // The record as a cleared master password leaves it: no encrypted part,
    // so the key the tab still holds has nothing it fails to open.
    const connector = fakeConnector(await storedRecord(null));

    const result = await holdingKeyChecked(connector, () =>
      Promise.resolve({ ok: true, status: 200, body: null }),
    ).applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS);

    expect(failureKindOf(result)).toBe("LOCKED");
    expect(connector.writes()).toEqual([]);
  });

  it("seals nothing when the key could not be checked, and reports the check that failed", async () => {
    const connector = fakeConnector(await storedRecord(null));

    const result = await holdingKeyChecked(connector, () =>
      Promise.resolve({
        ok: false,
        status: 503,
        body: { detail: "down" },
        answeredBy: "upstream",
      }),
    ).applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS);

    expect(result).toMatchObject({
      ok: false,
      failure: { kind: "REQUEST_FAILED", outcome: { status: 503 } },
    });
    expect(connector.writes()).toEqual([]);
  });

  it("checks no key for a change that names only fields", async () => {
    const connector = fakeConnector(await storedRecord({ restic_env: "x" }));
    let checkCount = 0;

    valueOf(
      await holdingKeyChecked(connector, () => {
        checkCount += 1;
        return uncheckedSealingKey(() => DEK, "PROTECTED")();
      }).applyChange(WORKSPACE, { fields: { display_name: "journal" } }),
    );

    expect(checkCount).toBe(0);
    expect(connector.writes()).toHaveLength(1);
  });

  it("applies no action to an encrypted part it cannot read, which a write would replace", async () => {
    const connector = fakeConnector(
      await storedRecord(null, {
        encrypted_secrets: await encryptRecordSecrets(OTHER_DEK, { a: 1 }),
      }),
    );

    const result = await unlocked(connector).applyChange(
      WORKSPACE,
      SET_BACKUP_CREDENTIALS,
    );

    expect(failureKindOf(result)).toBe("UNREADABLE_SECRETS");
    expect(connector.writes()).toEqual([]);
  });

  it("says that a new record with no machine cannot be written", async () => {
    const connector = fakeConnector(null);

    const result = await unlocked(connector).applyChange(WORKSPACE, {
      fields: { display_name: "notes" },
    });

    expect(failureKindOf(result)).toBe("INVALID_CHANGE");
    expect(connector.writes()).toEqual([]);
  });

  it("reports a write the connector refused for another reason, with what it answered", async () => {
    const connector = fakeConnector(await storedRecord(null));
    connector.answerNextWriteWith(403, {
      detail: { code: "quota_exceeded", message: "Too many workspaces" },
    });

    const result = await unlocked(connector).applyChange(WORKSPACE, {
      fields: { display_name: "journal" },
    });

    expect(result).toMatchObject({
      ok: false,
      failure: { kind: "REQUEST_FAILED", outcome: { status: 403 } },
    });
    expect(connector.writes()).toHaveLength(1);
  });

  it("takes no record a newer client manages off the list, and asks the connector nothing", async () => {
    const stored = await storedRecord(null, { record_format: 2 });
    const connector = fakeConnector(stored);

    const result = await unlocked(connector).retire(
      wireOf(stored) as Parameters<WebWorkspaceRecords["retire"]>[0],
    );

    expect(failureKindOf(result)).toBe("RECORD_TOO_NEW");
    expect(connector.sent).toEqual([]);
  });

  it("rejects an action this build has no rule for, as the defect it is", async () => {
    const connector = fakeConnector(await storedRecord(null));
    const action = { action: "DO_SOMETHING_NEWER" } as unknown;

    await expect(
      unlocked(connector).applyChange(WORKSPACE, {
        secrets: [action as RecordSecretsAction],
      }),
    ).rejects.toBeInstanceOf(UnknownRecordChangeError);
    expect(connector.writes()).toEqual([]);
  });
});

describe("the key a write names", () => {
  it("is the check value of the key its encrypted part was sealed under", async () => {
    const connector = fakeConnector(await storedRecord(null));

    valueOf(
      await unlocked(connector).applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS),
    );

    const [write] = connector.writes();
    expect(write.body?.["sealing_key_check"]).toBe(await keyCheckOf(DEK));
    expect(
      await decryptRecordSecrets(
        DEK,
        write.body?.["encrypted_secrets"] as string,
      ),
    ).toMatchObject({ restic_env: "export A=1\n" });
  });

  it("is left out of a write that carries no encrypted part", async () => {
    const connector = fakeConnector(await storedRecord({ restic_env: "x" }));

    valueOf(
      await unlocked(connector).applyChange(WORKSPACE, {
        fields: { display_name: "journal" },
      }),
    );

    const [write] = connector.writes();
    expect(Object.hasOwn(write.body ?? {}, "sealing_key_check")).toBe(false);
    expect(Object.hasOwn(write.body ?? {}, "encrypted_secrets")).toBe(false);
  });

  it("has the tab check its key at once when the connector refuses the write for it, and reports the write as not made", async () => {
    const connector = fakeConnector(await storedRecord(null));
    connector.answerNextWriteWith(409, refusalOf("key_not_current"));
    const events: string[] = [];
    const records = unlockedWith(connector, {
      onKeyNotCurrent: () => {
        events.push(`checked after ${connector.writes().length} write(s)`);
        return Promise.resolve();
      },
    });

    const result = await records.applyChange(WORKSPACE, {
      fields: { display_name: "journal" },
      ...SET_BACKUP_CREDENTIALS,
    });

    expect(failureKindOf(result)).toBe("KEY_NOT_CURRENT");
    expect(events).toEqual(["checked after 1 write(s)"]);
    // Nothing is sent again: neither the part nor the rename landed.
    expect(connector.writes()).toHaveLength(1);
    expect(connector.stored()["display_name"]).toBe("notes");
    expect(connector.stored()["encrypted_secrets"]).toBeNull();
  });
});

describe("a default key a rotation of the connector's secret replaced", () => {
  const ROTATED_DEFAULT_KEY = new Uint8Array(32).fill(6);

  /** A tab of an account with no master password whose default key is
   * `held.key`, which the tab's check of its key after a refusal replaces
   * with `keyAfterCheck`. */
  function tabWhoseCheckFinds(
    connector: FakeConnector,
    keyAfterCheck: Uint8Array,
    onChecked: () => void = () => undefined,
  ): { records: WebWorkspaceRecords; held: { key: Uint8Array } } {
    const held: { key: Uint8Array } = { key: DEFAULT_KEY };
    const records = createWebWorkspaceRecords(
      connector.fetcher,
      heldAccountKey(() => held.key, "DEFAULT"),
      uncheckedSealingKey(() => held.key, "DEFAULT"),
      {
        onKeyNotCurrent: () => {
          held.key = keyAfterCheck;
          onChecked();
          return Promise.resolve();
        },
      },
    );
    return { records, held };
  }

  it("makes a refused change once more, under the default key the tab's check found in its place", async () => {
    const connector = fakeConnector(await storedRecord(null));
    connector.answerNextWriteWith(409, refusalOf("key_not_current"));
    const { records } = tabWhoseCheckFinds(connector, ROTATED_DEFAULT_KEY);

    const applied = valueOf(
      await records.applyChange(WORKSPACE, {
        fields: { display_name: "journal" },
        ...SET_BACKUP_CREDENTIALS,
      }),
    );

    expect(applied.isWritten).toBe(true);
    const [refused, accepted] = connector.writes();
    expect(refused.body?.["sealing_key_check"]).toBe(
      await keyCheckOf(DEFAULT_KEY),
    );
    expect(accepted.body?.["sealing_key_check"]).toBe(
      await keyCheckOf(ROTATED_DEFAULT_KEY),
    );
    expect(connector.stored()["display_name"]).toBe("journal");
    expect(
      await decryptRecordSecrets(
        ROTATED_DEFAULT_KEY,
        connector.stored()["encrypted_secrets"] as string,
      ),
    ).toMatchObject({ restic_env: "export A=1\n" });
  });

  it("is not written under a third time: a change refused again for its key is reported as not made", async () => {
    const connector = fakeConnector(await storedRecord(null));
    connector.answerNextWriteWith(409, refusalOf("key_not_current"));
    const { records } = tabWhoseCheckFinds(connector, ROTATED_DEFAULT_KEY, () =>
      connector.answerNextWriteWith(409, refusalOf("key_not_current")),
    );

    const result = await records.applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS);

    expect(failureKindOf(result)).toBe("KEY_NOT_CURRENT");
    expect(connector.writes()).toHaveLength(2);
    expect(connector.stored()["encrypted_secrets"]).toBeNull();
  });

  it("sends nothing again where the check found the same default key", async () => {
    const connector = fakeConnector(await storedRecord(null));
    connector.answerNextWriteWith(409, refusalOf("key_not_current"));
    const { records } = tabWhoseCheckFinds(connector, DEFAULT_KEY);

    const result = await records.applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS);

    expect(failureKindOf(result)).toBe("KEY_NOT_CURRENT");
    expect(connector.writes()).toHaveLength(1);
  });

  /** A tab that holds the default key from before a rotation, with the
   * count of its reads of the key again, each of which answers
   * `keyReadAgain`. */
  function tabReadingAgain(
    connector: FakeConnector,
    keyReadAgain: Uint8Array | null,
  ): { records: WebWorkspaceRecords; readCount: () => number } {
    let readCount = 0;
    const records = createWebWorkspaceRecords(
      connector.fetcher,
      heldAccountKey(() => DEFAULT_KEY, "DEFAULT"),
      uncheckedSealingKey(() => DEFAULT_KEY, "DEFAULT"),
      {
        defaultKeyReadAgain: () => {
          readCount += 1;
          return Promise.resolve(keyReadAgain);
        },
      },
    );
    return { records, readCount: () => readCount };
  }

  const sealedUnder = async (key: Uint8Array) =>
    fakeConnector(
      await storedRecord(null, {
        encrypted_secrets: await encryptRecordSecrets(key, {
          ssh_private_key: PRIVATE_KEY,
        }),
      }),
    );

  it("is read again for a part the tab's default key does not open, which the connector sealed again under it", async () => {
    const connector = await sealedUnder(ROTATED_DEFAULT_KEY);
    const { records, readCount } = tabReadingAgain(
      connector,
      ROTATED_DEFAULT_KEY,
    );
    const [record] = valueOf(await records.list());

    expect(valueOf(await records.secretsOf(record))).toEqual({
      ssh_private_key: PRIVATE_KEY,
    });
    expect(readCount()).toBe(1);
  });

  it("is not read again while the tab's default key opens the part", async () => {
    const connector = await sealedUnder(DEFAULT_KEY);
    const { records, readCount } = tabReadingAgain(
      connector,
      ROTATED_DEFAULT_KEY,
    );
    const [record] = valueOf(await records.list());

    valueOf(await records.secretsOf(record));

    expect(readCount()).toBe(0);
  });

  it("leaves a part still under the default key from before unreadable, and reads the key again for it only once its record has moved", async () => {
    // The tab holds the new default key, and the connector's sweep has yet
    // to seal the part again.
    const connector = await sealedUnder(OTHER_DEK);
    const { records, readCount } = tabReadingAgain(connector, DEFAULT_KEY);
    const [record] = valueOf(await records.list());

    for (const _attempt of [1, 2, 3])
      expect(failureKindOf(await records.secretsOf(record))).toBe(
        "UNREADABLE_SECRETS",
      );
    expect(readCount()).toBe(1);

    // The sweep seals the part under the key the tab holds, and raises the
    // record's revision.
    const swept = {
      ...record,
      revision: record.revision + 1,
      encrypted_secrets: await encryptRecordSecrets(DEFAULT_KEY, {
        ssh_private_key: PRIVATE_KEY,
      }),
    };
    expect(valueOf(await records.secretsOf(swept))).toEqual({
      ssh_private_key: PRIVATE_KEY,
    });
    expect(readCount()).toBe(1);
  });

  it("reads the key again for a part at each revision it does not open at", async () => {
    const connector = await sealedUnder(OTHER_DEK);
    const { records, readCount } = tabReadingAgain(connector, DEFAULT_KEY);
    const [record] = valueOf(await records.list());

    await records.secretsOf(record);
    await records.secretsOf({ ...record, revision: record.revision + 1 });

    expect(readCount()).toBe(2);
  });

  it("is not counted as read where the read failed, so the next part asks again", async () => {
    const connector = await sealedUnder(ROTATED_DEFAULT_KEY);
    const { records, readCount } = tabReadingAgain(connector, null);
    const [record] = valueOf(await records.list());

    await records.secretsOf(record);
    await records.secretsOf(record);

    expect(readCount()).toBe(2);
  });
});

describe("what an account with no master password seals", () => {
  it("seals the encrypted part of an Imbue Cloud record under its default key", async () => {
    const connector = fakeConnector(await storedRecord(null));

    const applied = valueOf(
      await holdingDefaultKey(connector).applyChange(
        WORKSPACE,
        SET_BACKUP_CREDENTIALS,
      ),
    );

    expect(applied.isEncryptedPartLeftOut).toBe(false);
    const [write] = connector.writes();
    expect(write.body?.["sealing_key_check"]).toBe(
      await keyCheckOf(DEFAULT_KEY),
    );
    expect(
      await decryptRecordSecrets(
        DEFAULT_KEY,
        connector.stored()["encrypted_secrets"] as string,
      ),
    ).toMatchObject({ restic_env: "export A=1\n" });
  });

  it("writes no encrypted part to a record that is not an Imbue Cloud record, and still writes the fields the change names", async () => {
    const connector = fakeConnector(
      await storedRecord(null, { provider_kind: "docker" }),
    );

    const applied = valueOf(
      await holdingDefaultKey(connector).applyChange(WORKSPACE, {
        fields: { display_name: "journal" },
        ...SET_BACKUP_CREDENTIALS,
      }),
    );

    expect(applied).toMatchObject({
      isWritten: true,
      writtenSecrets: null,
      isEncryptedPartLeftOut: true,
    });
    expect(connector.writes()).toHaveLength(1);
    const [write] = connector.writes();
    expect(Object.hasOwn(write.body ?? {}, "encrypted_secrets")).toBe(false);
    expect(connector.stored()["display_name"]).toBe("journal");
    expect(connector.stored()["encrypted_secrets"]).toBeNull();
  });

  it("sends nothing for an action alone on such a record, and says the part was left out", async () => {
    const connector = fakeConnector(
      await storedRecord(null, { provider_kind: "docker" }),
    );

    const applied = valueOf(
      await holdingDefaultKey(connector).applyChange(
        WORKSPACE,
        SET_BACKUP_CREDENTIALS,
      ),
    );

    expect(applied).toMatchObject({
      isWritten: false,
      isEncryptedPartLeftOut: true,
    });
    expect(connector.writes()).toEqual([]);
  });

  it("judges a record by the provider a change moves it to", async () => {
    const connector = fakeConnector(
      await storedRecord(null, { provider_kind: "docker" }),
    );

    const applied = valueOf(
      await holdingDefaultKey(connector).applyChange(WORKSPACE, {
        fields: { provider_kind: "imbue_cloud_alice-example-com" },
        ...SET_BACKUP_CREDENTIALS,
      }),
    );

    expect(applied.isEncryptedPartLeftOut).toBe(false);
    expect(connector.stored()["encrypted_secrets"]).not.toBeNull();
  });

  it("seals any record's part for an account that has a master password", async () => {
    const connector = fakeConnector(
      await storedRecord(null, { provider_kind: "docker" }),
    );

    const applied = valueOf(
      await unlocked(connector).applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS),
    );

    expect(applied.isEncryptedPartLeftOut).toBe(false);
    expect(await secretsStoredAt(connector)).toMatchObject({
      restic_env: "export A=1\n",
    });
  });

  it("sends a write the connector refuses for want of a master password again without the encrypted part, and says the secrets were not stored", async () => {
    const connector = fakeConnector(await storedRecord(null));
    connector.answerNextWriteWith(409, refusalOf("master_password_required"));

    const applied = valueOf(
      await unlocked(connector).applyChange(WORKSPACE, {
        fields: { display_name: "journal" },
        ...SET_BACKUP_CREDENTIALS,
      }),
    );

    expect(applied).toMatchObject({
      isWritten: true,
      writtenSecrets: null,
      isEncryptedPartLeftOut: true,
    });
    const [refused, sentAgain] = connector.writes();
    expect(typeof refused.body?.["encrypted_secrets"]).toBe("string");
    expect(sentAgain.body).toEqual({
      agent_id: WORKSPACE,
      host_id: HOST,
      display_name: "journal",
      provider_kind: "imbue_cloud_alice-example-com",
      state: "active",
      revision: 4,
    });
    expect(connector.stored()["display_name"]).toBe("journal");
    expect(connector.stored()["encrypted_secrets"]).toBeNull();
  });

  it("sends nothing again when the refused write named the encrypted part alone", async () => {
    const connector = fakeConnector(await storedRecord(null));
    connector.answerNextWriteWith(409, refusalOf("master_password_required"));

    const applied = valueOf(
      await unlocked(connector).applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS),
    );

    expect(applied).toMatchObject({
      isWritten: false,
      isEncryptedPartLeftOut: true,
    });
    expect(connector.writes()).toHaveLength(1);
  });
});

describe("a part under the default key, of an account with a master password", () => {
  it("is not read, since the connector derives that key and could have made the part", async () => {
    const connector = fakeConnector(
      await storedRecord(null, {
        encrypted_secrets: await encryptRecordSecrets(DEFAULT_KEY, {
          ssh_private_key: PRIVATE_KEY,
        }),
      }),
    );
    const records = unlocked(connector);
    const [record] = valueOf(await records.list());

    expect(failureKindOf(await records.secretsOf(record))).toBe(
      "UNREADABLE_SECRETS",
    );
    expect(
      failureKindOf(
        await records.applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS),
      ),
    ).toBe("UNREADABLE_SECRETS");
    expect(connector.writes()).toEqual([]);
  });
});

describe("the record a part names itself as sealed for", () => {
  const PROVIDER_KIND = "imbue_cloud_alice-example-com";
  const OTHER_WORKSPACE = "agent-" + "9".repeat(32);

  it("is named by a part the tab writes, and is no part of what the tab reads back", async () => {
    const connector = fakeConnector(await storedRecord(null));
    const records = unlocked(connector);

    valueOf(await records.applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS));

    expect((await partStoredAt(connector))["sealed_for"]).toEqual({
      user_id: OWNER_USER_ID,
      workspace_id: WORKSPACE,
      provider_kind: PROVIDER_KIND,
    });
    const [record] = valueOf(await records.list());
    expect(valueOf(await records.secretsOf(record))).toEqual({
      payload_format: 1,
      restic_env: "export A=1\n",
    });
  });

  it("makes a part the connector answers on another record unreadable, and leaves it as stored", async () => {
    const partOfAnotherRecord = recordPartSealedFor(
      { ssh_private_key: PRIVATE_KEY },
      OWNER_USER_ID,
      OTHER_WORKSPACE,
      PROVIDER_KIND,
    );
    const connector = fakeConnector(await storedRecord(partOfAnotherRecord));
    const records = unlocked(connector);
    const [record] = valueOf(await records.list());

    expect(failureKindOf(await records.secretsOf(record))).toBe(
      "UNREADABLE_SECRETS",
    );
    expect(
      failureKindOf(
        await records.applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS),
      ),
    ).toBe("UNREADABLE_SECRETS");
    expect(connector.writes()).toEqual([]);
  });

  it("keeps the provider a part was first sealed for when the part is written again", async () => {
    const connector = fakeConnector(
      await storedRecord(
        recordPartSealedFor(
          { ssh_private_key: PRIVATE_KEY },
          OWNER_USER_ID,
          WORKSPACE,
          "docker",
        ),
      ),
    );

    valueOf(
      await unlocked(connector).applyChange(WORKSPACE, SET_BACKUP_CREDENTIALS),
    );

    expect((await partStoredAt(connector))["sealed_for"]).toEqual({
      user_id: OWNER_USER_ID,
      workspace_id: WORKSPACE,
      provider_kind: "docker",
    });
  });
});

describe("with no master password, a record that is not an Imbue Cloud record", () => {
  it("has no part read: the tab's key is one the connector derives, and no client seals such a part", async () => {
    const connector = fakeConnector(
      await storedRecord(null, {
        provider_kind: "docker",
        encrypted_secrets: await encryptRecordSecrets(DEFAULT_KEY, {
          restic_env: "export FROM_THE_CONNECTOR=1\n",
        }),
      }),
    );
    const records = holdingDefaultKey(connector);
    const [record] = valueOf(await records.list());

    expect(valueOf(await records.secretsOf(record))).toBeNull();
  });
});
