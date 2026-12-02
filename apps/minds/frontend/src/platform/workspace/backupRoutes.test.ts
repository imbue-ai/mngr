// The shared methods a client asks a running workspace about its backup runs
// with: how they stand, a backup now, how often they run, the list of
// backups, and the reservation of a download.

import { describe, expect, it } from "vitest";
import { forwardedResponse } from "../../testing";
import {
  parseBackupState,
  readBackupSnapshots,
  startBackupExport,
  startBackupRun,
  writeBackupSettings,
} from "./backups";
import {
  FakeBackupWorkspace,
  GET_SNAPSHOTS,
  POST_EXPORT,
  POST_RUNS,
  PUT_SETTINGS,
  backupState,
} from "./backups.testing";

const WORKSPACE_ID = "agent-0123456789abcdef0123456789abcdef";

const UP_TO_DATE = {
  state: "UP_TO_DATE",
  last_success_at: 1_800_000_000,
  last_failure_at: null,
  failure_detail: "",
};

/** A refusal of a workspace route, as the shell words one. */
function refusal(code: string, status = 409): Response {
  return forwardedResponse({ detail: `refused: ${code}`, code }, status);
}

describe("parseBackupState", () => {
  it("reads how the runs stand and how often the workspace backs up", () => {
    const parsed = parseBackupState({
      ...backupState(),
      runs: UP_TO_DATE,
      settings: { interval_seconds: 21_600 },
    });

    expect(parsed?.runs).toEqual(UP_TO_DATE);
    expect(parsed?.settings).toEqual({ interval_seconds: 21_600 });
  });

  it("reads a state that says nothing of its runs or its settings as one with neither", () => {
    const { runs: _runs, settings: _settings, ...older } = backupState();

    const parsed = parseBackupState(older);

    expect(parsed).not.toBeNull();
    expect(parsed?.runs).toBeNull();
    expect(parsed?.settings).toBeNull();
  });

  it("keeps the state and drops the runs when a later template names a run state this build does not know", () => {
    const parsed = parseBackupState({
      ...backupState(),
      runs: { ...UP_TO_DATE, state: "THROTTLED" },
      settings: { interval_seconds: 3600 },
    });

    expect(parsed?.destination).toBe("IMBUE_CLOUD");
    expect(parsed?.runs).toBeNull();
    expect(parsed?.settings).toEqual({ interval_seconds: 3600 });
  });

  it("drops settings whose interval is no positive number", () => {
    expect(
      parseBackupState({ ...backupState(), settings: { interval_seconds: 0 } })
        ?.settings,
    ).toBeNull();
    expect(
      parseBackupState({
        ...backupState(),
        settings: { interval_seconds: "hourly" },
      })?.settings,
    ).toBeNull();
  });
});

describe("startBackupRun", () => {
  it("asks the workspace for a backup, and answers the state it gave", async () => {
    const workspace = new FakeBackupWorkspace();
    const running = backupState({ runs: { ...UP_TO_DATE, state: "RUNNING" } });
    workspace.answer(POST_RUNS, forwardedResponse(running, 202));

    const started = await startBackupRun(workspace.routes, WORKSPACE_ID);

    expect(started).toEqual({ ok: true, status: 202, body: running });
    expect(workspace.lines).toEqual([POST_RUNS]);
  });

  it("answers the workspace's refusal under its code when its backups are not set up", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(POST_RUNS, refusal("BACKUPS_NOT_CONFIGURED"));

    const started = await startBackupRun(workspace.routes, WORKSPACE_ID);

    expect(started).toMatchObject({
      ok: false,
      status: 409,
      body: {
        code: "BACKUPS_NOT_CONFIGURED",
        detail: "refused: BACKUPS_NOT_CONFIGURED",
      },
    });
  });

  it("is a failure for a workspace that stopped answering", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(POST_RUNS, "UNANSWERED");

    expect(await startBackupRun(workspace.routes, WORKSPACE_ID)).toMatchObject({
      ok: false,
      body: { code: "BACKUP_WORKSPACE_UNREACHED" },
    });
  });

  it("sends nothing to a workspace on a template from before the route", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.status = () =>
      forwardedResponse({
        schema: 1,
        template_ref: "minds-v1.2.3",
        operations: ["backups.read"],
        compatibility: 1,
      });

    const started = await startBackupRun(workspace.routes, WORKSPACE_ID);

    expect(started.ok).toBe(false);
    expect(workspace.lines).toEqual([]);
  });
});

