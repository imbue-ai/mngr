// What the pages say of a workspace's backups, drawn from the workspace's own
// account of them: where they go, how the setup of that destination stands,
// and whether another backup task is running in the workspace.
//
// The workspace sets its backups up itself and tries a failed setup again, so
// nothing here offers to run one: a page says what is true and when the
// workspace next tries.

import {
  backupLeaseSentence,
  isBackupStorageSignInNeeded,
} from "../platform/workspace/backups";
import type { BackupRuns, BackupState } from "../platform/workspace/backups";
import type { BackupReading } from "../platform/workspace/readings";
import type { UserFacingError } from "./errors";

export const BACKUPS_NOT_RUNNING_LABEL = "Backups not running";

export const STORAGE_QUOTA_SENTENCE =
  "Your Imbue Cloud plan has no room for this workspace's backups.";

export const STORAGE_SIGN_IN_SENTENCE =
  "Backing up to Imbue Cloud needs this workspace's account to be signed in.";

/** Where the workspace's backups go, in a sentence. */
export function backupDestinationSentence(state: BackupState): string {
  if (state.destination === "IMBUE_CLOUD")
    return "This workspace's backups are kept in Imbue Studio's storage.";
  if (state.destination === "OWN_STORAGE")
    return state.repository === ""
      ? "This workspace's backups are kept in storage of your own."
      : `This workspace's backups are kept in storage of your own (${state.repository}).`;
  return "Backups are turned off for this workspace.";
}

/** Whether the workspace says its backups go to Imbue Cloud's storage: the
 * one place the backups of a destroyed workspace are kept for a time and then
 * deleted. A workspace that has not said where they go is not said to. */
export function isBackedUpToImbueCloud(reading: BackupReading | null): boolean {
  return reading !== null && reading.state.destination === "IMBUE_CLOUD";
}

/** Whether a workspace has no backups because none were asked for.
 * `isConfiguredHere` is whether this computer holds a copy of the
 * workspace's backup credentials, which follows the workspace's own a little
 * later: a workspace that names a destination and has no copy here yet is
 * not turned off, and says how its setup stands itself. */
export function isBackupsTurnedOff(
  isConfiguredHere: boolean,
  reading: BackupReading | null,
): boolean {
  if (isConfiguredHere) return false;
  return reading === null || reading.state.destination === "NONE";
}

/** How a page tells that a workspace's backups are not running. */
export interface BackupSetupProblem {
  error: UserFacingError;
  /** Off for what is nobody's bug: a plan with no room, a workspace under no
   * account, an account that has to sign in again, and storage that is
   * being supplied. */
  isBugReportOffered: boolean;
}

/** The time of day an instant falls at, for a sentence. */
function clockTimeOf(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit",
  });
}

/** Why a workspace that awaits storage has none yet. */
function awaitingStorageProblem(reading: BackupReading): BackupSetupProblem {
  const { state, storageSupplyFailure } = reading;
  const details = state.setup.detail;
  if (state.destination === "OWN_STORAGE")
    return {
      error: {
        message:
          "This workspace's backups aren't running: your storage no longer accepts its credentials. " +
          '*Enter them again under "Change storage location".*',
        details,
      },
      isBugReportOffered: false,
    };
  if (storageSupplyFailure?.outcome === "NO_ROOM")
    return {
      error: {
        message: `This workspace's backups aren't running. ${STORAGE_QUOTA_SENTENCE}`,
        details: storageSupplyFailure.detail,
      },
      isBugReportOffered: false,
    };
  if (storageSupplyFailure?.outcome === "NO_ACCOUNT")
    return {
      error: {
        message:
          "This workspace's backups aren't running: backing up to Imbue Cloud needs the workspace's account to be signed in here.",
        details,
      },
      isBugReportOffered: false,
    };
  if (storageSupplyFailure === null)
    return {
      error: {
        // Nothing is being got for a workspace that has stopped answering.
        message: reading.isCurrent
          ? "This workspace's backups aren't running yet: it is waiting for its backup storage, which Imbue Studio is getting for it."
          : "This workspace's backups aren't running yet: it is waiting for its backup storage.",
        details,
      },
      isBugReportOffered: false,
    };
  // The cause the page's own Save names too: trying again mends nothing
  // until the account has signed in, and nothing tries the moment it has, so
  // the sentence says how long the next attempt may take.
  if (
    storageSupplyFailure.outcome === "REQUEST_FAILED" &&
    isBackupStorageSignInNeeded(storageSupplyFailure.failure)
  )
    return {
      error: {
        message: `This workspace's backups aren't running. ${STORAGE_SIGN_IN_SENTENCE} *Sign in again*, and Imbue Studio tries again within a few minutes.`,
        details: `HTTP ${storageSupplyFailure.failure.status}`,
      },
      isBugReportOffered: false,
    };
  const supplyDetails =
    storageSupplyFailure.outcome === "REQUEST_FAILED"
      ? `HTTP ${storageSupplyFailure.failure.status}`
      : storageSupplyFailure.detail;
  // Nothing is tried again for a workspace that has stopped answering.
  if (!reading.isCurrent)
    return {
      error: {
        message:
          "This workspace's backups aren't running yet: it is waiting for its backup storage.",
        details: supplyDetails,
      },
      isBugReportOffered: false,
    };
  return {
    error: {
      message:
        "This workspace's backups aren't running: Imbue Studio couldn't get its backup storage, and will try again.",
      details: supplyDetails,
    },
    // Another backup task holding the workspace's lease is no fault to report.
    isBugReportOffered: storageSupplyFailure.outcome !== "LEASE_HELD",
  };
}

