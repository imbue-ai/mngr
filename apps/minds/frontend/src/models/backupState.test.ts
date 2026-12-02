import { describe, expect, it } from "vitest";
import {
  awaitingStorageState,
  backupState,
  heldLease,
} from "../platform/workspace/backups.testing";
import type { BackupReading } from "../platform/workspace/readings";
import type { BackupRuns } from "../platform/workspace/backups";
import {
  backupBadgeFor,
  backupDestinationSentence,
  backupRunsLine,
  backupRunsProblem,
  backupSetupProblem,
  backupTaskSentence,
  isBackupSetupUnderWay,
} from "./backupState";

function reading(
  state = backupState(),
  storageSupplyFailure: BackupReading["storageSupplyFailure"] = null,
): BackupReading {
  return { state, isCurrent: true, storageSupplyFailure };
}

const FAILED = backupState({
  is_configured: false,
  setup: {
    state: "FAILED",
    detail: "restic init failed (exit 1): permission denied",
    retry_at: 1_800_000_120,
  },
});

describe("where a workspace's backups go", () => {
  it("is said for each destination, with the repository of storage of the user's own", () => {
    expect(backupDestinationSentence(backupState())).toBe(
      "This workspace's backups are kept in Imbue Studio's storage.",
    );
    expect(
      backupDestinationSentence(
        backupState({ destination: "OWN_STORAGE", repository: "s3:mine" }),
      ),
    ).toBe("This workspace's backups are kept in storage of your own (s3:mine).");
    expect(
      backupDestinationSentence(
        backupState({ destination: "OWN_STORAGE", repository: "" }),
      ),
    ).toBe("This workspace's backups are kept in storage of your own.");
    expect(
      backupDestinationSentence(backupState({ destination: "NONE" })),
    ).toBe("Backups are turned off for this workspace.");
  });
});

describe("a setup that left the backups not running", () => {
  it("is none for a setup that is ready, under way, or was never asked for", () => {
    expect(backupSetupProblem(reading())).toBeNull();
    expect(
      backupSetupProblem(
        reading(backupState({ setup: { state: "INITIALIZING" } })),
      ),
    ).toBeNull();
    expect(
      backupSetupProblem(
        reading(
          backupState({ destination: "NONE", setup: { state: "NONE" } }),
        ),
      ),
    ).toBeNull();
  });

  it("says what failed, and when the workspace tries again", () => {
    const problem = backupSetupProblem(reading(FAILED));
    const tryAgainAt = new Date(1_800_000_120_000).toLocaleTimeString([], {
      hour: "numeric",
      minute: "2-digit",
    });

    expect(problem).toEqual({
      error: {
        message: `This workspace's backups aren't running: it couldn't set them up, and tries again at ${tryAgainAt}.`,
        details: "restic init failed (exit 1): permission denied",
      },
      isBugReportOffered: true,
    });
  });

  it("says that a failed setup is tried again when the workspace names no time", () => {
    expect(
      backupSetupProblem(
        reading(backupState({ setup: { state: "FAILED", retry_at: null } })),
      )?.error.message,
    ).toBe(
      "This workspace's backups aren't running: it couldn't set them up, and will try again.",
    );
  });

  it("says neither a time of the next try nor that storage is on its way for a workspace that has stopped answering", () => {
    const failed = backupSetupProblem({ ...reading(FAILED), isCurrent: false });
    const awaiting = backupSetupProblem({
      ...reading(awaitingStorageState()),
      isCurrent: false,
    });

    expect(failed?.error.message).toBe(
      "This workspace's backups aren't running: it couldn't set them up, and will try again.",
    );
    expect(awaiting?.error.message).toBe(
      "This workspace's backups aren't running yet: it is waiting for its backup storage.",
    );
  });

  it("says nothing of another try at the storage for a workspace that has stopped answering", () => {
    const problem = backupSetupProblem({
      ...reading(awaitingStorageState(), {
        outcome: "WORKSPACE_FAILED",
        reach: "NOT_REACHED",
        detail: "Failed to fetch",
      }),
      isCurrent: false,
    });

    expect(problem?.error).toEqual({
      message:
        "This workspace's backups aren't running yet: it is waiting for its backup storage.",
      details: "Failed to fetch",
    });
    expect(problem?.isBugReportOffered).toBe(false);
  });

  it("says that storage is on its way while this window has not failed to get it", () => {
    const problem = backupSetupProblem(reading(awaitingStorageState()));

    expect(problem?.error.message).toContain(
      "it is waiting for its backup storage, which Imbue Studio is getting for it",
    );
    expect(problem?.isBugReportOffered).toBe(false);
  });

  it.each([
    [
      "a plan with no room",
      { outcome: "NO_ROOM", detail: "nothing left to delete" } as const,
      "Your Imbue Cloud plan has no room for this workspace's backups.",
      false,
    ],
    [
      "a workspace whose account is not signed in",
      { outcome: "NO_ACCOUNT" } as const,
      "needs the workspace's account to be signed in here",
      false,
    ],
    [
      "an account whose sign-in Imbue Cloud rejected, with how soon after a sign-in the storage is asked for again",
      {
        outcome: "REQUEST_FAILED",
        failure: {
          ok: false,
          status: 409,
          body: { error: "Sign in again.", code: "SESSION_REJECTED" },
          answeredBy: "backend",
        },
      } as const,
      "Backing up to Imbue Cloud needs this workspace's account to be signed in. *Sign in again*, and Imbue Studio tries again within a few minutes.",
      false,
    ],
    [
      "a request for the storage that failed any other way",
      {
        outcome: "REQUEST_FAILED",
        failure: {
          ok: false,
          status: 500,
          body: { detail: "boom" },
          answeredBy: "upstream",
        },
      } as const,
      "Imbue Studio couldn't get its backup storage, and will try again.",
      true,
    ],
    [
      "a workspace that did not take the storage",
      {
        outcome: "WORKSPACE_FAILED",
        reach: "NOT_REACHED",
        detail: "Failed to fetch",
      } as const,
      "Imbue Studio couldn't get its backup storage, and will try again.",
      true,
    ],
    [
      "a workspace whose backup lease another task held throughout",
      {
        outcome: "LEASE_HELD",
        lease: null,
        detail: "The backup lease is held by restore.",
      } as const,
      "Imbue Studio couldn't get its backup storage, and will try again.",
      false,
    ],
  ])(
    "says why the storage was not supplied for %s",
    (_name, failure, sentence, isBugReportOffered) => {
      const problem = backupSetupProblem(
        reading(awaitingStorageState(), failure),
      );

      expect(problem?.error.message).toContain(sentence);
      expect(problem?.isBugReportOffered).toBe(isBugReportOffered);
    },
  );

  it("asks for storage of the user's own again, which nobody else can supply", () => {
    const problem = backupSetupProblem(
      reading({ ...awaitingStorageState(), destination: "OWN_STORAGE" }),
    );

    expect(problem?.error.message).toContain(
      "your storage no longer accepts its credentials",
    );
    expect(problem?.isBugReportOffered).toBe(false);
  });
});

