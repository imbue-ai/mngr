import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  BackupHistoryModel,
  BackupOperationController,
  type LifecycleDeps,
  type PreviousBackupRepository,
} from "../../models/backups";
import type { PlatformAdapter } from "../../platform/adapter";
import {
  awaitingStorageState,
  backupState,
  heldLease,
} from "../../platform/workspace/backups.testing";
import type { BackupReading } from "../../platform/workspace/readings";
import type { AnyVnode, LifecycleRequestsFake } from "../../testing";
import {
  allText,
  attrsOf,
  collectVnodes,
  platformOverLifecycleDeps,
  settle,
  withBackupReadings,
  withoutComputer,
} from "../../testing";
import {
  RESTORE_ELSEWHERE_LINE,
  SnapshotTable,
} from "./lifecycle/SnapshotTable";
import {
  WorkspaceBackupsPage,
  previousStorageLabel,
} from "./WorkspaceBackupsPage";

// The adapter the page finds as the running app's.
const running = vi.hoisted(() => ({
  platform: null as PlatformAdapter | null,
}));
vi.mock("../../platform/current", async (importOriginal) => {
  const original =
    await importOriginal<typeof import("../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

const DAY_MS = 24 * 60 * 60 * 1000;

const UNUSED_REQUESTS: LifecycleRequestsFake = {
  getJson: () => Promise.resolve(null),
  postJson: () => Promise.resolve({ status: 500, body: null }),
  deleteResource: () => Promise.resolve(500),
  openEventSource: () => {
    throw new Error("the page's view opens no stream");
  },
};

/** Deps that schedule nothing, over requests nothing sends but for the ones given. */
function depsOver(
  requests: Partial<LifecycleRequestsFake> = {},
): LifecycleDeps {
  return {
    platform: platformOverLifecycleDeps({ ...UNUSED_REQUESTS, ...requests }),
    schedule: () => undefined,
    redraw: () => undefined,
  };
}

const UNUSED_DEPS = depsOver();

function previousRepository(
  archiveId: string,
  daysAgo: number,
): PreviousBackupRepository {
  return {
    archive_id: archiveId,
    archived_at: new Date(Date.now() - daysAgo * DAY_MS).toISOString(),
    snapshots: [
      {
        snapshot_id: `snap-${archiveId}`,
        time: new Date(Date.now() - (daysAgo + 1) * DAY_MS).toISOString(),
        tags: [],
      },
    ],
    snapshots_error: null,
  };
}

function renderPage(
  previousRepositories: PreviousBackupRepository[],
): AnyVnode {
  const history = new BackupHistoryModel("agent-11", UNUSED_DEPS);
  history.statusMessage = null;
  history.isBackupsConfigured = true;
  history.previousRepositories = previousRepositories;
  return renderWith(
    history,
    new BackupOperationController("agent-11", UNUSED_DEPS),
  );
}

function renderWith(
  history: BackupHistoryModel,
  controller: BackupOperationController,
): AnyVnode {
  const vnode = m(WorkspaceBackupsPage) as unknown as {
    state: Record<string, unknown>;
  };
  vnode.state = {
    history,
    controller,
    pendingRestore: null,
    onBecameObservable: () => undefined,
    stopWatching: () => undefined,
  };
  return (WorkspaceBackupsPage.view as (v: unknown) => AnyVnode).call(
    WorkspaceBackupsPage,
    vnode,
  );
}

/** Have the page find `reading` as what was last read of its workspace's backups. */
function readAs(reading: BackupReading): void {
  running.platform = withBackupReadings(UNUSED_DEPS.platform, {
    "agent-11": reading,
  });
}

/** The page of a workspace whose backups are not set up, drawn. */
function renderUnconfigured(controller: BackupOperationController): AnyVnode {
  const history = new BackupHistoryModel("agent-11", UNUSED_DEPS);
  history.statusMessage = "Backups are turned off for this workspace.";
  history.isUnconfiguredHere = true;
  return renderWith(history, controller);
}

/** The notice of backups that are not running, on a page whose workspace
 * has none: its sentence, its buttons and whether it offers a report. */
function setupFailureNotice(controller: BackupOperationController): {
  message: string;
  details: string;
  actionLabels: string[];
  isBugReportOffered: unknown;
} | null {
  const notice = collectVnodes(renderUnconfigured(controller)).find(
    (node) => attrsOf(node).id === "backup-setup-failure",
  );
  if (notice === undefined) return null;
  const attrs = attrsOf(notice);
  const error = attrs.error as { message: string; details: string };
  return {
    message: error.message,
    details: error.details,
    actionLabels: (attrs.actions as Array<{ label: string }>).map(
      (action) => action.label,
    ),
    isBugReportOffered: attrs.isBugReportOffered,
  };
}

function snapshotTableAttrs(root: AnyVnode, name: string): unknown[] {
  return collectVnodes(root)
    .filter((node) => node.tag === SnapshotTable)
    .map((node) => attrsOf(node)[name]);
}

function snapshotTableRepositoryIds(root: AnyVnode): unknown[] {
  return snapshotTableAttrs(root, "repositoryId");
}

describe("WorkspaceBackupsPage", () => {
  afterEach(() => {
    running.platform = null;
  });

  it("renders one section per previous backup destination below the current table", () => {
    const older = previousRepository("20260101T000000Z", 30);
    const newer = previousRepository("20260201T000000Z", 3);

    const root = renderPage([newer, older]);

    expect(snapshotTableRepositoryIds(root)).toEqual([
      null,
      newer.archive_id,
      older.archive_id,
    ]);
    const text = allText(root);
    expect(text).toContain(previousStorageLabel(newer, Date.now()));
    expect(text).toContain(previousStorageLabel(older, Date.now()));
  });

  it("renders only the current table when there is no previous destination", () => {
    const root = renderPage([]);

    expect(snapshotTableRepositoryIds(root)).toEqual([null]);
    expect(allText(root)).not.toContain("Previous storage");
  });

  it("offers Restore on no table, and says where a backup is restored, on a platform that restores nothing", () => {
    const previous = previousRepository("20260201T000000Z", 3);

    const restoring = renderPage([previous]);
    expect(snapshotTableAttrs(restoring, "isRestoreOffered")).toEqual([
      true,
      true,
    ]);
    expect(allText(restoring)).not.toContain(RESTORE_ELSEWHERE_LINE);

    running.platform = withoutComputer(UNUSED_DEPS.platform);
    const elsewhere = renderPage([previous]);
    expect(snapshotTableAttrs(elsewhere, "isRestoreOffered")).toEqual([
      false,
      false,
    ]);
    expect(allText(elsewhere)).toContain(RESTORE_ELSEWHERE_LINE);
  });

  it("says nothing of a setup for a workspace that gives no account of one", () => {
    const controller = new BackupOperationController("agent-11", UNUSED_DEPS);

    expect(setupFailureNotice(controller)).toBeNull();
    expect(allText(renderUnconfigured(controller))).toContain(
      "Backups are turned off for this workspace.",
    );
  });

  it("says nothing of a setup that is ready, or that was never asked for", () => {
    const controller = new BackupOperationController("agent-11", UNUSED_DEPS);
    for (const state of [
      backupState(),
      backupState({
        destination: "NONE",
        is_configured: false,
        setup: { state: "NONE" },
      }),
    ]) {
      readAs({ state, isCurrent: true, storageSupplyFailure: null });

      expect(setupFailureNotice(controller)).toBeNull();
    }
  });

  it("says what failed and when the workspace tries again, in place of saying its backups are off, and offers no way to run it", () => {
    readAs({
      state: backupState({
        is_configured: false,
        setup: {
          state: "FAILED",
          detail: "restic init failed (exit 1): permission denied",
          retry_at: 1_800_000_120,
        },
      }),
      isCurrent: true,
      storageSupplyFailure: null,
    });
    const controller = new BackupOperationController("agent-11", UNUSED_DEPS);

    const notice = setupFailureNotice(controller);

    expect(notice?.message).toMatch(
      /^This workspace's backups aren't running: it couldn't set them up, and tries again at \d/,
    );
    expect(notice?.details).toBe(
      "restic init failed (exit 1): permission denied",
    );
    // The workspace tries again by itself: the page has nothing to run.
    expect(notice?.actionLabels).toEqual([]);
    expect(notice?.isBugReportOffered).toBe(true);
    expect(allText(renderUnconfigured(controller))).not.toContain(
      "Backups are turned off for this workspace.",
    );
  });

  it("keeps the backups a workspace has on the page while its setup fails", () => {
    // A change of destination that failed leaves the previous one in use.
    readAs({
      state: backupState({
        is_configured: true,
        setup: { state: "FAILED", detail: "access denied", retry_at: null },
      }),
      isCurrent: true,
      storageSupplyFailure: null,
    });

    const root = renderPage([]);

    expect(snapshotTableRepositoryIds(root)).toEqual([null]);
    expect(
      collectVnodes(root).some(
        (node) => attrsOf(node).id === "backup-setup-failure",
      ),
    ).toBe(true);
  });

  it("says a plan with no room in the plan's words, asking for no bug report", () => {
    readAs({
      state: awaitingStorageState(),
      isCurrent: true,
      storageSupplyFailure: {
        outcome: "NO_ROOM",
        detail: "The account's plan has no room for this workspace's backups.",
      },
    });

    const notice = setupFailureNotice(
      new BackupOperationController("agent-11", UNUSED_DEPS),
    );

    expect(notice?.message).toBe(
      "This workspace's backups aren't running. Your Imbue Cloud plan has no room for this workspace's backups.",
    );
    expect(notice?.isBugReportOffered).toBe(false);
  });

  it("says that a setup is under way, in place of saying the backups are off", () => {
    readAs({
      state: backupState({
        is_configured: false,
        setup: { state: "INITIALIZING", finished_at: null },
      }),
      isCurrent: true,
      storageSupplyFailure: null,
    });
    const controller = new BackupOperationController("agent-11", UNUSED_DEPS);

    const text = allText(renderUnconfigured(controller));

    expect(setupFailureNotice(controller)).toBeNull();
    expect(text).toContain("This workspace is setting up its backups...");
    expect(text).not.toContain("Backups are turned off for this workspace.");
  });

  it("does not say the backups are off while this computer's copy of a destination's credentials is still to come", () => {
    readAs({
      state: backupState(),
      isCurrent: true,
      storageSupplyFailure: null,
    });
    const controller = new BackupOperationController("agent-11", UNUSED_DEPS);

    const text = allText(renderUnconfigured(controller));

    expect(text).toContain("No backups yet.");
    expect(text).not.toContain("Backups are turned off for this workspace.");
  });

  it("keeps the loading line of a listing that has not answered, for a workspace whose backups are set up", () => {
    readAs({
      state: backupState(),
      isCurrent: true,
      storageSupplyFailure: null,
    });
    const history = new BackupHistoryModel("agent-11", UNUSED_DEPS);

    const text = allText(
      renderWith(history, new BackupOperationController("agent-11", UNUSED_DEPS)),
    );

    expect(text).toContain("Loading backup history...");
    expect(text).not.toContain("No backups yet.");
  });

  it("says that a restore started elsewhere is running", () => {
    readAs({
      state: backupState({
        lease: heldLease("restore"),
      }),
      isCurrent: true,
      storageSupplyFailure: null,
    });

    const root = renderPage([]);

    expect(
      allText(
        collectVnodes(root).find(
          (node) => attrsOf(node).id === "backup-task-running",
        ),
      ),
    ).toBe("A restore is running in this workspace.");
  });

  it("leaves the report to a failed operation's own notice", async () => {
    readAs({
      state: backupState({
        is_configured: false,
        setup: { state: "FAILED", detail: "boom" },
      }),
      isCurrent: true,
      storageSupplyFailure: null,
    });
    const controller = new BackupOperationController("agent-11", {
      ...depsOver({
        postJson: () => Promise.resolve({ status: 500, body: null }),
      }),
      schedule: () => undefined,
    });
    expect(setupFailureNotice(controller)?.isBugReportOffered).toBe(true);

    controller.startUpdate();
    await settle();

    expect(controller.isErrorReportOffered).toBe(true);
    expect(setupFailureNotice(controller)?.isBugReportOffered).toBe(false);
  });
});
