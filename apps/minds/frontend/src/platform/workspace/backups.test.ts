import { describe, expect, it } from "vitest";
import { forwardedResponse } from "../../testing";
import { createConnectorApi } from "../connector/api";
import { createBackupRepositories } from "../connector/backupRepositories";
import type {
  BackupRepositoryCredentials,
  BackupRoomFreed,
} from "../connector/backupRepositories";
import type { ClientResult } from "../result";
import {
  BACKUP_LEASE_POLL_INTERVAL_MS,
  BACKUP_LEASE_WAIT_MAX_MS,
  backupCredentialsDigest,
  backupCredentialsToMirror,
  oneSupplyAtATime,
  readBackupState,
  supplyBackupStorage,
  turnBackupsOff,
  turnBackupsOn,
  useOwnBackupStorage,
  writeBackupDestination,
  writeBackupVerification,
} from "./backups";
import type { BackupStorageDeps, BackupStorageSupply } from "./backups";
import {
  FakeBackupWorkspace,
  FakeRepositories,
  GET_BACKUPS,
  GET_CREDENTIALS,
  NO_ROOM_REFUSAL,
  PUT_DESTINATION,
  PUT_VERIFICATION,
  awaitingStorageState,
  backupState,
  leaseHeldRefusal,
} from "./backups.testing";
import type { BackupChangeEnd } from "./backupService";
import { NEWER_WORKSPACE_SENTENCE } from "./routes";

const WORKSPACE_ID = "agent-0123456789abcdef0123456789abcdef";
const STORE_URL = `rest:https://backups.example.com/user/${WORKSPACE_ID}/`;
const RESTORE_LEASE = {
  holder: "restore",
  taken_at: 1_800_000_000,
  expires_at: 1_800_000_600,
};
const ENV_TEXT = `RESTIC_REPOSITORY=${STORE_URL}\nRESTIC_PASSWORD=made-in-the-workspace\n`;

const INITIALIZING = backupState({
  is_configured: false,
  credentials_digest: "",
  setup: { state: "INITIALIZING", finished_at: null },
});

/** What the connector answers a create once the plan has room. */
const ISSUED_AFTER_ROOM: ClientResult<BackupRepositoryCredentials> = {
  ok: true,
  status: 200,
  body: {
    workspace_id: WORKSPACE_ID,
    repository_url: STORE_URL,
    rest_username: WORKSPACE_ID,
    rest_password: "token-after-room",
  },
};
const ROOM_FREED: ClientResult<BackupRoomFreed> = {
  ok: true,
  status: 200,
  body: { is_freed: true },
};

function tooNewStatus(): Response {
  return forwardedResponse({ schema: 1, operations: [], compatibility: 2 });
}

function olderTemplateStatus(): Response {
  return forwardedResponse({ schema: 1, operations: ["sharing.read"] });
}

interface Scene {
  workspace: FakeBackupWorkspace;
  repositories: FakeRepositories;
  /** The delay of each wait the method armed, each of which ended at once. */
  waits: number[];
  deps: BackupStorageDeps;
  supply: (workspaceId: string) => Promise<BackupStorageSupply>;
}

function scene(): Scene {
  const workspace = new FakeBackupWorkspace();
  const repositories = new FakeRepositories();
  const waits: number[] = [];
  const deps: BackupStorageDeps = {
    routes: workspace.routes,
    repositories,
    schedule: (callback, delayMs) => {
      waits.push(delayMs);
      callback();
    },
  };
  return {
    workspace,
    repositories,
    waits,
    deps,
    supply: (workspaceId) => supplyBackupStorage(deps, workspaceId),
  };
}

function failureOf(result: ClientResult<BackupChangeEnd>): {
  error: string;
  reason: string | null;
} {
  if (!result.ok || result.body.outcome !== "failed")
    throw new Error(`not a failed end: ${JSON.stringify(result)}`);
  return { error: result.body.error, reason: result.body.reason };
}

function refusalOf(result: ClientResult<unknown>): Record<string, unknown> {
  if (result.ok) throw new Error("not a refusal");
  return result.body as Record<string, unknown>;
}

describe("readBackupState", () => {
  it("answers everything the workspace says of its backups", async () => {
    const { workspace } = scene();
    const state = backupState({ lease: RESTORE_LEASE });
    workspace.answerStates(GET_BACKUPS, state);

    expect(await readBackupState(workspace.routes, WORKSPACE_ID)).toEqual({
      reach: "SERVED",
      state,
    });
    expect(workspace.lines).toEqual([GET_BACKUPS]);
  });

  it("drops a member a later template added", async () => {
    const { workspace } = scene();
    workspace.answer(
      GET_BACKUPS,
      forwardedResponse({ ...backupState(), snapshots_count: 12 }),
    );

    expect(await readBackupState(workspace.routes, WORKSPACE_ID)).toEqual({
      reach: "SERVED",
      state: backupState(),
    });
  });

  it.each([
    ["a destination it does not know", { ...backupState(), destination: "TAPE" }],
    [
      "a setup in a state it does not know",
      { ...backupState(), setup: { ...backupState().setup, state: "PAUSED" } },
    ],
    ["no lease member", { ...backupState(), lease: undefined }],
    ["a lease with no holder", { ...backupState(), lease: { taken_at: 1 } }],
  ])("reads an answer that holds %s as a failure", async (_name, answer) => {
    const { workspace } = scene();
    workspace.answer(GET_BACKUPS, forwardedResponse(answer));

    expect(await readBackupState(workspace.routes, WORKSPACE_ID)).toEqual({
      reach: "FAILED",
      detail: "the workspace answered with something this app cannot read",
    });
  });

  it("asks a workspace on a template from before the route nothing", async () => {
    const { workspace } = scene();
    workspace.status = olderTemplateStatus;

    expect(await readBackupState(workspace.routes, WORKSPACE_ID)).toEqual({
      reach: "NOT_SERVED",
      detail: "the workspace has no such route",
    });
    expect(workspace.lines).toEqual([]);
  });

  it("refuses a workspace that is too new, and says why one was not reached", async () => {
    const { workspace } = scene();
    workspace.status = tooNewStatus;
    expect(await readBackupState(workspace.routes, WORKSPACE_ID)).toEqual({
      reach: "NEWER_WORKSPACE",
      detail: NEWER_WORKSPACE_SENTENCE,
    });

    const unreached = scene().workspace;
    unreached.answer(GET_BACKUPS, "UNANSWERED");
    expect(await readBackupState(unreached.routes, WORKSPACE_ID)).toEqual({
      reach: "NOT_REACHED",
      detail: "Failed to fetch",
    });
  });
});