describe("what a workspace's card says of its backups", () => {
  it("is that they are not running, for a setup that failed or awaits storage", () => {
    for (const state of [FAILED, awaitingStorageState()]) {
      const badge = backupBadgeFor(reading(state));

      expect(badge?.label).toBe("Backups not running");
      expect(badge?.tooltip).toContain("This workspace's backups aren't running");
      expect(badge?.tooltip).not.toContain("*");
    }
  });

  it("is nothing for a workspace whose backups run, are being set up, or were never read", () => {
    expect(backupBadgeFor(reading())).toBeNull();
    expect(
      backupBadgeFor(
        reading(backupState({ setup: { state: "INITIALIZING" } })),
      ),
    ).toBeNull();
    expect(backupBadgeFor(null)).toBeNull();
  });
});

describe("another backup task running in the workspace", () => {
  it("is named by what holds the backup lease", () => {
    const held = (holder: string) =>
      backupTaskSentence(reading(backupState({ lease: heldLease(holder) })));

    expect(held("restore")).toBe("A restore is running in this workspace.");
    expect(held("backup-service-update")).toBe(
      "This workspace's backup software is being updated.",
    );
    expect(held("store-migration")).toBe(
      "This workspace's backups are being moved to new storage.",
    );
    expect(held("a-later-program")).toBe(
      "Another backup task is running in this workspace.",
    );
  });

  it("is none when nobody holds the lease, and for the workspace's own setup", () => {
    expect(backupTaskSentence(reading())).toBeNull();
    expect(backupTaskSentence(null)).toBeNull();
    expect(
      backupTaskSentence(reading(backupState({ lease: heldLease("setup") }))),
    ).toBeNull();
  });

  it("is named from a lease the workspace answers, whatever this window's clock says of its end", () => {
    // By a clock that runs ahead of the workspace's, this lease ran out long ago.
    const restoring = reading(
      backupState({
        lease: { holder: "restore", taken_at: 1, expires_at: 601 },
      }),
    );

    expect(backupTaskSentence(restoring)).toBe(
      "A restore is running in this workspace.",
    );
  });

  it("is none for a workspace that has stopped answering since it named the task", () => {
    const restoring = reading(backupState({ lease: heldLease("restore") }));

    expect(backupTaskSentence({ ...restoring, isCurrent: false })).toBeNull();
  });
});

