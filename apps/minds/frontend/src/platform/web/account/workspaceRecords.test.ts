// The web's record reading and writing over a fake of the connector's record
// routes, which keeps the connector's rules: a write is accepted only at the
// stored revision plus one, a refusal answers the stored record, a field a
// request leaves out keeps its stored value, and no answer carries
// `backup_bucket`.

import { afterEach, describe, expect, it, vi } from "vitest";
import { jsonResponse } from "../../../testing";
import type { Fetcher, JsonObject } from "../../result";
import { UnknownRecordChangeError } from "./recordChanges";
import type { RecordChange, RecordSecretsAction } from "./recordChanges";
import { uncheckedSealingKey } from "../lifecycle/fakes.testing";
import type { SealingKey } from "./dataKey";
import { decryptRecordSecrets, encryptRecordSecrets } from "./recordSecrets";
import { createWebWorkspaceRecords } from "./workspaceRecords";
import type { RecordResult, WebWorkspaceRecords } from "./workspaceRecords";

const WORKSPACE = "agent-0123456789abcdef0123456789abcdef";
const HOST = "host-0123456789abcdef0123456789abcdef";
const DEK = Uint8Array.from({ length: 32 }, (_, i) => i);
const OTHER_DEK = new Uint8Array(32).fill(9);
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

  function put(body: JsonObject): Response {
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
    () => DEK,
    uncheckedSealingKey(() => DEK),
  );
}

function locked(connector: FakeConnector): WebWorkspaceRecords {
  return createWebWorkspaceRecords(
    connector.fetcher,
    () => null,
    uncheckedSealingKey(() => null),
  );
}

/** A tab that holds the key, where the check of it against the account's
 * stored bundle answers `sealingKey`. */
function holdingKeyChecked(
  connector: FakeConnector,
  sealingKey: SealingKey,
): WebWorkspaceRecords {
  return createWebWorkspaceRecords(connector.fetcher, () => DEK, sealingKey);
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

async function secretsStoredAt(connector: FakeConnector): Promise<JsonObject> {
  return decryptRecordSecrets(
    DEK,
    connector.stored()["encrypted_secrets"] as string,
  );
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
        return Promise.resolve({ ok: true, status: 200, body: DEK });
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