describe("writeBackupDestination", () => {
  it("names Imbue Cloud with the storage the connector issued", async () => {
    const { workspace } = scene();
    workspace.answer(PUT_DESTINATION, forwardedResponse(INITIALIZING, 202));

    const written = await writeBackupDestination(
      workspace.routes,
      WORKSPACE_ID,
      {
        kind: "IMBUE_CLOUD",
        storage: {
          repository_url: STORE_URL,
          rest_username: WORKSPACE_ID,
          rest_password: "token-1",
        },
      },
    );

    expect(written).toEqual({
      outcome: "TAKEN",
      state: INITIALIZING,
      isSetupBegun: true,
    });
    expect(workspace.bodiesOf(PUT_DESTINATION)).toEqual([
      {
        destination: "IMBUE_CLOUD",
        imbue_cloud_storage: {
          repository_url: STORE_URL,
          rest_username: WORKSPACE_ID,
          rest_password: "token-1",
        },
      },
    ]);
  });

  it("names a destination with no storage by its name alone", async () => {
    const { workspace } = scene();
    workspace.answerStates(PUT_DESTINATION, backupState());

    for (const kind of ["IMBUE_CLOUD", "OWN_STORAGE", "NONE"] as const)
      await writeBackupDestination(workspace.routes, WORKSPACE_ID, { kind });

    expect(workspace.bodiesOf(PUT_DESTINATION)).toEqual([
      { destination: "IMBUE_CLOUD" },
      { destination: "OWN_STORAGE" },
      { destination: "NONE" },
    ]);
  });

  it("reads a 200 as a request that left the workspace nothing to do", async () => {
    const { workspace } = scene();
    workspace.answerStates(PUT_DESTINATION, backupState());

    expect(
      await writeBackupDestination(workspace.routes, WORKSPACE_ID, {
        kind: "IMBUE_CLOUD",
      }),
    ).toEqual({ outcome: "TAKEN", state: backupState(), isSetupBegun: false });
  });

  it("names the holder of the backup lease that refused it", async () => {
    const { workspace } = scene();
    workspace.answer(PUT_DESTINATION, leaseHeldRefusal(RESTORE_LEASE));

    expect(
      await writeBackupDestination(workspace.routes, WORKSPACE_ID, {
        kind: "NONE",
      }),
    ).toEqual({
      outcome: "LEASE_HELD",
      lease: RESTORE_LEASE,
      detail: "The backup lease is held by restore.",
    });
  });

  it("answers the route's own refusal with its code and its words", async () => {
    const { workspace } = scene();
    workspace.answer(
      PUT_DESTINATION,
      forwardedResponse(
        {
          detail: "RESTIC_PASSWORD must not be among the storage's variables.",
          code: "INVALID_DESTINATION",
        },
        400,
      ),
    );

    expect(
      await writeBackupDestination(workspace.routes, WORKSPACE_ID, {
        kind: "OWN_STORAGE",
      }),
    ).toEqual({
      outcome: "REFUSED",
      code: "INVALID_DESTINATION",
      detail: "RESTIC_PASSWORD must not be among the storage's variables.",
    });
  });
});