/** What a page says of a setup that left the workspace's backups not
 * running; null for a setup that is under way, ready, or not asked for. A
 * workspace that has stopped answering is told as it last stood, without
 * what was going on then: the storage being got for it, the time of its
 * next try. */
export function backupSetupProblem(
  reading: BackupReading,
): BackupSetupProblem | null {
  const { setup } = reading.state;
  if (setup.state === "AWAITING_STORAGE") return awaitingStorageProblem(reading);
  if (setup.state !== "FAILED") return null;
  return {
    error: {
      message:
        setup.retry_at === null || !reading.isCurrent
          ? "This workspace's backups aren't running: it couldn't set them up, and will try again."
          : `This workspace's backups aren't running: it couldn't set them up, and tries again at ${clockTimeOf(setup.retry_at)}.`,
      details: setup.detail,
    },
    isBugReportOffered: true,
  };
}

/** What a workspace's backups are doing, in a line, from its own account of
 * its runs. A state that has a notice of its own (`backupRunsProblem`) reads
 * here as the last backup that worked, or as nothing. */
export function backupRunsLine(runs: BackupRuns): string {
  if (runs.state === "RUNNING") return "Backing up now...";
  if (runs.last_success_at !== null)
    return `Last backup: ${new Date(runs.last_success_at * 1000).toLocaleString()}`;
  if (runs.state === "NONE_YET")
    return "No backup yet. The first backup runs soon.";
  return "";
}

/** What a page says of backup runs that are not succeeding; null while they
 * are, and for a workspace that has stopped answering, whose last word says
 * nothing of now. */
export function backupRunsProblem(
  reading: BackupReading,
): BackupSetupProblem | null {
  const runs = reading.isCurrent ? reading.state.runs : null;
  if (runs === null) return null;
  if (runs.state === "OUT_OF_STORAGE")
    return {
      error: {
        message: `This workspace's backups aren't running. ${STORAGE_QUOTA_SENTENCE}`,
        details: runs.failure_detail,
      },
      isBugReportOffered: false,
    };
  if (runs.state === "FAILING")
    return {
      error: {
        message:
          "This workspace's backups are failing. It tries again at its next backup.",
        details: runs.failure_detail,
      },
      isBugReportOffered: true,
    };
  if (runs.state === "STALE")
    return {
      error: {
        message:
          runs.last_success_at === null
            ? "This workspace's backups are on, and it has not backed up yet."
            : `This workspace has not backed up since ${new Date(runs.last_success_at * 1000).toLocaleString()}.`,
        details: "",
      },
      isBugReportOffered: true,
    };
  return null;
}

/** Whether the workspace is setting its backups up right now. A workspace
 * that has stopped answering is not known to be: the setup it last named may
 * have ended since. */
export function isBackupSetupUnderWay(reading: BackupReading | null): boolean {
  return (
    reading !== null &&
    reading.isCurrent &&
    reading.state.setup.state === "INITIALIZING"
  );
}

/** What another backup task running in the workspace is, in a sentence; null
 * when none is known to be. The workspace's own setup is told as the setup
 * it is. A workspace that has stopped answering is not known to be running
 * the task it last named. Whether a lease has run out is the workspace's to
 * say, which answers none that has: this window's clock may not agree with
 * the one the lease's times are on. */
export function backupTaskSentence(reading: BackupReading | null): string | null {
  if (reading === null || !reading.isCurrent) return null;
  const { lease } = reading.state;
  if (lease === null || lease.holder === "setup") return null;
  return backupLeaseSentence(lease);
}

/** What a workspace's card says of backups that are not running. */
export interface BackupBadge {
  label: string;
  tooltip: string;
}

/** The badge of a workspace whose backups are not running; null for every
 * other workspace. */
export function backupBadgeFor(reading: BackupReading | null): BackupBadge | null {
  if (reading === null) return null;
  const problem = backupSetupProblem(reading) ?? backupRunsProblem(reading);
  if (problem === null) return null;
  return {
    label: BACKUPS_NOT_RUNNING_LABEL,
    // The sentence's emphasis marks are for a notice, which draws them.
    tooltip: problem.error.message.replaceAll("*", ""),
  };
}
