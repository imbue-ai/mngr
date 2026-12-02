// @vitest-environment jsdom
// The Backup page's model against a workspace that says how its backup runs
// stand, and the download of one backup, whichever way a platform gets it.

import { afterEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "../platform/adapter";
import type { BackupsListingQuery } from "../platform/computer/backups";
import type { ClientResult, RequestResult } from "../platform/result";
import type { BackupDownload } from "../platform/workspace/backupBrowser";
import type { BackupRuns } from "../platform/workspace/backups";
import { backupState } from "../platform/workspace/backups.testing";
import type { BackupReading } from "../platform/workspace/readings";
import {
  platformOverLifecycleDeps,
  settle,
  withoutComputer,
} from "../testing";
import {
  BACKUP_HISTORY_PAGE_SIZE,
  BACKUP_RUN_POLL_INTERVAL_MS,
  BACKUP_RUN_WAIT_MAX_MS,
  BackupHistoryModel,
  BackupSettingsModel,
  DOWNLOAD_FRAME_LIFETIME_MS,
  DOWNLOAD_NOT_PREPARED_SENTENCE,
  downloadSnapshotExport,
} from "./backups";
import type { LifecycleDeps } from "./backups";

const AGENT_ID = "agent-11";
const LAST_SUCCESS = 1_800_000_000;

function runs(overrides: Partial<BackupRuns> = {}): BackupRuns {
  return {
    state: "UP_TO_DATE",
    last_success_at: LAST_SUCCESS,
    last_failure_at: null,
    failure_detail: "",
    ...overrides,
  };
}

const NOT_REACHED: ClientResult<never> = {
  ok: false,
  status: 502,
  body: {
    error: "Could not list this workspace's backups.",
    detail: "the workspace did not answer",
    code: "BACKUP_WORKSPACE_UNREACHED",
  },
  answeredBy: "upstream",
};

const REFUSED: ClientResult<never> = {
  ok: false,
  status: 409,
  body: {
    error: "Could not start a backup of this workspace.",
    detail: "no restic.env",
    code: "BACKUPS_NOT_CONFIGURED",
  },
  answeredBy: "upstream",
};

/** A page's dependencies over a workspace whose reading the test moves, and
 * whose answers to a backup now, a new interval, a listing and a download
 * the test names. */
class Scene implements LifecycleDeps {
  reading: BackupReading | null = {
    state: backupState({
      runs: runs(),
      settings: { interval_seconds: 3600 },
    }),
    isCurrent: true,
    storageSupplyFailure: null,
  };
  startRunAnswer: RequestResult = { ok: true, status: 202, body: {} };
  setIntervalAnswer: RequestResult = { ok: true, status: 200, body: {} };
  download: BackupDownload = { kind: "FRAME", url: "about:blank" };
  listing: RequestResult = {
    ok: true,
    status: 200,
    body: { is_configured: true, snapshots: [], snapshots_total: 0 },
  };
  /** What this computer answers a listing of its own with; null is none. */
  computerListing: unknown = null;
  computerGets: string[] = [];
  runsStarted = 0;
  intervalsSet: number[] = [];
  refreshes = 0;
  listings = 0;
  listingQueries: BackupsListingQuery[] = [];
  downloadsAsked: Array<[string, string, string | null]> = [];
  scheduled: Array<{ callback: () => void; delayMs: number }> = [];
  redrawCount = 0;
  readonly platform: PlatformAdapter;

  constructor() {
    const real = platformOverLifecycleDeps({
      getJson: (url) => {
        this.computerGets.push(url);
        return Promise.resolve(this.computerListing);
      },
      postJson: () => Promise.resolve({ status: 500, body: null }),
      deleteResource: () => Promise.resolve(200),
      openEventSource: () => {
        throw new Error("no stream is opened here");
      },
    });
    const workspace: PlatformAdapter["workspace"] = Object.create(
      real.workspace,
      {
        readings: {
          value: {
            refreshAll: () => undefined,
            refresh: () => {
              this.refreshes += 1;
            },
            watch: () => () => undefined,
            subscribe: () => () => undefined,
            backupsOf: () => this.reading,
          } satisfies PlatformAdapter["workspace"]["readings"],
        },
        backupService: {
          value: Object.create(real.workspace.backupService, {
            startRun: {
              value: () => {
                this.runsStarted += 1;
                return Promise.resolve(this.startRunAnswer);
              },
            },
            setInterval: {
              value: (_workspaceId: string, seconds: number) => {
                this.intervalsSet.push(seconds);
                return Promise.resolve(this.setIntervalAnswer);
              },
            },
          }),
        },
        backupBrowser: {
          value: {
            list: (_workspaceId: string, query: BackupsListingQuery) => {
              this.listings += 1;
              this.listingQueries.push(query);
              return Promise.resolve(this.listing);
            },
            download: (
              workspaceId: string,
              snapshotId: string,
              repositoryId: string | null,
            ) => {
              this.downloadsAsked.push([workspaceId, snapshotId, repositoryId]);
              return Promise.resolve(this.download);
            },
          } satisfies PlatformAdapter["workspace"]["backupBrowser"],
        },
      },
    );
    this.platform = Object.create(real, {
      workspace: { value: workspace },
    }) as PlatformAdapter;
  }

  schedule(callback: () => void, delayMs: number): void {
    this.scheduled.push({ callback, delayMs });
  }

  redraw(): void {
    this.redrawCount += 1;
  }

  /** Run the wait the model scheduled last. */
  tick(): void {
    const next = this.scheduled.shift();
    if (next === undefined) throw new Error("nothing was scheduled");
    next.callback();
  }

  setRuns(next: BackupRuns): void {
    if (this.reading === null)
      throw new Error("the workspace gives no reading");
    this.reading = {
      ...this.reading,
      state: { ...this.reading.state, runs: next },
    };
  }

  /** Have the workspace name `seconds` as how often it backs up. */
  nameInterval(seconds: number): void {
    if (this.reading === null)
      throw new Error("the workspace gives no reading");
    this.reading = {
      ...this.reading,
      state: {
        ...this.reading.state,
        settings: { interval_seconds: seconds },
      },
    };
  }
}

afterEach(() => {
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

describe("the Backup page's model and the workspace's own account of its runs", () => {
  it("says how the runs stand without waiting for a listing", () => {
    const scene = new Scene();
    const model = new BackupSettingsModel(AGENT_ID, scene);

    expect(model.statusLine).toBe(
      `Last backup: ${new Date(LAST_SUCCESS * 1000).toLocaleString()}`,
    );
    expect(model.statusError).toBeNull();
    expect(model.isBackupRunOffered).toBe(true);
    expect(model.intervalSeconds).toBe(3600);
  });

  it("offers no backup now, and names no interval, for a workspace that says nothing of its runs or has stopped answering", () => {
    const silent = new Scene();
    silent.reading = {
      state: backupState(),
      isCurrent: true,
      storageSupplyFailure: null,
    };
    const stopped = new Scene();
    stopped.reading = { ...stopped.reading!, isCurrent: false };

    for (const scene of [silent, stopped]) {
      const model = new BackupSettingsModel(AGENT_ID, scene);
      expect(model.isBackupRunOffered).toBe(false);
      expect(model.intervalSeconds).toBeNull();
      // With no account of the runs, the line waits on the listing.
      expect(model.statusLine).toBe("Loading backup status...");
    }
  });

  it("asks for a backup, reads the workspace until that backup has ended, and then lists again", async () => {
    const scene = new Scene();
    const model = new BackupSettingsModel(AGENT_ID, scene);
    await model.loadSnapshots();

    await model.backUpNow();

    expect(scene.runsStarted).toBe(1);
    expect(model.isBackupRunning).toBe(true);
    expect(scene.scheduled[0].delayMs).toBe(BACKUP_RUN_POLL_INTERVAL_MS);

    // Still running: the workspace is read again, and the wait goes on.
    scene.setRuns(runs({ state: "RUNNING" }));
    scene.tick();
    expect(scene.refreshes).toBe(1);
    expect(model.isBackupRunning).toBe(true);

    // The backup ended: a later success than the one before the request.
    scene.setRuns(runs({ last_success_at: LAST_SUCCESS + 90 }));
    scene.tick();
    expect(model.isBackupRunning).toBe(false);
    expect(scene.scheduled).toEqual([]);
    expect(scene.listings).toBe(2);
  });

  it("takes a failure of the backup it asked for as its end too, and lists nothing again for it", async () => {
    const scene = new Scene();
    const model = new BackupSettingsModel(AGENT_ID, scene);
    await model.loadSnapshots();
    await model.backUpNow();

    scene.setRuns(
      runs({ state: "FAILING", last_failure_at: LAST_SUCCESS + 30 }),
    );
    scene.tick();

    expect(model.isBackupRunning).toBe(false);
    expect(scene.listings).toBe(1);
  });

  it("lists again once the workspace says a backup has succeeded since the list was read, and for nothing else", async () => {
    const scene = new Scene();
    const model = new BackupSettingsModel(AGENT_ID, scene);
    await model.loadSnapshots();

    model.followRuns();
    scene.setRuns(runs({ state: "RUNNING" }));
    model.followRuns();
    scene.setRuns(
      runs({ state: "FAILING", last_failure_at: LAST_SUCCESS + 30 }),
    );
    model.followRuns();
    expect(scene.listings).toBe(1);

    scene.setRuns(runs({ last_success_at: LAST_SUCCESS + 3600 }));
    model.followRuns();
    model.followRuns();
    expect(scene.listings).toBe(2);
  });

  it("lists the first backup of a workspace that had none when the list was read", async () => {
    const scene = new Scene();
    scene.setRuns(runs({ state: "NONE_YET", last_success_at: null }));
    const model = new BackupSettingsModel(AGENT_ID, scene);
    await model.loadSnapshots();

    scene.setRuns(runs());
    model.followRuns();

    expect(scene.listings).toBe(2);
  });

  it("does not list twice for a workspace whose first word on its runs comes after the list was read, nor at all once stopped", async () => {
    const scene = new Scene();
    const reading = scene.reading;
    scene.reading = null;
    const model = new BackupSettingsModel(AGENT_ID, scene);
    await model.loadSnapshots();

    scene.reading = reading;
    model.followRuns();
    expect(scene.listings).toBe(1);

    model.stop();
    scene.setRuns(runs({ last_success_at: LAST_SUCCESS + 3600 }));
    model.followRuns();
    expect(scene.listings).toBe(1);
  });

  it("reads a listing the workspace did not answer again once the workspace answers, and once only while it goes on answering", async () => {
    const scene = new Scene();
    const reading = scene.reading;
    scene.reading = null;
    scene.listing = NOT_REACHED;
    const model = new BackupSettingsModel(AGENT_ID, scene);
    await model.loadSnapshots();

    // Still silent: there is nobody to ask.
    model.followRuns();
    expect(scene.listings).toBe(1);

    scene.reading = reading;
    model.followRuns();
    expect(scene.listings).toBe(2);

    // The workspace answers its state and still not the listing: asking
    // again at every redraw would never end.
    await settle();
    expect(model.listingFailure).not.toBeNull();
    model.followRuns();
    model.followRuns();
    expect(scene.listings).toBe(2);
  });

  it("reads a listing that failed while the workspace's last word still stood, after the workspace fell silent and answered again", async () => {
    const scene = new Scene();
    const reading = scene.reading!;
    scene.listing = NOT_REACHED;
    const model = new BackupSettingsModel(AGENT_ID, scene);
    await model.loadSnapshots();

    model.followRuns();
    expect(scene.listings).toBe(1);

    scene.reading = { ...reading, isCurrent: false };
    model.followRuns();
    expect(scene.listings).toBe(1);

    scene.reading = reading;
    scene.listing = {
      ok: true,
      status: 200,
      body: { is_configured: true, snapshots: [], snapshots_total: 0 },
    };
    model.followRuns();
    await settle();
    expect(scene.listings).toBe(2);
    expect(model.listingFailure).toBeNull();
  });

  it("stops waiting for a backup that has not ended after the longest wait", async () => {
    const scene = new Scene();
    const model = new BackupSettingsModel(AGENT_ID, scene);
    await model.backUpNow();

    const polls = BACKUP_RUN_WAIT_MAX_MS / BACKUP_RUN_POLL_INTERVAL_MS;
    for (let poll = 0; poll < polls; poll += 1) scene.tick();

    expect(scene.scheduled).toEqual([]);
    // The page stops saying it asked; the workspace's own word is not touched.
    expect(model.isBackupRequested).toBe(false);
    expect(scene.listings).toBe(0);
  });

  it("says why a backup did not start, and waits for nothing", async () => {
    const scene = new Scene();
    scene.startRunAnswer = REFUSED;
    const model = new BackupSettingsModel(AGENT_ID, scene);

    await model.backUpNow();

    expect(model.isBackupRunning).toBe(false);
    expect(model.backupRunError?.message).toBe(
      "Could not start a backup of this workspace.",
    );
    expect(scene.scheduled).toEqual([]);
  });

  it("writes the interval a page chose, and says why one was not taken", async () => {
    const scene = new Scene();
    const model = new BackupSettingsModel(AGENT_ID, scene);

    await model.changeInterval(21_600);
    expect(scene.intervalsSet).toEqual([21_600]);
    expect(model.intervalError).toBeNull();
    expect(model.isIntervalPending).toBe(false);

    scene.setIntervalAnswer = {
      ...REFUSED,
      body: {
        error: "Could not change how often this workspace backs up.",
        code: "INVALID_SETTINGS",
      },
    };
    await model.changeInterval(5);
    expect(model.intervalError?.message).toBe(
      "Could not change how often this workspace backs up.",
    );
    // A change that was not taken leaves the workspace's own interval.
    expect(model.intervalSeconds).toBe(3600);
  });

  it("names the interval a page chose until the workspace names it, and the workspace's own from then on", async () => {
    const scene = new Scene();
    const model = new BackupSettingsModel(AGENT_ID, scene);

    const changing = model.changeInterval(21_600);
    expect(model.isIntervalPending).toBe(true);
    expect(model.intervalSeconds).toBe(21_600);
    await changing;
    // The workspace was not read again yet, and still names the old one.
    model.followSettings();
    expect(model.intervalSeconds).toBe(21_600);

    scene.nameInterval(21_600);
    model.followSettings();
    expect(model.intervalSeconds).toBe(21_600);

    // Another client set the old interval again: it is the workspace's word.
    scene.nameInterval(3600);
    model.followSettings();
    expect(model.intervalSeconds).toBe(3600);
  });

  it("asks this computer whether the backups a workspace listed itself can be restored from here only", async () => {
    const scene = new Scene();
    scene.computerListing = {
      is_configured: true,
      is_restorable_from_this_device_only: true,
      snapshots: [],
    };
    const model = new BackupSettingsModel(AGENT_ID, scene);

    await model.loadSnapshots();
    await settle();

    expect(scene.computerGets).toEqual([
      `/api/v1/workspaces/${AGENT_ID}/backups?limit=1`,
    ]);
    expect(model.isRestorableFromThisDeviceOnly).toBe(true);
  });

  it("holds no answer on whether storage of the user's own needs a master password until this computer has given one", async () => {
    const scene = new Scene();
    scene.computerListing = {
      is_configured: true,
      is_master_password_needed_for_own_storage: true,
      snapshots: [],
    };
    const model = new BackupSettingsModel(AGENT_ID, scene);
    expect(model.isMasterPasswordNeededForOwnStorage).toBeNull();

    await model.loadSnapshots();
    await settle();

    expect(model.isMasterPasswordNeededForOwnStorage).toBe(true);
  });

  it("takes this computer's own listing at its word on where the backups can be restored from", async () => {
    const scene = new Scene();
    scene.listing = {
      ok: true,
      status: 200,
      body: {
        is_configured: true,
        is_restorable_from_this_device_only: true,
        is_master_password_needed_for_own_storage: false,
        snapshots: [],
        snapshots_total: 0,
      },
    };
    const model = new BackupSettingsModel(AGENT_ID, scene);

    await model.loadSnapshots();
    await settle();

    expect(scene.computerGets).toEqual([]);
    expect(model.isRestorableFromThisDeviceOnly).toBe(true);
  });

  it("asks nobody where the backups can be restored from on a platform that reads them from the workspace alone", async () => {
    const scene = new Scene();
    const model = new BackupSettingsModel(AGENT_ID, {
      platform: withoutComputer(scene.platform),
      schedule: (callback, delayMs) => scene.schedule(callback, delayMs),
      redraw: () => scene.redraw(),
    });

    await model.loadSnapshots();
    await settle();

    expect(scene.computerGets).toEqual([]);
    expect(model.isRestorableFromThisDeviceOnly).toBe(false);
  });

  it("keeps why a listing was not answered, and the code it carried", async () => {
    const scene = new Scene();
    scene.listing = {
      ok: false,
      status: 409,
      body: {
        error:
          "This workspace is on a version from before it could be changed from the web.",
        code: "NEEDS_DESKTOP_UPDATE",
      },
      answeredBy: "upstream",
    };
    const model = new BackupSettingsModel(AGENT_ID, scene);

    await model.loadSnapshots();

    expect(model.listingFailureCode).toBe("NEEDS_DESKTOP_UPDATE");
    expect(model.listingFailure?.message).toContain("from before it could");
  });
});

describe("the backup history page's model", () => {
  it("reads its page again once the workspace says a backup has succeeded since it was read", async () => {
    const scene = new Scene();
    const model = new BackupHistoryModel(AGENT_ID, scene);
    await model.loadPage();
    const listedAtFirst = scene.listings;

    model.followRuns();
    scene.setRuns(
      runs({ state: "FAILING", last_failure_at: LAST_SUCCESS + 30 }),
    );
    model.followRuns();
    expect(scene.listings).toBe(listedAtFirst);

    scene.setRuns(runs({ last_success_at: LAST_SUCCESS + 3600 }));
    model.followRuns();
    model.followRuns();
    expect(scene.listings).toBe(listedAtFirst + 1);
  });

  it("asks this computer for the previous destinations a workspace's own listing does not name", async () => {
    const scene = new Scene();
    const previous = {
      archive_id: "20260101T000000Z",
      archived_at: "2026-01-01T00:00:00Z",
      snapshots: [{ snapshot_id: "old-1", time: "2025-12-31T00:00:00Z" }],
    };
    scene.computerListing = {
      is_configured: true,
      snapshots: [],
      previous_repositories: [previous],
    };
    const model = new BackupHistoryModel(AGENT_ID, scene);

    await model.loadPage();
    await settle();

    expect(scene.listingQueries).toEqual([
      { limit: BACKUP_HISTORY_PAGE_SIZE, offset: 0, includePrevious: true },
    ]);
    expect(scene.computerGets).toEqual([
      `/api/v1/workspaces/${AGENT_ID}/backups?limit=1&include_previous=1`,
    ]);
    expect(model.previousRepositories).toEqual([previous]);
  });

  it("asks nobody for previous destinations on a platform that reads backups from the workspace alone", async () => {
    const scene = new Scene();
    const model = new BackupHistoryModel(AGENT_ID, {
      platform: withoutComputer(scene.platform),
      schedule: (callback, delayMs) => scene.schedule(callback, delayMs),
      redraw: () => scene.redraw(),
    });

    await model.loadPage();
    await settle();

    expect(scene.listingQueries).toEqual([
      { limit: BACKUP_HISTORY_PAGE_SIZE, offset: 0, includePrevious: false },
    ]);
    expect(scene.computerGets).toEqual([]);
    expect(model.previousRepositories).toEqual([]);
  });
});

describe("downloading one backup", () => {
  it("loads the address a platform names in a frame nobody sees", async () => {
    const scene = new Scene();
    scene.download = {
      kind: "FRAME",
      url: "https://shell.example/api/workspace/backups/export?export=e1",
    };

    const started = await downloadSnapshotExport(
      AGENT_ID,
      "snap-1",
      null,
      scene.platform,
    );

    expect(started).toEqual({ isStarted: true });
    const frame = document.querySelector("iframe");
    expect(frame?.src).toBe(
      "https://shell.example/api/workspace/backups/export?export=e1",
    );
    expect(frame?.hidden).toBe(true);
    expect(scene.downloadsAsked).toEqual([[AGENT_ID, "snap-1", null]]);
  });

  it("keeps the frame while a workspace may still be preparing the zip's first bytes", async () => {
    vi.useFakeTimers();
    try {
      const scene = new Scene();
      const tenMinutesMs = 600_000;

      await downloadSnapshotExport(AGENT_ID, "snap-1", null, scene.platform);

      vi.advanceTimersByTime(tenMinutesMs);
      expect(document.querySelectorAll("iframe")).toHaveLength(1);
      vi.advanceTimersByTime(DOWNLOAD_FRAME_LIFETIME_MS - tenMinutesMs);
      expect(document.querySelectorAll("iframe")).toHaveLength(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it("tells the page of a frame that was answered a page, which is a download with nothing to send", async () => {
    const scene = new Scene();
    const failures: string[] = [];

    await downloadSnapshotExport(
      AGENT_ID,
      "snap-1",
      null,
      scene.platform,
      (message) => failures.push(message),
    );
    expect(failures).toEqual([]);
    document.querySelector("iframe")?.dispatchEvent(new Event("load"));

    expect(failures).toEqual([DOWNLOAD_NOT_PREPARED_SENTENCE]);
    expect(document.querySelector("iframe")).toBeNull();
  });

  it("saves the file a platform hands it, under the name the response gives", async () => {
    const scene = new Scene();
    scene.download = {
      kind: "FILE",
      response: new Response("zip bytes", {
        headers: { "Content-Disposition": 'attachment; filename="alpha.zip"' },
      }),
    };
    const saved: string[] = [];
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:made");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      saved.push(this.download);
    });

    const started = await downloadSnapshotExport(
      AGENT_ID,
      "snap-1",
      "archive-7",
      scene.platform,
    );

    expect(started).toEqual({ isStarted: true });
    expect(saved).toEqual(["alpha.zip"]);
    expect(scene.downloadsAsked).toEqual([[AGENT_ID, "snap-1", "archive-7"]]);
  });

  it.each([
    ["EXPORT_RUNNING", "Another download of this workspace's backups"],
    ["BACKUP_OPERATION_RUNNING", "Another backup task is running"],
    ["NO_ROOM_TO_EXPORT", "too little free disk"],
    ["UNKNOWN_SNAPSHOT", "no longer kept"],
    ["BACKUPS_NOT_CONFIGURED", "Backups are turned off"],
  ])("words the refusal %s for the row", async (code, sentence) => {
    const scene = new Scene();
    scene.download = {
      kind: "FAILED",
      failure: {
        ok: false,
        status: 409,
        body: { error: "Could not prepare a download.", code },
        answeredBy: "upstream",
      },
    };

    const started = await downloadSnapshotExport(
      AGENT_ID,
      "snap-1",
      null,
      scene.platform,
    );

    expect(started.isStarted).toBe(false);
    expect(started.isStarted ? "" : started.message).toContain(sentence);
    expect(document.querySelector("iframe")).toBeNull();
  });

  it("says the refusal's own sentence for a code it does not know, and a general one for no answer", async () => {
    const scene = new Scene();
    scene.download = {
      kind: "FAILED",
      failure: {
        ok: false,
        status: 409,
        body: {
          error:
            "A backup at a workspace's previous storage is downloaded elsewhere.",
          code: "MANAGED_FROM_DESKTOP",
        },
      },
    };
    const refused = await downloadSnapshotExport(
      AGENT_ID,
      "snap-1",
      "archive-7",
      scene.platform,
    );
    scene.download = {
      kind: "FAILED",
      failure: { ok: false, status: 0, body: null, answeredBy: "nobody" },
    };
    const unanswered = await downloadSnapshotExport(
      AGENT_ID,
      "snap-1",
      null,
      scene.platform,
    );

    expect(refused).toEqual({
      isStarted: false,
      message:
        "A backup at a workspace's previous storage is downloaded elsewhere.",
    });
    expect(unanswered).toEqual({
      isStarted: false,
      message: "Could not download this backup.",
    });
  });
});