describe("supplyBackupStorage", () => {
  it("reads the state again, asks the connector, and hands the workspace what it answered", async () => {
    const { workspace, repositories, supply } = scene();
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    workspace.answer(PUT_DESTINATION, forwardedResponse(INITIALIZING, 202));

    expect(await supply(WORKSPACE_ID)).toEqual({
      outcome: "SUPPLIED",
      state: INITIALIZING,
    });
    expect(workspace.lines).toEqual([GET_BACKUPS, PUT_DESTINATION]);
    expect(repositories.createdFor).toEqual([WORKSPACE_ID]);
    expect(workspace.bodiesOf(PUT_DESTINATION)).toEqual([
      {
        destination: "IMBUE_CLOUD",
        imbue_cloud_storage: {
          repository_url: STORE_URL,
          rest_username: WORKSPACE_ID,
          rest_password: "token-1",
        },
      },
    ]);
  });

  it.each([
    ["holds storage that works", backupState()],
    ["is setting itself up", INITIALIZING],
    [
      "failed its last attempt at a setup, which it tries again itself",
      backupState({
        setup: {
          state: "FAILED",
          detail: "restic init failed (exit 1): permission denied",
          retry_at: 1_800_000_120,
        },
      }),
    ],
    ["has its backups turned off", backupState({ destination: "NONE" })],
    [
      "awaits storage of the user's own",
      { ...awaitingStorageState(), destination: "OWN_STORAGE" as const },
    ],
  ])(
    "asks the connector for nothing for a workspace that %s",
    async (_name, state) => {
      const { workspace, repositories, supply } = scene();
      workspace.answerStates(GET_BACKUPS, state);

      expect(await supply(WORKSPACE_ID)).toEqual({
        outcome: "NOT_AWAITING",
        state,
      });
      expect(repositories.createdFor).toEqual([]);
      expect(workspace.lines).toEqual([GET_BACKUPS]);
    },
  );

  it("frees room once when the plan is full, and asks again", async () => {
    const { workspace, repositories, supply } = scene();
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    workspace.answer(PUT_DESTINATION, forwardedResponse(INITIALIZING, 202));
    repositories.creates = [NO_ROOM_REFUSAL, ISSUED_AFTER_ROOM];
    repositories.roomFreed = [ROOM_FREED];

    expect((await supply(WORKSPACE_ID)).outcome).toBe("SUPPLIED");
    expect(repositories.createdFor).toEqual([WORKSPACE_ID, WORKSPACE_ID]);
    expect(repositories.freeRoomCount).toBe(1);
    // Freeing room takes long, so the workspace is looked at again before
    // it is handed the storage.
    expect(workspace.lines).toEqual([GET_BACKUPS, GET_BACKUPS, PUT_DESTINATION]);
    expect(workspace.bodiesOf(PUT_DESTINATION)).toMatchObject([
      { imbue_cloud_storage: { rest_password: "token-after-room" } },
    ]);
  });

  it.each([
    ["turned off", backupState({ destination: "NONE" })],
    [
      "sent to storage of the user's own",
      backupState({ destination: "OWN_STORAGE" }),
    ],
  ])(
    "hands nothing to a workspace whose backups were %s while room was freed",
    async (_name, since) => {
      const { workspace, repositories, supply } = scene();
      workspace.answerStates(GET_BACKUPS, awaitingStorageState(), since);
      repositories.creates = [NO_ROOM_REFUSAL, ISSUED_AFTER_ROOM];
      repositories.roomFreed = [ROOM_FREED];

      expect(await supply(WORKSPACE_ID)).toEqual({
        outcome: "NOT_AWAITING",
        state: since,
      });
      expect(workspace.lines).toEqual([GET_BACKUPS, GET_BACKUPS]);
    },
  );

  it("hands over the storage it freed room for when the workspace does not answer the second read", async () => {
    const { workspace, repositories, supply } = scene();
    workspace.answer(
      GET_BACKUPS,
      forwardedResponse(awaitingStorageState()),
      "UNANSWERED",
    );
    workspace.answer(PUT_DESTINATION, forwardedResponse(INITIALIZING, 202));
    repositories.creates = [NO_ROOM_REFUSAL, ISSUED_AFTER_ROOM];
    repositories.roomFreed = [ROOM_FREED];

    expect((await supply(WORKSPACE_ID)).outcome).toBe("SUPPLIED");
    expect(workspace.bodiesOf(PUT_DESTINATION)).toHaveLength(1);
  });

  it("gives up on a plan that stays full however many backups are deleted, having asked again after the last deletion", async () => {
    const { workspace, repositories, supply } = scene();
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    repositories.creates = [NO_ROOM_REFUSAL];
    // More deletions than the supply will ever make.
    repositories.roomFreed = Array.from({ length: 150 }, () => ({
      ok: true,
      status: 200,
      body: { is_freed: true },
    }));

    expect(await supply(WORKSPACE_ID)).toMatchObject({
      outcome: "NO_ROOM",
      detail: expect.stringContaining("after 100 older backups were deleted"),
    });
    expect(repositories.freeRoomCount).toBe(100);
    expect(repositories.createdFor).toHaveLength(101);
    expect(workspace.lines).toEqual([GET_BACKUPS]);
  });

  it("ends the deletion of one destroyed workspace's backup before it asks again, and deletes no other", async () => {
    const { workspace, deps } = scene();
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    workspace.answer(PUT_DESTINATION, forwardedResponse(INITIALIZING, 202));
    // A connector whose plan has room once the oldest backup is gone, which
    // takes three deletes, and whose listing hides a backup being deleted.
    const deleteOldest = "DELETE /backups/repositories/agent-oldest";
    const sent: string[] = [];
    const deletesOfOldest = (): number =>
      sent.filter((line) => line === deleteOldest).length;
    const repository = (workspaceId: string) => ({
      workspace_id: workspaceId,
      repository_url: `rest:https://backups.example.com/user/${workspaceId}/`,
      used_bytes: 10,
      created_at: "2026-01-01T00:00:00Z",
    });
    const repositories = createBackupRepositories(
      createConnectorApi((path, init) => {
        const line = `${init?.method ?? "GET"} ${path}`;
        const deletesBefore = deletesOfOldest();
        sent.push(line);
        if (line === "GET /backups/repositories")
          return Promise.resolve(
            forwardedResponse([
              ...(deletesBefore === 0 ? [repository("agent-oldest")] : []),
              repository("agent-newer"),
            ]),
          );
        if (line === "GET /sync/records")
          return Promise.resolve(
            forwardedResponse({
              records: [
                { agent_id: "agent-oldest", state: "destroyed", destroyed_at: "2026-02-01T00:00:00Z" },
                { agent_id: "agent-newer", state: "destroyed", destroyed_at: "2026-03-01T00:00:00Z" },
              ],
              shared_agent_ids: [],
              shared_with_me_matches: null,
            }),
          );
        if (line === deleteOldest)
          return Promise.resolve(
            deletesBefore < 2
              ? forwardedResponse({ status: "deleting", remaining: true }, 202)
              : forwardedResponse({ status: "deleted" }),
          );
        if (line.startsWith("DELETE"))
          return Promise.resolve(forwardedResponse({ status: "deleted" }));
        return Promise.resolve(
          deletesBefore < 3
            ? forwardedResponse(NO_ROOM_REFUSAL.body, 403)
            : forwardedResponse({
                workspace_id: WORKSPACE_ID,
                repository_url: STORE_URL,
                rest_username: WORKSPACE_ID,
                rest_password: "token-after-room",
              }),
        );
      }),
      (callback) => callback(),
    );

    const supplied = await supplyBackupStorage(
      { ...deps, repositories },
      WORKSPACE_ID,
    );

    expect(supplied.outcome).toBe("SUPPLIED");
    expect(sent.filter((line) => line.startsWith("DELETE"))).toEqual([
      deleteOldest,
      deleteOldest,
      deleteOldest,
    ]);
    expect(
      sent.filter((line) => line === "POST /backups/repositories"),
    ).toHaveLength(2);
  });

  it("frees room around the backups its platform says are being read, asked before each freeing", async () => {
    const { workspace, repositories, deps } = scene();
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    workspace.answer(PUT_DESTINATION, forwardedResponse(INITIALIZING, 202));
    repositories.creates = [NO_ROOM_REFUSAL, NO_ROOM_REFUSAL];
    repositories.roomFreed = [ROOM_FREED];
    const beingRead = [["agent-read"], ["agent-read", "agent-read-since"]];

    const supplied = await supplyBackupStorage(
      {
        ...deps,
        backupsBeingRead: () =>
          Promise.resolve({
            ok: true,
            status: 200,
            body: beingRead.shift() ?? [],
          }),
      },
      WORKSPACE_ID,
    );

    expect(supplied.outcome).toBe("NO_ROOM");
    expect(repositories.leftAlone).toEqual([
      ["agent-read"],
      ["agent-read", "agent-read-since"],
    ]);
  });

  it("leaves no backup out for a platform that reads none", async () => {
    const { workspace, repositories, supply } = scene();
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    repositories.creates = [NO_ROOM_REFUSAL];

    await supply(WORKSPACE_ID);

    expect(repositories.leftAlone).toEqual([[]]);
  });

  it("frees no room when its platform cannot say which backups are being read", async () => {
    const { workspace, repositories, deps } = scene();
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    repositories.creates = [NO_ROOM_REFUSAL];
    const unanswered: ClientResult<never> = {
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    };

    const supplied = await supplyBackupStorage(
      { ...deps, backupsBeingRead: () => Promise.resolve(unanswered) },
      WORKSPACE_ID,
    );

    expect(supplied).toEqual({ outcome: "REQUEST_FAILED", failure: unanswered });
    expect(repositories.freeRoomCount).toBe(0);
    expect(repositories.createdFor).toEqual([WORKSPACE_ID]);
    expect(workspace.lines).toEqual([GET_BACKUPS]);
  });

  it("leaves a workspace awaiting when the plan has nothing left to free", async () => {
    const { workspace, repositories, supply } = scene();
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    repositories.creates = [NO_ROOM_REFUSAL];

    expect(await supply(WORKSPACE_ID)).toEqual({
      outcome: "NO_ROOM",
      detail:
        "The account's plan has no room for this workspace's backups, and no destroyed workspace's backup is left to delete.",
    });
    expect(repositories.freeRoomCount).toBe(1);
    expect(workspace.lines).toEqual([GET_BACKUPS]);
  });

  it("stops on a connector failure that is no want of room, and on a deletion that failed", async () => {
    const refused: ClientResult<never> = {
      ok: false,
      status: 502,
      body: { detail: { code: "store_unreachable", message: "no store" } },
      answeredBy: "upstream",
    };
    const failing = scene();
    failing.workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    failing.repositories.creates = [refused];
    expect(await failing.supply(WORKSPACE_ID)).toEqual({
      outcome: "REQUEST_FAILED",
      failure: refused,
    });
    expect(failing.repositories.freeRoomCount).toBe(0);

    const undeletable = scene();
    undeletable.workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    undeletable.repositories.creates = [NO_ROOM_REFUSAL];
    undeletable.repositories.roomFreed = [refused];
    expect(await undeletable.supply(WORKSPACE_ID)).toEqual({
      outcome: "REQUEST_FAILED",
      failure: refused,
    });
    expect(undeletable.repositories.createdFor).toEqual([WORKSPACE_ID]);
  });

  it("waits out a held backup lease, and sends the same credentials once more", async () => {
    const { workspace, repositories, waits, supply } = scene();
    workspace.answerStates(
      GET_BACKUPS,
      awaitingStorageState(),
      { ...awaitingStorageState(), lease: RESTORE_LEASE },
      awaitingStorageState(),
    );
    workspace.answer(
      PUT_DESTINATION,
      leaseHeldRefusal(RESTORE_LEASE),
      forwardedResponse(INITIALIZING, 202),
    );

    expect((await supply(WORKSPACE_ID)).outcome).toBe("SUPPLIED");
    expect(workspace.lines).toEqual([
      GET_BACKUPS,
      PUT_DESTINATION,
      GET_BACKUPS,
      GET_BACKUPS,
      PUT_DESTINATION,
    ]);
    expect(waits).toEqual([
      BACKUP_LEASE_POLL_INTERVAL_MS,
      BACKUP_LEASE_POLL_INTERVAL_MS,
    ]);
    // One token was issued: asking again would end the one being handed over.
    expect(repositories.createdFor).toEqual([WORKSPACE_ID]);
    const [first, second] = workspace.bodiesOf(PUT_DESTINATION);
    expect(second).toEqual(first);
  });

  it("gives up on a lease that outlasts one whose holder died", async () => {
    const { workspace, waits, supply } = scene();
    workspace.answerStates(GET_BACKUPS, awaitingStorageState(), {
      ...awaitingStorageState(),
      lease: RESTORE_LEASE,
    });
    workspace.answer(PUT_DESTINATION, leaseHeldRefusal(RESTORE_LEASE));

    expect(await supply(WORKSPACE_ID)).toEqual({
      outcome: "LEASE_HELD",
      lease: RESTORE_LEASE,
      detail: "The backup lease is held by restore.",
    });
    expect(waits).toHaveLength(
      BACKUP_LEASE_WAIT_MAX_MS / BACKUP_LEASE_POLL_INTERVAL_MS,
    );
    expect(workspace.bodiesOf(PUT_DESTINATION)).toHaveLength(2);
  });

  it("sends the credentials no second time to a workspace a restore put back on storage of the user's own", async () => {
    const { workspace, supply } = scene();
    const restored = backupState({ destination: "OWN_STORAGE" });
    workspace.answerStates(
      GET_BACKUPS,
      awaitingStorageState(),
      { ...awaitingStorageState(), lease: RESTORE_LEASE },
      restored,
    );
    workspace.answer(PUT_DESTINATION, leaseHeldRefusal(RESTORE_LEASE));

    expect(await supply(WORKSPACE_ID)).toEqual({
      outcome: "NOT_AWAITING",
      state: restored,
    });
    expect(workspace.bodiesOf(PUT_DESTINATION)).toHaveLength(1);
  });

  it("supplies nothing to a workspace under no account", async () => {
    const { workspace, deps } = scene();
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());

    expect(
      await supplyBackupStorage({ ...deps, repositories: null }, WORKSPACE_ID),
    ).toEqual({ outcome: "NO_ACCOUNT" });
    expect(workspace.lines).toEqual([GET_BACKUPS]);
  });

  it("asks the connector for nothing for a workspace it could not read", async () => {
    const { workspace, repositories, supply } = scene();
    workspace.answer(GET_BACKUPS, "UNANSWERED");

    expect(await supply(WORKSPACE_ID)).toEqual({
      outcome: "WORKSPACE_FAILED",
      reach: "NOT_REACHED",
      detail: "Failed to fetch",
    });
    expect(repositories.createdFor).toEqual([]);
  });
});