describe("a setup under way", () => {
  it("is one the workspace reads as initializing", () => {
    expect(
      isBackupSetupUnderWay(
        reading(backupState({ setup: { state: "INITIALIZING" } })),
      ),
    ).toBe(true);
    expect(isBackupSetupUnderWay(reading())).toBe(false);
    expect(isBackupSetupUnderWay(null)).toBe(false);
  });

  it("is none for a workspace that has stopped answering since it read as initializing", () => {
    const initializing = reading(
      backupState({ setup: { state: "INITIALIZING" } }),
    );

    expect(isBackupSetupUnderWay({ ...initializing, isCurrent: false })).toBe(
      false,
    );
  });
});

describe("how a workspace's backup runs stand", () => {
  const LAST_SUCCESS = 1_800_000_000;
  const lastSuccessText = new Date(LAST_SUCCESS * 1000).toLocaleString();

  function runs(overrides: Partial<BackupRuns> = {}): BackupRuns {
    return {
      state: "UP_TO_DATE",
      last_success_at: LAST_SUCCESS,
      last_failure_at: null,
      failure_detail: "",
      ...overrides,
    };
  }

  it("says a backup is being taken, when the last one worked, or that none has yet", () => {
    expect(backupRunsLine(runs({ state: "RUNNING" }))).toBe("Backing up now...");
    expect(backupRunsLine(runs())).toBe(`Last backup: ${lastSuccessText}`);
    expect(
      backupRunsLine(runs({ state: "NONE_YET", last_success_at: null })),
    ).toBe("No backup yet. The first backup runs soon.");
  });

  it("keeps saying when the last backup worked while the runs are failing, and says nothing where none ever did", () => {
    expect(backupRunsLine(runs({ state: "FAILING" }))).toBe(
      `Last backup: ${lastSuccessText}`,
    );
    expect(
      backupRunsLine(runs({ state: "FAILING", last_success_at: null })),
    ).toBe("");
  });

  it("is no problem while backups succeed, are being taken, or are yet to be", () => {
    for (const state of ["UP_TO_DATE", "RUNNING", "NONE_YET"] as const)
      expect(
        backupRunsProblem(reading(backupState({ runs: runs({ state }) }))),
      ).toBeNull();
    expect(backupRunsProblem(reading(backupState({ runs: null })))).toBeNull();
  });

  it("says that backups are failing, with what the workspace said of the failure", () => {
    const problem = backupRunsProblem(
      reading(
        backupState({
          runs: runs({
            state: "FAILING",
            failure_detail: "restic backup failed (exit 1): connection reset",
          }),
        }),
      ),
    );

    expect(problem?.error.message).toContain("backups are failing");
    expect(problem?.error.details).toBe(
      "restic backup failed (exit 1): connection reset",
    );
    expect(problem?.isBugReportOffered).toBe(true);
  });

  it("says the plan has no room, and offers no bug report for it", () => {
    const problem = backupRunsProblem(
      reading(backupState({ runs: runs({ state: "OUT_OF_STORAGE" }) })),
    );

    expect(problem?.error.message).toContain("no room");
    expect(problem?.isBugReportOffered).toBe(false);
  });

  it("says since when a workspace has not backed up, or that it never has", () => {
    expect(
      backupRunsProblem(
        reading(backupState({ runs: runs({ state: "STALE" }) })),
      )?.error.message,
    ).toBe(`This workspace has not backed up since ${lastSuccessText}.`);
    expect(
      backupRunsProblem(
        reading(
          backupState({
            runs: runs({ state: "STALE", last_success_at: null }),
          }),
        ),
      )?.error.message,
    ).toBe("This workspace's backups are on, and it has not backed up yet.");
  });

  it("names no problem from a workspace that has stopped answering", () => {
    expect(
      backupRunsProblem({
        state: backupState({ runs: runs({ state: "FAILING" }) }),
        isCurrent: false,
        storageSupplyFailure: null,
      }),
    ).toBeNull();
  });

  it("puts the badge on a card from the first failed backup, and for a setup's own problem before a run's", () => {
    expect(
      backupBadgeFor(
        reading(backupState({ runs: runs({ state: "FAILING" }) })),
      )?.label,
    ).toBe("Backups not running");
    expect(
      backupBadgeFor(reading(backupState({ runs: runs({ state: "STALE" }) })))
        ?.tooltip,
    ).toContain("has not backed up since");
    expect(backupBadgeFor(reading(backupState({ runs: runs() })))).toBeNull();
    expect(
      backupBadgeFor(
        reading({ ...FAILED, runs: runs({ state: "FAILING" }) }),
      )?.tooltip,
    ).toContain("couldn't set them up");
  });
});