describe("writeBackupSettings", () => {
  it("sends the interval, and answers the state the workspace then holds", async () => {
    const workspace = new FakeBackupWorkspace();
    const written = backupState({ settings: { interval_seconds: 86_400 } });
    workspace.answerStates(PUT_SETTINGS, written);

    const result = await writeBackupSettings(workspace.routes, WORKSPACE_ID, {
      interval_seconds: 86_400,
    });

    expect(result).toEqual({ ok: true, status: 200, body: written });
    expect(workspace.bodiesOf(PUT_SETTINGS)).toEqual([
      { interval_seconds: 86_400 },
    ]);
  });

  it("answers the workspace's refusal of an interval it does not take", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(PUT_SETTINGS, refusal("INVALID_SETTINGS", 400));

    expect(
      await writeBackupSettings(workspace.routes, WORKSPACE_ID, {
        interval_seconds: 5,
      }),
    ).toMatchObject({ ok: false, body: { code: "INVALID_SETTINGS" } });
  });
});

describe("readBackupSnapshots", () => {
  it("answers the backups the workspace lists, as it orders them", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(
      GET_SNAPSHOTS,
      forwardedResponse({
        snapshots: [
          {
            snapshot_id: "bbbb",
            time: "2026-11-28T10:00:00Z",
            tags: ["2026-11-28T10:00:00Z"],
            total_size_bytes: 2048,
          },
          { snapshot_id: "aaaa", time: "2026-11-28T09:00:00Z" },
        ],
      }),
    );

    const read = await readBackupSnapshots(workspace.routes, WORKSPACE_ID);

    expect(read).toEqual({
      ok: true,
      status: 200,
      body: [
        {
          snapshot_id: "bbbb",
          time: "2026-11-28T10:00:00Z",
          tags: ["2026-11-28T10:00:00Z"],
          total_size_bytes: 2048,
        },
        {
          snapshot_id: "aaaa",
          time: "2026-11-28T09:00:00Z",
          tags: [],
          total_size_bytes: null,
        },
      ],
    });
  });

  it("leaves out an entry that names no backup", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(
      GET_SNAPSHOTS,
      forwardedResponse({
        snapshots: [
          { time: "2026-11-28T10:00:00Z" },
          { snapshot_id: "aaaa", time: "2026-11-28T09:00:00Z" },
          "not an entry",
        ],
      }),
    );

    const read = await readBackupSnapshots(workspace.routes, WORKSPACE_ID);

    expect(read.ok && read.body.map((entry) => entry.snapshot_id)).toEqual([
      "aaaa",
    ]);
  });

  it("is a failure when the answer holds no list", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(GET_SNAPSHOTS, forwardedResponse({ backups: [] }));

    expect((await readBackupSnapshots(workspace.routes, WORKSPACE_ID)).ok).toBe(
      false,
    );
  });
});

describe("startBackupExport", () => {
  it("names the backup, and answers where its download is fetched", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(
      POST_EXPORT,
      forwardedResponse(
        {
          export_id: "export-1",
          path: "/api/workspace/backups/export?export=export-1",
          total_size_bytes: 4096,
        },
        201,
      ),
    );

    const reserved = await startBackupExport(
      workspace.routes,
      WORKSPACE_ID,
      "bbbb",
    );

    expect(reserved).toEqual({
      ok: true,
      status: 201,
      body: {
        export_id: "export-1",
        path: "/api/workspace/backups/export?export=export-1",
        total_size_bytes: 4096,
      },
    });
    expect(workspace.bodiesOf(POST_EXPORT)).toEqual([{ snapshot_id: "bbbb" }]);
  });

  it.each([
    ["EXPORT_RUNNING", 409],
    ["BACKUP_OPERATION_RUNNING", 409],
    ["UNKNOWN_SNAPSHOT", 409],
    ["NO_ROOM_TO_EXPORT", 409],
  ])("answers the refusal %s under its code", async (code, status) => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(POST_EXPORT, refusal(code, status));

    expect(
      await startBackupExport(workspace.routes, WORKSPACE_ID, "bbbb"),
    ).toMatchObject({ ok: false, body: { code } });
  });

  it.each([
    ["names no download", { export_id: 7 }],
    [
      "names a download that is not at the workspace's own address",
      { export_id: "export-1", path: "@other.example/export?export=export-1" },
    ],
  ])("is a failure when the answer %s", async (_what, answer) => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(POST_EXPORT, forwardedResponse(answer, 201));

    expect(
      (await startBackupExport(workspace.routes, WORKSPACE_ID, "bbbb")).ok,
    ).toBe(false);
  });
});