describe("oneSupplyAtATime", () => {
  it("hands a second call for a workspace the answer of the one under way", async () => {
    const calls: string[] = [];
    let finish: (supply: BackupStorageSupply) => void = () => undefined;
    const supply = oneSupplyAtATime((workspaceId) => {
      calls.push(workspaceId);
      return new Promise((resolve) => {
        finish = resolve;
      });
    });

    const first = supply("agent-one");
    const second = supply("agent-one");
    finish({ outcome: "NO_ACCOUNT" });

    expect(await first).toEqual({ outcome: "NO_ACCOUNT" });
    expect(await second).toEqual({ outcome: "NO_ACCOUNT" });
    expect(calls).toEqual(["agent-one"]);
    // Once it has ended, the next call is a supply of its own.
    void supply("agent-one");
    expect(calls).toEqual(["agent-one", "agent-one"]);
  });
});

describe("turnBackupsOn", () => {
  it("names Imbue Cloud with no storage, and asks nobody when the workspace kept credentials", async () => {
    const { workspace, repositories, supply } = scene();
    workspace.answer(PUT_DESTINATION, forwardedResponse(INITIALIZING, 202));

    expect(await turnBackupsOn(workspace.routes, supply, WORKSPACE_ID)).toEqual(
      { ok: true, status: 200, body: { outcome: "done" } },
    );
    expect(workspace.bodiesOf(PUT_DESTINATION)).toEqual([
      { destination: "IMBUE_CLOUD" },
    ]);
    expect(repositories.createdFor).toEqual([]);
  });

  it("supplies storage to a workspace that then reads as awaiting it", async () => {
    const { workspace, repositories, supply } = scene();
    workspace.answer(
      PUT_DESTINATION,
      forwardedResponse(awaitingStorageState(), 202),
      forwardedResponse(INITIALIZING, 202),
    );
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());

    const result = await turnBackupsOn(workspace.routes, supply, WORKSPACE_ID);

    expect(result).toEqual({ ok: true, status: 200, body: { outcome: "done" } });
    expect(workspace.lines).toEqual([
      GET_BACKUPS,
      PUT_DESTINATION,
      GET_BACKUPS,
      PUT_DESTINATION,
    ]);
    expect(repositories.createdFor).toEqual([WORKSPACE_ID]);
  });

  it.each([
    [
      "storage of the user's own",
      backupState({ destination: "OWN_STORAGE", repository: "s3:example" }),
    ],
    ["no backups", backupState({ destination: "NONE", is_configured: false })],
  ])(
    "names %s again for a workspace under no account that kept no Imbue Cloud storage",
    async (_name, before) => {
      const { workspace, deps } = scene();
      workspace.answerStates(GET_BACKUPS, before, awaitingStorageState());
      workspace.answer(
        PUT_DESTINATION,
        forwardedResponse(awaitingStorageState(), 202),
        forwardedResponse(before),
      );

      const refusal = refusalOf(
        await turnBackupsOn(
          workspace.routes,
          (workspaceId) =>
            supplyBackupStorage({ ...deps, repositories: null }, workspaceId),
          WORKSPACE_ID,
        ),
      );

      expect(refusal.code).toBe("BACKUP_ACCOUNT_MISSING");
      expect(workspace.bodiesOf(PUT_DESTINATION)).toEqual([
        { destination: "IMBUE_CLOUD" },
        { destination: before.destination },
      ]);
    },
  );

  it("names nothing again for a workspace under no account that already awaited Imbue Cloud storage", async () => {
    const { workspace, deps } = scene();
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    workspace.answerStates(PUT_DESTINATION, awaitingStorageState());

    const refusal = refusalOf(
      await turnBackupsOn(
        workspace.routes,
        (workspaceId) =>
          supplyBackupStorage({ ...deps, repositories: null }, workspaceId),
        WORKSPACE_ID,
      ),
    );

    expect(refusal.code).toBe("BACKUP_ACCOUNT_MISSING");
    expect(workspace.bodiesOf(PUT_DESTINATION)).toEqual([
      { destination: "IMBUE_CLOUD" },
    ]);
  });

  it("fails with the plan's limit as its reason when there is no room", async () => {
    const { workspace, repositories, supply } = scene();
    workspace.answer(
      PUT_DESTINATION,
      forwardedResponse(awaitingStorageState(), 202),
    );
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    repositories.creates = [NO_ROOM_REFUSAL];

    expect(
      failureOf(await turnBackupsOn(workspace.routes, supply, WORKSPACE_ID))
        .reason,
    ).toBe("STORAGE_QUOTA_EXCEEDED");
  });

  it.each<[string, ClientResult<never>, number, string, string]>([
    [
      "the app could not use the account's sign-in",
      {
        ok: false,
        status: 409,
        body: {
          error: "Imbue Cloud no longer accepts this account's sign-in.",
          code: "SESSION_REJECTED",
        },
        answeredBy: "backend",
      },
      409,
      "BACKUP_STORAGE_SIGN_IN_NEEDED",
      "HTTP 409: Imbue Cloud no longer accepts this account's sign-in.",
    ],
    [
      "the connector refused the account's session",
      {
        ok: false,
        status: 401,
        body: { detail: "Invalid token" },
        answeredBy: "upstream",
      },
      409,
      "BACKUP_STORAGE_SIGN_IN_NEEDED",
      "HTTP 401: Invalid token",
    ],
    [
      "the connector could not reach the store",
      {
        ok: false,
        status: 502,
        body: { detail: { code: "store_unreachable", message: "no store" } },
        answeredBy: "upstream",
      },
      502,
      "BACKUP_STORAGE_REQUEST_FAILED",
      "HTTP 502: no store",
    ],
    [
      "the connector answered a failure that says nothing",
      { ok: false, status: 500, body: null, answeredBy: "upstream" },
      502,
      "BACKUP_STORAGE_REQUEST_FAILED",
      "HTTP 500",
    ],
  ])(
    "fails as the storage it could not get when %s",
    async (_name, failure, status, code, detail) => {
      const { workspace, repositories, supply } = scene();
      workspace.answer(
        PUT_DESTINATION,
        forwardedResponse(awaitingStorageState(), 202),
      );
      workspace.answerStates(GET_BACKUPS, awaitingStorageState());
      repositories.creates = [failure];

      const result = await turnBackupsOn(workspace.routes, supply, WORKSPACE_ID);

      expect(result).toMatchObject({ ok: false, status });
      expect(refusalOf(result)).toMatchObject({ code, detail });
    },
  );

  it.each<[string, ClientResult<never>]>([
    [
      "a request for the storage that nothing answered",
      { ok: false, status: 0, body: null, answeredBy: "nobody" },
    ],
    [
      "a refusal of the window's own login",
      {
        ok: false,
        status: 401,
        body: { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
        answeredBy: "backend",
      },
    ],
  ])("answers %s as it came", async (_name, failure) => {
    const { workspace, repositories, supply } = scene();
    workspace.answer(
      PUT_DESTINATION,
      forwardedResponse(awaitingStorageState(), 202),
    );
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());
    repositories.creates = [failure];

    expect(await turnBackupsOn(workspace.routes, supply, WORKSPACE_ID)).toEqual(
      failure,
    );
  });

  it("fails when the workspace does not take the storage it was issued", async () => {
    const { workspace, supply } = scene();
    workspace.answer(
      PUT_DESTINATION,
      forwardedResponse(awaitingStorageState(), 202),
      forwardedResponse({ detail: "The offer could not be kept." }, 500),
    );
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());

    expect(
      failureOf(await turnBackupsOn(workspace.routes, supply, WORKSPACE_ID)),
    ).toEqual({
      error:
        "Could not hand this workspace its backup storage: The offer could not be kept.",
      reason: null,
    });
  });

  it.each([
    ["cannot be reached to be named Imbue Cloud", ["UNANSWERED"] as const],
    [
      "stops answering before it is handed its storage",
      [forwardedResponse(awaitingStorageState(), 202), "UNANSWERED"] as const,
    ],
  ])("fails as unreached for a workspace that %s", async (_name, writes) => {
    const { workspace, supply } = scene();
    workspace.answer(PUT_DESTINATION, ...writes);
    workspace.answerStates(GET_BACKUPS, awaitingStorageState());

    const unreached = await turnBackupsOn(workspace.routes, supply, WORKSPACE_ID);

    expect(unreached).toMatchObject({ ok: false, status: 502 });
    expect(refusalOf(unreached)).toMatchObject({
      code: "BACKUP_WORKSPACE_UNREACHED",
      detail: "Failed to fetch",
    });
  });

  it("refuses with the backup task that outlasted the wait to hand the storage over", async () => {
    const { workspace, supply } = scene();
    workspace.answer(
      PUT_DESTINATION,
      forwardedResponse(awaitingStorageState(), 202),
      leaseHeldRefusal(RESTORE_LEASE),
    );
    workspace.answerStates(GET_BACKUPS, awaitingStorageState(), {
      ...awaitingStorageState(),
      lease: RESTORE_LEASE,
    });

    const refusal = refusalOf(
      await turnBackupsOn(workspace.routes, supply, WORKSPACE_ID),
    );

    expect(refusal.code).toBe("BACKUP_OPERATION_RUNNING");
    expect(refusal.error).toBe(
      "A restore is running in this workspace. Wait for it to finish, then try again.",
    );
    expect(workspace.bodiesOf(PUT_DESTINATION)).toHaveLength(3);
  });

  it("refuses with the running backup task while the lease is held", async () => {
    const { workspace, supply } = scene();
    workspace.answer(PUT_DESTINATION, leaseHeldRefusal(RESTORE_LEASE));

    const refusal = refusalOf(
      await turnBackupsOn(workspace.routes, supply, WORKSPACE_ID),
    );

    expect(refusal.code).toBe("BACKUP_OPERATION_RUNNING");
    expect(refusal.error).toBe(
      "A restore is running in this workspace. Wait for it to finish, then try again.",
    );
  });

  it("refuses a workspace that is too new, and sends it nothing", async () => {
    const { workspace, supply } = scene();
    workspace.status = tooNewStatus;

    const refusal = refusalOf(
      await turnBackupsOn(workspace.routes, supply, WORKSPACE_ID),
    );

    expect(refusal.code).toBe("NEWER_WORKSPACE");
    expect(workspace.lines).toEqual([]);
  });
});

describe("turnBackupsOff", () => {
  it("names no destination", async () => {
    const { workspace } = scene();
    workspace.answerStates(
      PUT_DESTINATION,
      backupState({ destination: "NONE", is_configured: false }),
    );

    expect(await turnBackupsOff(workspace.routes, WORKSPACE_ID)).toEqual({
      ok: true,
      status: 200,
      body: { outcome: "done" },
    });
    expect(workspace.bodiesOf(PUT_DESTINATION)).toEqual([
      { destination: "NONE" },
    ]);
  });

  it("fails at once for a workspace that cannot be reached, and queues nothing", async () => {
    const { workspace } = scene();
    workspace.answer(PUT_DESTINATION, "UNANSWERED");

    const unreached = await turnBackupsOff(workspace.routes, WORKSPACE_ID);

    expect(unreached).toMatchObject({ ok: false, status: 502 });
    expect(refusalOf(unreached)).toMatchObject({
      code: "BACKUP_WORKSPACE_UNREACHED",
      detail: "Failed to fetch",
    });
    expect(workspace.lines).toEqual([PUT_DESTINATION]);
  });

  it("fails as a turn-off, to report, when the workspace fails its own route", async () => {
    const { workspace } = scene();
    workspace.answer(
      PUT_DESTINATION,
      forwardedResponse({ detail: "The destination could not be kept." }, 500),
    );

    expect(
      failureOf(await turnBackupsOff(workspace.routes, WORKSPACE_ID)),
    ).toEqual({
      error:
        "The workspace failed the change to its backups: The destination could not be kept.",
      reason: "DISABLE_FAILED",
    });
  });
});

describe("useOwnBackupStorage", () => {
  it("names the repository and the variables the user typed, and no password", async () => {
    const { workspace } = scene();
    workspace.answer(PUT_DESTINATION, forwardedResponse(INITIALIZING, 202));

    const result = await useOwnBackupStorage(
      workspace.routes,
      WORKSPACE_ID,
      'export RESTIC_REPOSITORY=s3:https://s3.example/backups\nAWS_ACCESS_KEY_ID="key id"\nAWS_SECRET_ACCESS_KEY=secret\n',
    );

    expect(result).toEqual({ ok: true, status: 200, body: { outcome: "done" } });
    expect(workspace.bodiesOf(PUT_DESTINATION)).toEqual([
      {
        destination: "OWN_STORAGE",
        own_storage: {
          repository: "s3:https://s3.example/backups",
          backend_env: {
            AWS_ACCESS_KEY_ID: "key id",
            AWS_SECRET_ACCESS_KEY: "secret",
          },
        },
      },
    ]);
  });

  it.each([
    [
      "a typed password",
      "RESTIC_REPOSITORY=s3:r\nRESTIC_PASSWORD=mine\n",
      "RESTIC_PASSWORD_SET",
    ],
    ["no repository", "AWS_ACCESS_KEY_ID=key\n", "BACKUP_CHOICE_INVALID"],
  ])("refuses %s before anything is sent", async (_name, typed, code) => {
    const { workspace } = scene();

    const refusal = refusalOf(
      await useOwnBackupStorage(workspace.routes, WORKSPACE_ID, typed),
    );

    expect(refusal.code).toBe(code);
    expect(workspace.lines).toEqual([]);
  });

  it("refuses with the workspace's words when it cannot use the storage as typed", async () => {
    const { workspace } = scene();
    workspace.answer(
      PUT_DESTINATION,
      forwardedResponse(
        {
          detail: "RESTIC_PASSWORD_FILE must not be among the storage's variables.",
          code: "INVALID_DESTINATION",
        },
        400,
      ),
    );

    const refused = await useOwnBackupStorage(
      workspace.routes,
      WORKSPACE_ID,
      "RESTIC_REPOSITORY=s3:r\nRESTIC_PASSWORD_FILE=/tmp/p\n",
    );

    expect(refused).toMatchObject({ ok: false, status: 409 });
    expect(refusalOf(refused)).toMatchObject({
      code: "BACKUP_DESTINATION_INVALID",
      detail: "RESTIC_PASSWORD_FILE must not be among the storage's variables.",
    });
  });

  it("fails, to report, on a refusal that is not of the storage as typed", async () => {
    const { workspace } = scene();
    workspace.answer(
      PUT_DESTINATION,
      forwardedResponse(
        { detail: "The body is not a destination.", code: "INVALID_REQUEST" },
        400,
      ),
    );

    expect(
      failureOf(
        await useOwnBackupStorage(
          workspace.routes,
          WORKSPACE_ID,
          "RESTIC_REPOSITORY=s3:r\n",
        ),
      ),
    ).toEqual({
      error:
        "The workspace refused the change to its backups: The body is not a destination.",
      reason: null,
    });
  });
});

describe("writeBackupVerification", () => {
  it("writes the flag, and answers the value the workspace now holds", async () => {
    const { workspace } = scene();
    workspace.answer(PUT_VERIFICATION, forwardedResponse({ is_enabled: false }));

    expect(
      await writeBackupVerification(workspace.routes, WORKSPACE_ID, false),
    ).toEqual({ ok: true, status: 200, body: { is_enabled: false } });
    expect(workspace.bodiesOf(PUT_VERIFICATION)).toEqual([
      { is_enabled: false },
    ]);
  });

  it("is a failure when the workspace answers something that names no value", async () => {
    const { workspace } = scene();
    workspace.answer(PUT_VERIFICATION, forwardedResponse({ enabled: "yes" }));

    const result = await writeBackupVerification(
      workspace.routes,
      WORKSPACE_ID,
      true,
    );

    expect(result).toMatchObject({ ok: false, status: 502 });
  });

  it("is a failure nobody answered for a workspace that stopped answering", async () => {
    const { workspace } = scene();
    workspace.answer(PUT_VERIFICATION, "UNANSWERED");

    const result = await writeBackupVerification(
      workspace.routes,
      WORKSPACE_ID,
      true,
    );

    expect(result).toMatchObject({ ok: false, status: 0, answeredBy: "nobody" });
  });

  it("refuses a workspace that is too new", async () => {
    const { workspace } = scene();
    workspace.status = tooNewStatus;

    expect(
      refusalOf(
        await writeBackupVerification(workspace.routes, WORKSPACE_ID, true),
      ).code,
    ).toBe("NEWER_WORKSPACE");
  });
});

describe("backupCredentialsToMirror", () => {
  it("takes the digest the workspace's backup state answers", async () => {
    // The SHA-256 of the text, as `sha256sum` prints it.
    expect(await backupCredentialsDigest("RESTIC_PASSWORD=p\n")).toBe(
      "6159c4a5205875afdb2ab36bfd2f814c27392bdf1ab0311ca0e4697139811e68",
    );
    expect(await backupCredentialsDigest(null)).toBe("");
    expect(await backupCredentialsDigest("")).toBe("");
  });

  it("reads no credentials when the record holds what the workspace uses", async () => {
    const { workspace } = scene();
    const digest = await backupCredentialsDigest(ENV_TEXT);

    expect(
      await backupCredentialsToMirror(
        workspace.routes,
        WORKSPACE_ID,
        digest,
        digest,
      ),
    ).toBeNull();
    expect(workspace.lines).toEqual([]);
  });

  it("reads the credentials when the digests differ, and sets them in the record", async () => {
    const { workspace } = scene();
    const digest = await backupCredentialsDigest(ENV_TEXT);
    workspace.answer(
      GET_CREDENTIALS,
      forwardedResponse({ env_text: ENV_TEXT, digest }),
    );

    for (const recordDigest of ["", "b".repeat(64)])
      expect(
        await backupCredentialsToMirror(
          workspace.routes,
          WORKSPACE_ID,
          digest,
          recordDigest,
        ),
      ).toEqual({ action: "SET_BACKUP_CREDENTIALS", restic_env: ENV_TEXT });
    expect(workspace.lines).toEqual([GET_CREDENTIALS, GET_CREDENTIALS]);
  });

  it("archives what the record holds for a workspace that uses none", async () => {
    const { workspace } = scene();

    expect(
      await backupCredentialsToMirror(
        workspace.routes,
        WORKSPACE_ID,
        "",
        "b".repeat(64),
      ),
    ).toEqual({ action: "ARCHIVE_BACKUP_CREDENTIALS" });
    expect(workspace.lines).toEqual([]);
  });

  it.each([
    ["does not answer", "UNANSWERED" as const],
    [
      "answers anyone but its owner",
      forwardedResponse(
        { detail: "Only the owner may read these.", code: "OWNER_ONLY" },
        403,
      ),
    ],
    [
      "stopped using credentials since its state was read",
      forwardedResponse({ env_text: "", digest: "" }),
    ],
  ])(
    "changes nothing in the record of a workspace that %s",
    async (_name, answer) => {
      const { workspace } = scene();
      workspace.answer(GET_CREDENTIALS, answer);

      expect(
        await backupCredentialsToMirror(
          workspace.routes,
          WORKSPACE_ID,
          "c".repeat(64),
          "b".repeat(64),
        ),
      ).toBeNull();
    },
  );

  it("changes nothing in the record of a workspace that is too new or on an older template", async () => {
    for (const status of [tooNewStatus, olderTemplateStatus]) {
      const { workspace } = scene();
      workspace.status = status;

      expect(
        await backupCredentialsToMirror(
          workspace.routes,
          WORKSPACE_ID,
          "c".repeat(64),
          "",
        ),
      ).toBeNull();
      expect(workspace.lines).toEqual([]);
    }
  });

  it("writes nothing when the record already holds what the workspace answered", async () => {
    const { workspace } = scene();
    const digest = await backupCredentialsDigest(ENV_TEXT);
    workspace.answer(
      GET_CREDENTIALS,
      forwardedResponse({ env_text: ENV_TEXT, digest }),
    );

    expect(
      await backupCredentialsToMirror(
        workspace.routes,
        WORKSPACE_ID,
        "c".repeat(64),
        digest,
      ),
    ).toBeNull();
  });
});
