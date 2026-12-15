// Lifecycle-surface models (tranche T4): backup history + tracked backup
// operations, the destroy detail driver, recently-destroyed rows, and the
// recovery driver.
//
// This is the consolidation of three overlapping legacy modules
// (backup_operation_ui.js, backup_table.js, workspace_backup_history.js /
// workspace_backups.js): ONE operation controller drives the tracked
// per-workspace backup operation wherever it is observed from, and the
// history model is a plain paginated fetch. Status/log polling stays on the
// existing /api/v1 operation resources; the transient op-log streams remain
// SSE by design (they die with the operation).
//
// Everything network- or timer-shaped is injected so vitest drives the state
// machines synchronously; pages construct with the browser defaults.

import { askComputer, computerFor } from "../platform/adapter";
import type { PlatformAdapter } from "../platform/adapter";
import { getPlatform } from "../platform/current";
import { MAX_CONSECUTIVE_POLL_FAILURES } from "../platform/lifecycle/operation";
import type {
  Operation,
  OperationOptions,
  OperationProgress,
  StartedOperation,
} from "../platform/lifecycle/operation";
import type {
  RecoveryEnd,
  RecoveryStep,
} from "../platform/lifecycle/recovery";
import type {
  DestroyEnd,
  DestroyStep,
} from "../platform/lifecycle/workspaces";
import { outcomeOf } from "../platform/result";
import type { ClientResult } from "../platform/result";
import type { EventSourceLike } from "../platform/streams";
import type {
  BackupChangeEnd,
  BackupChangeStep,
} from "../platform/workspace/backupService";
import {
  BACKUPS_NOT_CONFIGURED_CODE,
  BACKUP_DESTINATION_INVALID_CODE,
  BACKUP_OPERATION_RUNNING_CODE,
  BACKUP_STORAGE_REQUEST_FAILED_CODE,
  BACKUP_STORAGE_SIGN_IN_NEEDED_CODE,
  BACKUP_WORKSPACE_UNREACHED_CODE,
  EXPORT_RUNNING_CODE,
  NO_ROOM_TO_EXPORT_CODE,
  UNKNOWN_SNAPSHOT_CODE,
} from "../platform/workspace/backups";
import type { BackupRuns } from "../platform/workspace/backups";
import type { BackupReading } from "../platform/workspace/readings";
import { NEWER_WORKSPACE_CODE } from "../platform/workspace/refusals";
import { NEWER_WORKSPACE_SENTENCE } from "../platform/workspace/routes";
import {
  STORAGE_QUOTA_SENTENCE,
  STORAGE_SIGN_IN_SENTENCE,
  backupRunsLine,
  isBackupsTurnedOff,
} from "./backupState";
import {
  NO_RESPONSE_SENTENCE,
  TextResponseBody,
  asSentence,
  errorCodeFromBody,
  errorFromResponse,
  errorMessageFromBody,
  errorFromSentenceResponse,
  fallbackErrorSentence,
  operationKindFromBody,
  refusalDetailFromBody,
  responseDetails,
} from "./errors";
import type {
  RefusalNotice,
  RequestOutcome,
  RequestResult,
  ResponseBody,
  UserFacingError,
} from "./errors";
import type { BackupOperationStatusResponse, WorkspaceBackupsResponse } from "../generated/ui";
import type { EnvironmentCondition, RecoveryFailureCause, RecoveryKind } from "./health";
import { isReconnectNeeded, reconnectError } from "./reconnect";
import { destroyDispatchFailureFor } from "./workspaceOptions";
import type { DestroyRefusal } from "./workspaceOptions";

export const BACKUP_HISTORY_PAGE_SIZE = 15;

const OPERATION_POLL_INTERVAL_MS = 2000;

// A status read answers null for a non-2xx and for no response alike, so a
// permanently broken status endpoint (e.g. a 404) would otherwise keep the
// "Working..." state alive forever. The run of consecutive nulls is bounded
// (~5 minutes at the 2s operation cadence), and the poll then declared lost.
export { MAX_CONSECUTIVE_POLL_FAILURES };

export interface BackupSnapshot {
  snapshot_id: string;
  time: string;
  tags?: string[];
}

export type { EventSourceLike };

export interface LifecycleDeps {
  /** Where the models send their requests. */
  platform: PlatformAdapter;
  schedule(callback: () => void, delayMs: number): void;
  redraw(): void;
}

/** The scheduler a model's operations wait on: the model's own, so whatever
 * drives its waits drives theirs. */
function operationOptionsOf(deps: LifecycleDeps): OperationOptions {
  return {
    schedule: (callback, delayMs) => deps.schedule(callback, delayMs),
  };
}

/** A read's answer as the models here take it: the JSON of a success, and
 * null for a failure of any kind, a success whose body was not JSON included. */
function readOrNull(result: RequestResult): unknown | null {
  return result.ok && !(result.body instanceof TextResponseBody)
    ? result.body
    : null;
}

/** A write's result as the models here take it: its status (0 when no
 * response arrived), and its body only when it failed. */
export function writeOutcome(result: RequestResult): RequestOutcome {
  return { status: result.status, body: result.ok ? null : result.body };
}

export function formatRelativeAgo(iso: string, nowMs: number): string {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return "";
  const seconds = Math.max(0, Math.floor((nowMs - then) / 1000));
  if (seconds < 60) return "just now";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} ${minutes === 1 ? "min" : "mins"} ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} ${hours === 1 ? "hour" : "hours"} ago`;
  const days = Math.floor(hours / 24);
  if (days < 30) return `${days} ${days === 1 ? "day" : "days"} ago`;
  const months = Math.floor(days / 30);
  if (months < 12) return `${months} ${months === 1 ? "month" : "months"} ago`;
  const years = Math.floor(months / 12);
  return `${years} ${years === 1 ? "year" : "years"} ago`;
}

/** The "Restored from <time>" row label, or null when the snapshot is not a restore result. */
export function restoredFromLabel(
  tags: readonly string[] | undefined,
): string | null {
  const allTags = tags ?? [];
  if (!allTags.includes("restored")) return null;
  const lineage = allTags.find((tag) => tag.startsWith("restored-from:"));
  if (lineage === undefined) return "Restored";
  return `Restored from ${new Date(lineage.slice("restored-from:".length)).toLocaleString()}`;
}

export interface RestoreOptions {
  stopChats?: boolean;
  updateAfter?: boolean;
  skipSafetySnapshot?: boolean;
  skipChatGate?: boolean;
  /** An archive id from the listing's previous repositories; null restores from current backups. */
  repositoryId?: string | null;
}

/** Snapshots still readable at one of the workspace's previous backup destinations. */
export interface PreviousBackupRepository {
  archive_id: string;
  archived_at: string;
  snapshots?: BackupSnapshot[];
  snapshots_error?: string | null;
}

/** The operation status route's answer as this page reads it: parsed JSON, so no field is promised. */
type OperationStatusPayload = Partial<BackupOperationStatusResponse>;

/** Why a backup operation failed, as the status response names it: the app's own reasons and
 * the in-workspace programs'. */
export type OperationOrProgramFailureReason = NonNullable<
  BackupOperationStatusResponse["failure_reason"]
>;

/** How a failed backup operation is told to the user, and what it offers. */
export interface OperationFailure {
  error: UserFacingError;
  /** Off for a sentence that explains itself and asks for no report. */
  isBugReportOffered: boolean;
  /** Whether running the same operation again is offered. */
  isRetryOffered: boolean;
  /** Whether stopping the chats and running it again is offered. */
  isStopChatsRetryOffered: boolean;
  /** Whether restoring without the safety backup first is offered. */
  isSkipSafetyRetryOffered: boolean;
  /** Whether forcing the restore past its chat check is offered. */
  isForceRetryOffered: boolean;
  /** Whether restarting Imbue Studio is the remedy. */
  isRestartAppOffered: boolean;
  /** Whether reloading the page, to read what is true now, is the remedy. */
  isReloadOffered: boolean;
}

const UPDATE_FAILED_SENTENCE = fallbackErrorSentence(
  "Couldn't update this workspace's backup software",
);
const CONFIGURE_FAILED_SENTENCE =
  "Imbue Studio couldn't set up backups for this workspace. *Press Save to try again.* " +
  "If this persists, report a bug.";
const CHAT_CHECK_FAILED_SENTENCE =
  "Imbue Studio couldn't check whether any chats are still running in this workspace.";
const RESTORE_INCOMPLETE_SENTENCE =
  "The restore didn't finish. Running it again picks up where it stopped.";
const RESTORE_UNREACHABLE_SENTENCE =
  "Imbue Studio couldn't reach this workspace to start the restore. " +
  "*Make sure the workspace is running, then try again.*";
const DISABLE_FAILED_SENTENCE =
  "Couldn't turn backups off for this workspace. *Press Save to try again.* If this persists, report a bug.";
const RESTIC_PASSWORD_SET_SENTENCE =
  "*Remove `RESTIC_PASSWORD` from these settings*; Imbue Studio sets each workspace's password itself.";
const OPERATION_IN_PROGRESS_SENTENCE =
  "Another task is already running on this workspace. *Wait for it to finish, then try again.*";

function failure(
  message: string,
  details: string,
  options: {
    isBugReportOffered: boolean;
    isRetryOffered: boolean;
    isStopChatsRetryOffered?: boolean;
    isSkipSafetyRetryOffered?: boolean;
    isForceRetryOffered?: boolean;
    isReloadOffered?: boolean;
  },
): OperationFailure {
  return {
    error: { message, details },
    isBugReportOffered: options.isBugReportOffered,
    isRetryOffered: options.isRetryOffered,
    isStopChatsRetryOffered: options.isStopChatsRetryOffered === true,
    isSkipSafetyRetryOffered: options.isSkipSafetyRetryOffered === true,
    isForceRetryOffered: options.isForceRetryOffered === true,
    isRestartAppOffered: false,
    isReloadOffered: options.isReloadOffered === true,
  };
}

/** A request refused because this window's login with Imbue Studio lapsed. */
function reconnectFailure(outcome: RequestOutcome): OperationFailure {
  return {
    error: reconnectError(outcome),
    isBugReportOffered: false,
    isRetryOffered: false,
    isStopChatsRetryOffered: false,
    isSkipSafetyRetryOffered: false,
    isForceRetryOffered: false,
    isRestartAppOffered: true,
    isReloadOffered: false,
  };
}

/** The dispatch kind of turning backups off: a configure operation on the
 * server, but its failure is worded as the disable it was. */
const BACKUP_DISABLE_KIND = "backup_disable";

/** A failure no reason was given for: the sentence for its kind of operation. */
function operationFallbackFailure(
  kind: string,
  details: string,
): OperationFailure {
  if (kind === "backup_update")
    return failure(UPDATE_FAILED_SENTENCE, details, {
      isBugReportOffered: true,
      isRetryOffered: true,
    });
  if (kind === "backup_configure")
    return failure(CONFIGURE_FAILED_SENTENCE, details, {
      isBugReportOffered: true,
      isRetryOffered: false,
    });
  if (kind === BACKUP_DISABLE_KIND)
    return failure(DISABLE_FAILED_SENTENCE, details, {
      isBugReportOffered: true,
      isRetryOffered: false,
    });
  if (kind === "backup_restore")
    return failure(
      fallbackErrorSentence("Couldn't restore this backup"),
      details,
      { isBugReportOffered: true, isRetryOffered: true },
    );
  return failure(
    fallbackErrorSentence("The backup operation didn't finish", {
      isRetryable: false,
    }),
    details,
    { isBugReportOffered: true, isRetryOffered: false },
  );
}

/** What a reason's wording is given: the operation's kind and the worker's own text. */
interface FailureWordingInput {
  kind: string;
  rawError: string;
  isRestore: boolean;
}

/**
 * The sentence, and the retries, for every reason a failed backup operation can
 * carry; the worker's own text goes behind See details. Keyed by the reasons the
 * server generates into ui.ts, so a reason added or renamed there does not
 * compile here until it is worded.
 */
const FAILURE_BY_REASON: Record<
  OperationOrProgramFailureReason,
  (input: FailureWordingInput) => OperationFailure
> = {
  CHAT_GATE_UNDETERMINED: ({ rawError, isRestore }) =>
    // A restore offers "Force restore" for this instead.
    failure(CHAT_CHECK_FAILED_SENTENCE, rawError, {
      isBugReportOffered: false,
      isRetryOffered: !isRestore,
      isForceRetryOffered: isRestore,
    }),
  CHAT_RECHECK_FAILED: ({ rawError }) =>
    failure(CHAT_CHECK_FAILED_SENTENCE, rawError, {
      isBugReportOffered: false,
      isRetryOffered: true,
    }),
  CHAT_STATE_UNREADABLE: ({ rawError, isRestore }) =>
    // A restore offers "Force restore" besides, for a state that never reads.
    failure(
      "Imbue Studio couldn't tell whether any chats are still running in this workspace, " +
        "which may be busy. *Try again in a moment.*",
      rawError,
      {
        isBugReportOffered: false,
        isRetryOffered: true,
        isForceRetryOffered: isRestore,
      },
    ),
  CHAT_STOP_FAILED: ({ rawError }) =>
    failure(
      "Imbue Studio couldn't stop the chats in this workspace.",
      rawError,
      {
        isBugReportOffered: false,
        isRetryOffered: false,
        isStopChatsRetryOffered: true,
      },
    ),
  BACKUP_TICK_TIMEOUT: ({ rawError }) =>
    failure(
      "A backup of this workspace is still running. Try again in a few minutes.",
      rawError,
      { isBugReportOffered: false, isRetryOffered: true },
    ),
  WORKSPACE_PROBE_FAILED: ({ rawError, isRestore }) =>
    failure(
      isRestore
        ? RESTORE_UNREACHABLE_SENTENCE
        : "Imbue Studio couldn't reach this workspace to update its backup software. " +
            "*Make sure the workspace is running, then try again.*",
      rawError,
      {
        isBugReportOffered: false,
        isRetryOffered: true,
        isForceRetryOffered: isRestore,
      },
    ),
  SAFETY_SNAPSHOT_FAILED: ({ rawError }) =>
    failure(
      "Imbue Studio couldn't save a copy of this workspace's current state before restoring.",
      rawError,
      {
        isBugReportOffered: true,
        isRetryOffered: false,
        isSkipSafetyRetryOffered: true,
      },
    ),
  RESTORE_INCOMPLETE: ({ rawError }) =>
    failure(RESTORE_INCOMPLETE_SENTENCE, rawError, {
      isBugReportOffered: true,
      isRetryOffered: true,
    }),
  RESTORE_INCOMPLETE_AFTER_SAFETY_BACKUP: ({ rawError }) =>
    failure(
      `${RESTORE_INCOMPLETE_SENTENCE} A safety backup of the pre-restore state was taken first.`,
      rawError,
      { isBugReportOffered: true, isRetryOffered: true },
    ),
  NO_RESULT: ({ kind, rawError, isRestore }) =>
    isRestore
      ? failure(
          fallbackErrorSentence("The restore stopped before it finished"),
          rawError,
          { isBugReportOffered: true, isRetryOffered: true },
        )
      : operationFallbackFailure(kind, rawError),
  SNAPSHOT_UNRESTORABLE: ({ rawError }) =>
    failure(
      "This backup doesn't contain a copy of your workspace, so it can't be restored. " +
        "*Pick a different one* -- nothing in your workspace was changed.",
      rawError,
      { isBugReportOffered: false, isRetryOffered: false },
    ),
  SNAPSHOT_READ_FAILED: ({ rawError }) =>
    failure(
      "Imbue Studio couldn't read this backup just now. Nothing in your workspace was changed. " +
        "Try again. If this persists, report a bug.",
      rawError,
      { isBugReportOffered: true, isRetryOffered: true },
    ),
  CREDENTIALS_WRITE_FAILED: ({ rawError }) =>
    failure(RESTORE_UNREACHABLE_SENTENCE, rawError, {
      isBugReportOffered: false,
      isRetryOffered: true,
    }),
  UPDATE_STASH_KEPT: ({ rawError }) =>
    failure(
      `${UPDATE_FAILED_SENTENCE} Some unsaved changes in this workspace couldn't be put back ` +
        "automatically. They are kept safe.",
      rawError,
      { isBugReportOffered: true, isRetryOffered: true },
    ),
  BELOW_UPDATE_FLOOR: ({ rawError }) =>
    // The server's own sentence already says what to do.
    failure(rawError, "", {
      isBugReportOffered: false,
      isRetryOffered: false,
    }),
  RESTIC_PASSWORD_SET: ({ rawError }) =>
    failure(RESTIC_PASSWORD_SET_SENTENCE, rawError, {
      isBugReportOffered: false,
      isRetryOffered: false,
    }),
  STORAGE_QUOTA_EXCEEDED: ({ rawError }) =>
    failure(STORAGE_QUOTA_SENTENCE, rawError, {
      isBugReportOffered: false,
      isRetryOffered: false,
    }),
  DISABLE_FAILED: ({ rawError }) =>
    failure(DISABLE_FAILED_SENTENCE, rawError, {
      isBugReportOffered: true,
      isRetryOffered: false,
    }),
  // The backend's own sentence: it names what holds the workspace's backup lease.
  BACKUP_OPERATION_RUNNING: ({ rawError }) =>
    failure(rawError, "", {
      isBugReportOffered: false,
      isRetryOffered: true,
    }),
};

/** The reason a status payload names, when this build knows it. A reason it does
 * not know (a server newer than this page) reads as none, and the sentence for
 * the kind of operation words the failure. */
export function knownFailureReason(
  value: string | null | undefined,
): OperationOrProgramFailureReason | null {
  if (value === null || value === undefined) return null;
  return Object.hasOwn(FAILURE_BY_REASON, value)
    ? (value as OperationOrProgramFailureReason)
    : null;
}

/** Word a failed backup operation from the reason the worker gave for it, else
 * from the kind of operation. */
export function operationFailureFor(
  kind: string,
  reason: OperationOrProgramFailureReason | null,
  rawError: string,
): OperationFailure {
  if (reason === null) return operationFallbackFailure(kind, rawError);
  return FAILURE_BY_REASON[reason]({
    kind,
    rawError,
    isRestore: kind === "backup_restore",
  });
}

/** A dispatch the route refused (or never answered): our sentence for the
 * cause its code or status names, else the sentence for the kind of operation.
 * The response always goes behind See details. */
export function dispatchRefusalFor(
  kind: string,
  status: number,
  body: ResponseBody,
): OperationFailure {
  const outcome: RequestOutcome = { status, body };
  const details = responseDetails(outcome);
  if (status === 0)
    return failure(NO_RESPONSE_SENTENCE, details, {
      isBugReportOffered: false,
      isRetryOffered: true,
    });
  if (isReconnectNeeded(outcome)) return reconnectFailure(outcome);
  const code = errorCodeFromBody(body);
  if (code === "BELOW_UPDATE_FLOOR") {
    // The route's sentence names the oldest version it still updates.
    const told = errorFromSentenceResponse(
      "Couldn't update this workspace's backup software",
      outcome,
      { isRetryable: false },
    );
    return failure(told.message, told.details, {
      isBugReportOffered: false,
      isRetryOffered: false,
    });
  }
  if (code === "BACKUPS_NOT_CONFIGURED")
    return failure(
      "Backups are turned off for this workspace, so it can't be restored here. " +
        "*Reload the page to see its backup settings.*",
      details,
      {
        isBugReportOffered: false,
        isRetryOffered: false,
        isReloadOffered: true,
      },
    );
  if (code === NEWER_WORKSPACE_CODE)
    // The refusal's own sentence says what to do: this copy of the app is
    // too old for the workspace, and trying again changes nothing.
    return failure(
      errorMessageFromBody(body, NEWER_WORKSPACE_SENTENCE),
      details,
      { isBugReportOffered: false, isRetryOffered: false },
    );
  if (code === "BACKUP_CHOICE_INVALID")
    return failure(
      "*Choose where your backups should be stored, then press Save.*",
      details,
      { isBugReportOffered: false, isRetryOffered: false },
    );
  if (code === "BACKUP_ACCOUNT_MISSING")
    return failure(
      "Backing up to Imbue Cloud needs this workspace to be linked to an account. " +
        "*Link it under Account, or choose a different place for its backups, then press Save.*",
      details,
      { isBugReportOffered: false, isRetryOffered: false },
    );
  if (code === BACKUP_DESTINATION_INVALID_CODE) {
    // The workspace's own sentence names what is wrong with the settings.
    const said = refusalDetailFromBody(body);
    return failure(
      said === ""
        ? "This workspace can't use these storage settings. *Correct them, then press Save.*"
        : `This workspace can't use these storage settings: ${asSentence(said)} *Correct them, then press Save.*`,
      details,
      { isBugReportOffered: false, isRetryOffered: false },
    );
  }
  if (code === BACKUP_WORKSPACE_UNREACHED_CODE)
    return failure(
      "Imbue Studio couldn't reach this workspace to change its backups. " +
        "*Make sure the workspace is running, then try again.*",
      details,
      { isBugReportOffered: false, isRetryOffered: false },
    );
  if (code === BACKUP_STORAGE_SIGN_IN_NEEDED_CODE)
    return failure(
      `${STORAGE_SIGN_IN_SENTENCE} *Sign in again, then press Save.*`,
      details,
      { isBugReportOffered: false, isRetryOffered: false },
    );
  if (code === BACKUP_STORAGE_REQUEST_FAILED_CODE)
    return failure(
      "Imbue Studio couldn't get this workspace's backup storage from Imbue Cloud. " +
        "*Press Save to try again.* If this persists, report a bug.",
      details,
      { isBugReportOffered: true, isRetryOffered: false },
    );
  if (code === "RESTIC_PASSWORD_SET")
    return failure(RESTIC_PASSWORD_SET_SENTENCE, details, {
      isBugReportOffered: false,
      isRetryOffered: false,
    });
  if (code === "WORKSPACE_MACHINE_NOT_FOUND")
    return failure(
      "Imbue Studio can't find this workspace's machine, so it can't change where its backups go. " +
        "*Make sure the workspace is running and try again.*",
      details,
      { isBugReportOffered: false, isRetryOffered: false },
    );
  if (code === BACKUP_OPERATION_RUNNING_CODE)
    // The refusal names the backup task that holds the workspace.
    return failure(
      errorMessageFromBody(body, OPERATION_IN_PROGRESS_SENTENCE),
      details,
      { isBugReportOffered: false, isRetryOffered: false },
    );
  // Every other refusal of these routes that carries a 409 is one operation
  // losing to another already running on the workspace.
  if (status === 409)
    return failure(OPERATION_IN_PROGRESS_SENTENCE, details, {
      isBugReportOffered: false,
      isRetryOffered: false,
    });
  return operationFallbackFailure(kind, details);
}

/** A cancel the route refused (or never answered). */
export function cancelRefusalFor(outcome: RequestOutcome): OperationFailure {
  const details = responseDetails(outcome);
  if (outcome.status === 0)
    return failure(NO_RESPONSE_SENTENCE, details, {
      isBugReportOffered: false,
      isRetryOffered: false,
    });
  if (isReconnectNeeded(outcome)) return reconnectFailure(outcome);
  if (outcome.status === 409)
    return failure(
      "It's too late to cancel: this task has started making changes and will run to the end.",
      details,
      { isBugReportOffered: false, isRetryOffered: false },
    );
  // The route tracks no backup update or restore for this workspace: the task
  // ended before the cancel arrived.
  if (outcome.status === 404)
    return failure(
      "There's nothing to cancel: this task has already finished.",
      details,
      { isBugReportOffered: false, isRetryOffered: false },
    );
  // The task is still running, so its Cancel is still on offer.
  return failure(fallbackErrorSentence("Couldn't cancel this task"), details, {
    isBugReportOffered: true,
    isRetryOffered: false,
  });
}

const OPERATION_SUCCESS_MESSAGES: Record<string, string> = {
  backup_restore:
    "The restore completed successfully. A safety backup of your previous state was saved first.",
  backup_update: "The backup software update completed successfully.",
  backup_configure: "Your backup settings were updated.",
};

const OPERATION_CANCELLED_MESSAGES: Record<string, string> = {
  backup_restore: "Restore cancelled. Nothing was changed.",
  backup_update: "Update cancelled. Nothing was changed.",
};

const OPERATION_RUNNING_LABELS: Record<string, string> = {
  backup_update: "Updating backup software...",
  backup_configure: "Changing backup settings...",
};

/**
 * Drives the ONE tracked backup operation a workspace can run (update /
 * configure / restore): dispatch, log stream, status polling, cancel, and
 * the failure-specific retries. A restore reports on its snapshot row
 * (isRestore + restoringSnapshotId); everything else reports on the strip.
 */
export class BackupOperationController {
  readonly agentId: string;
  isRunning = false;
  isRestore = false;
  restoringSnapshotId: string | null = null;
  isCancellable = false;
  runningLabel = "";
  progressLine: string | null = null;
  logLines: string[] = [];
  error: UserFacingError | null = null;
  /** Whether the error on show asks for a bug report. */
  isErrorReportOffered = false;
  /** Whether the error on show offers restarting Imbue Studio. */
  isRestartAppOffered = false;
  /** Whether the error on show offers reloading the page. */
  isReloadOffered = false;
  warningMessage: string | null = null;
  /** Whether "Update backup software" finishes what the warning says was left undone. */
  isUpdateSuggested = false;
  /** Programs a finished restore left not yet running again. */
  servicesDown: string[] = [];
  /** supervisorctl's output when a restore, finished or failed, found the
   * restored workspace's program settings unreadable. */
  serviceConfigError: string | null = null;
  successMessage: string | null = null;
  cancelledMessage: string | null = null;
  isRetryOffered = false;
  isStopChatsRetryOffered = false;
  isSkipSafetyRetryOffered = false;
  isForceRetryOffered = false;
  /** Page hook: refresh data after a DONE operation (e.g. reload the table). */
  onSuccess: (() => void) | null = null;
  /** Page hook: disable page actions while an operation runs. */
  onRunningChange: ((isRunning: boolean) => void) | null = null;

  private readonly deps: LifecycleDeps;
  private logSource: EventSourceLike | null = null;
  private consecutivePollFailures = 0;
  private pendingSuccessMessage: string | null = null;
  /** The kind of operation this page dispatched, for wording a failure the
   * status payload does not name the kind of. */
  private dispatchedKind = "";
  private retrySame: (() => void) | null = null;
  private retryWithStopChats: (() => void) | null = null;
  private retrySkipSafety: (() => void) | null = null;
  private retryForce: (() => void) | null = null;
  private isStopped = false;
  /** Stops watching the operation `follow` is following; null when none is. */
  private stopFollowing: (() => void) | null = null;

  constructor(agentId: string, deps: LifecycleDeps) {
    this.agentId = agentId;
    this.deps = deps;
  }

  /** Tear down the log stream when the page unmounts. */
  stop(): void {
    this.isStopped = true;
    this.closeLogSource();
    this.stopFollowing?.();
    this.stopFollowing = null;
  }

  successMessageFor(kind: string): string {
    return (
      OPERATION_SUCCESS_MESSAGES[kind] ??
      "The operation completed successfully."
    );
  }

  startRestore(
    snapshot: BackupSnapshot,
    timeText: string,
    options: RestoreOptions,
  ): void {
    const body = {
      stop_chats: options.stopChats === true,
      update_after: options.updateAfter !== false,
      skip_safety_snapshot: options.skipSafetySnapshot === true,
      skip_chat_gate: options.skipChatGate === true,
      repository: options.repositoryId ?? null,
    };
    this.dispatch(
      () =>
        askComputer(this.deps.platform, "hasBackupRestore", (computer) =>
          computer.backups.restore(this.agentId, snapshot.snapshot_id, body),
        ),
      {
        isRestore: true,
        snapshotId: snapshot.snapshot_id,
        isCancellable: true,
        successMessage: timeText
          ? `Workspace restored to the backup from ${timeText}. A safety backup of your previous state was saved first.`
          : OPERATION_SUCCESS_MESSAGES.backup_restore,
        kind: "backup_restore",
        retrySame: () => this.startRestore(snapshot, timeText, options),
        retryWithStopChats: () =>
          this.startRestore(snapshot, timeText, {
            ...options,
            stopChats: true,
          }),
        retrySkipSafety: () =>
          this.startRestore(snapshot, timeText, {
            ...options,
            skipSafetySnapshot: true,
          }),
        retryForce: () =>
          this.startRestore(snapshot, timeText, {
            ...options,
            skipChatGate: true,
          }),
      },
    );
  }

  /** The idempotent "Update backup software" converge. */
  startUpdate(options: { stopChats?: boolean } = {}): void {
    this.dispatch(
      () =>
        this.deps.platform.workspace.backupService.update(this.agentId, {
          stop_chats: options.stopChats === true,
        }),
      {
        isCancellable: true,
        label: OPERATION_RUNNING_LABELS.backup_update,
        successMessage: OPERATION_SUCCESS_MESSAGES.backup_update,
        kind: "backup_update",
        retrySame: () => this.startUpdate(options),
        retryWithStopChats: () => this.startUpdate({ stopChats: true }),
      },
    );
  }

  /** Enable backups, move where they go, or (provider "NONE") turn them off. */
  startStorageChange(provider: string, apiKeyEnv: string): void {
    if (provider === "NONE") {
      this.follow(
        () =>
          this.deps.platform.workspace.backupService.disable(
            this.agentId,
            operationOptionsOf(this.deps),
          ),
        {
          label: "Turning backups off...",
          successMessage: "Backups are now turned off for this workspace.",
          kind: BACKUP_DISABLE_KIND,
        },
      );
      return;
    }
    this.follow(
      () =>
        this.deps.platform.workspace.backupService.configure(
          this.agentId,
          { backup_provider: provider, api_key_env: apiKeyEnv },
          operationOptionsOf(this.deps),
        ),
      {
        label: OPERATION_RUNNING_LABELS.backup_configure,
        successMessage: OPERATION_SUCCESS_MESSAGES.backup_configure,
        kind: "backup_configure",
      },
    );
  }

  runRetry(): void {
    this.isRetryOffered = false;
    this.retrySame?.();
  }

  runStopChatsRetry(): void {
    this.isStopChatsRetryOffered = false;
    this.retryWithStopChats?.();
  }

  runSkipSafetyRetry(): void {
    this.isSkipSafetyRetryOffered = false;
    this.retrySkipSafety?.();
  }

  /** Leave a restore whose safety copy failed undone: nothing was restored,
   * so its failure, its output and the offer to restore without the copy go. */
  abandonSkipSafetyRetry(): void {
    this.isSkipSafetyRetryOffered = false;
    this.clearTerminalNotices();
    this.logLines = [];
    this.deps.redraw();
  }

  runForceRetry(): void {
    this.isForceRetryOffered = false;
    this.retryForce?.();
  }

  /** Attach to an operation started elsewhere (another window / a reload). */
  async reattach(): Promise<void> {
    if (this.isRunning || this.isStopped) return;
    const payload = await this.readOperation();
    if (this.isRunning || this.isStopped) return;
    if (payload === null || payload.status !== "RUNNING") return;
    this.clearLastOutcome();
    // This page did not dispatch the running operation: no retry closures,
    // generic success wording.
    this.pendingSuccessMessage = null;
    this.dispatchedKind = payload.kind ?? "";
    this.retrySame = null;
    this.retryWithStopChats = null;
    this.retrySkipSafety = null;
    this.retryForce = null;
    this.isRestore = payload.kind === "backup_restore";
    this.restoringSnapshotId = payload.snapshot_id ?? null;
    this.setRunning(
      true,
      payload.is_cancellable === true,
      OPERATION_RUNNING_LABELS[payload.kind ?? ""] ?? "Working...",
    );
    this.consecutivePollFailures = 0;
    this.streamLogs();
    this.pollSoon();
  }

  async requestCancel(): Promise<void> {
    const result = writeOutcome(
      await this.deps.platform.workspace.backupService.cancelUpdate(
        this.agentId,
      ),
    );
    if (result.status >= 400 || result.status === 0) {
      this.showFailure(cancelRefusalFor(result));
    }
    this.deps.redraw();
  }

  /** Run the operation `send` asks the app to start, and follow it. */
  dispatch(
    send: () => Promise<RequestResult>,
    opts: {
      isRestore?: boolean;
      snapshotId?: string;
      isCancellable?: boolean;
      label?: string;
      successMessage?: string;
      kind: string;
      retrySame?: () => void;
      retryWithStopChats?: () => void;
      retrySkipSafety?: () => void;
      retryForce?: () => void;
    },
  ): void {
    this.clearLastOutcome();
    this.isRestore = opts.isRestore === true;
    this.restoringSnapshotId = opts.snapshotId ?? null;
    this.pendingSuccessMessage = opts.successMessage ?? null;
    this.dispatchedKind = opts.kind;
    this.retrySame = opts.retrySame ?? null;
    this.retryWithStopChats = opts.retryWithStopChats ?? null;
    this.retrySkipSafety = opts.retrySkipSafety ?? null;
    this.retryForce = opts.retryForce ?? null;
    this.setRunning(
      true,
      opts.isCancellable === true,
      opts.label ?? "Working...",
    );
    this.consecutivePollFailures = 0;
    void send().then((sent) => {
      const result = writeOutcome(sent);
      if (result.status === 202) {
        this.streamLogs();
        this.pollSoon();
        return;
      }
      this.setRunning(false, false, "");
      this.showFailure(
        dispatchRefusalFor(opts.kind, result.status, result.body),
      );
      this.deps.redraw();
    });
  }

  /** Run a change to the workspace's backups that the platform carries out
   * as an operation, and follow it to its end. */
  private follow(
    start: () => StartedOperation<BackupChangeStep, BackupChangeEnd>,
    opts: {
      label: string;
      successMessage: string;
      kind: string;
    },
  ): void {
    this.clearLastOutcome();
    this.isRestore = false;
    this.restoringSnapshotId = null;
    this.pendingSuccessMessage = opts.successMessage;
    this.dispatchedKind = opts.kind;
    this.retrySame = null;
    this.retryWithStopChats = null;
    this.retrySkipSafety = null;
    this.retryForce = null;
    this.logLines = [];
    this.setRunning(true, false, opts.label);
    void start().then(async (started) => {
      // The page was left while the request was in flight: subscribing would
      // start a watch that nothing is left to stop.
      if (this.isStopped) return;
      if (!started.ok) {
        this.setRunning(false, false, "");
        this.showFailure(
          dispatchRefusalFor(opts.kind, started.status, started.body),
        );
        this.deps.redraw();
        return;
      }
      this.stopFollowing = started.body.subscribe((progress) => {
        this.logLines = [...progress.logLines];
        this.progressLine = progress.logLines.at(-1) ?? null;
        this.deps.redraw();
      });
      // An operation the platform only watches is no longer watched once the
      // page is left, and its end then never arrives here.
      const result = await started.body.result;
      this.stopFollowing?.();
      this.stopFollowing = null;
      if (this.isStopped) return;
      this.setRunning(false, false, "");
      this.clearTerminalNotices();
      if (!result.ok) {
        if (result.status === 0) this.showLostContact();
        else
          this.showFailure(
            dispatchRefusalFor(opts.kind, result.status, result.body),
          );
      } else if (result.body.outcome === "done") {
        this.successMessage = opts.successMessage;
        this.onSuccess?.();
      } else {
        this.showFailure(
          operationFailureFor(
            opts.kind,
            knownFailureReason(result.body.reason),
            result.body.error,
          ),
        );
      }
      this.deps.redraw();
    });
  }

  /** The operation's status could not be read for too long to go on waiting. */
  private showLostContact(): void {
    this.showError(
      {
        message:
          "Lost contact with the backup operation; its status could not be read for several minutes. " +
          "*Reload this page to check whether it finished.*",
        details: "",
      },
      true,
    );
    this.isReloadOffered = true;
  }

  private async readOperation(): Promise<OperationStatusPayload | null> {
    return readOrNull(
      await askComputer(this.deps.platform, "hasComputer", (computer) =>
        computer.backups.operation(this.agentId),
      ),
    ) as OperationStatusPayload | null;
  }

  private pollSoon(): void {
    this.deps.schedule(() => void this.pollOnce(), OPERATION_POLL_INTERVAL_MS);
  }

  /** One status-poll tick; reschedules itself while the operation runs. */
  async pollOnce(): Promise<void> {
    if (this.isStopped) return;
    const payload = await this.readOperation();
    if (this.isStopped) return;
    if (payload === null) {
      // Transient fetch failure: keep polling rather than ending the
      // working state under a still-running backend operation -- but only
      // for a bounded run, or a permanent failure pins "Working..." forever.
      this.consecutivePollFailures += 1;
      if (this.consecutivePollFailures >= MAX_CONSECUTIVE_POLL_FAILURES) {
        this.setRunning(false, false, "");
        this.showLostContact();
        this.deps.redraw();
        return;
      }
      this.pollSoon();
      return;
    }
    this.consecutivePollFailures = 0;
    if (payload.status === "RUNNING") {
      this.isCancellable = payload.is_cancellable === true;
      this.deps.redraw();
      this.pollSoon();
      return;
    }
    this.setRunning(false, false, "");
    // The task changed the workspace's backups or held its backup lease, so
    // what the window last read of them is no longer so.
    this.deps.platform.workspace.readings.refresh(this.agentId);
    // A cancel refused while the task ran is moot once the task has ended.
    this.clearTerminalNotices();
    if (payload.status === "CANCELLED") {
      this.cancelledMessage =
        OPERATION_CANCELLED_MESSAGES[payload.kind ?? ""] ??
        "The operation was cancelled. Nothing was changed.";
      this.deps.redraw();
      return;
    }
    if (payload.is_done === true) {
      this.successMessage =
        this.pendingSuccessMessage ??
        this.successMessageFor(payload.kind ?? "");
      this.warningMessage = payload.warning ?? null;
      this.isUpdateSuggested = payload.is_update_suggested === true;
      this.servicesDown = payload.services_down ?? [];
      this.serviceConfigError = payload.service_config_error ?? null;
      this.onSuccess?.();
      this.deps.redraw();
      return;
    }
    if (
      payload.blocked_chats !== undefined &&
      payload.blocked_chats.length > 0
    ) {
      this.showError(
        {
          message:
            `Chats are running in this workspace (${payload.blocked_chats.join(", ")}). ` +
            "Stop them before continuing; they resume on your next message.",
          details: "",
        },
        false,
      );
      this.isStopChatsRetryOffered = this.retryWithStopChats !== null;
      this.deps.redraw();
      return;
    }
    this.showFailure(
      operationFailureFor(
        this.dispatchedKind || (payload.kind ?? ""),
        knownFailureReason(payload.failure_reason),
        payload.error ?? "",
      ),
    );
    this.serviceConfigError = payload.service_config_error ?? null;
    this.deps.redraw();
  }

  private streamLogs(): void {
    this.logLines = [];
    this.progressLine = null;
    this.closeLogSource();
    const computer = computerFor(this.deps.platform, "hasComputer");
    if (computer === null) return;
    const source = computer.backups.operationLogs(this.agentId);
    this.logSource = source;
    source.onmessage = (event) => {
      let frame: { log?: string; done?: boolean };
      try {
        frame = JSON.parse(event.data) as { log?: string; done?: boolean };
      } catch {
        return; // keepalive frames etc.
      }
      if (frame.log !== undefined) {
        this.logLines.push(frame.log);
        if (!this.isRestore) this.progressLine = frame.log;
        this.deps.redraw();
      }
      if (frame.done === true) this.closeLogSource();
    };
    source.onerror = () => this.closeLogSource();
  }

  private closeLogSource(): void {
    this.logSource?.close();
    this.logSource = null;
  }

  private setRunning(
    isRunning: boolean,
    isCancellable: boolean,
    label: string,
  ): void {
    this.isRunning = isRunning;
    this.isCancellable = isRunning && isCancellable;
    this.runningLabel = label;
    if (!isRunning) {
      this.isRestore = false;
      this.restoringSnapshotId = null;
      this.progressLine = null;
    }
    this.onRunningChange?.(isRunning);
    this.deps.redraw();
  }

  /** A new operation is starting: the last one's notices and retries go. */
  private clearLastOutcome(): void {
    this.clearTerminalNotices();
    this.isRetryOffered = false;
    this.isStopChatsRetryOffered = false;
    this.isSkipSafetyRetryOffered = false;
    this.isForceRetryOffered = false;
  }

  private clearTerminalNotices(): void {
    this.error = null;
    this.isErrorReportOffered = false;
    this.isRestartAppOffered = false;
    this.isReloadOffered = false;
    this.warningMessage = null;
    this.isUpdateSuggested = false;
    this.servicesDown = [];
    this.serviceConfigError = null;
    this.successMessage = null;
    this.cancelledMessage = null;
  }

  private showError(error: UserFacingError, isBugReportOffered: boolean): void {
    this.clearTerminalNotices();
    this.error = error;
    this.isErrorReportOffered = isBugReportOffered;
  }

  private showFailure(failure: OperationFailure): void {
    this.showError(failure.error, failure.isBugReportOffered);
    this.isRestartAppOffered = failure.isRestartAppOffered;
    this.isReloadOffered = failure.isReloadOffered;
    this.isRetryOffered = failure.isRetryOffered && this.retrySame !== null;
    this.isStopChatsRetryOffered =
      failure.isStopChatsRetryOffered && this.retryWithStopChats !== null;
    this.isSkipSafetyRetryOffered =
      failure.isSkipSafetyRetryOffered && this.retrySkipSafety !== null;
    this.isForceRetryOffered =
      failure.isForceRetryOffered && this.retryForce !== null;
  }
}

/** The backups listing route's answer as these pages read it: parsed JSON, so no field is promised. */
type BackupsListingPayload = Partial<WorkspaceBackupsResponse>;

/** What a page that lists a workspace's backups keeps of when it read them,
 * by the workspace's own word on its last successful backup and on whether
 * it answers at all, so that it reads the list again once a backup has
 * succeeded since, or once a workspace that did not answer does. */
class BackupListFreshness {
  /** `runs.last_success_at` as the workspace said it when the list was last
   * read; undefined while it said nothing of its runs. */
  private listedSuccessAt: number | null | undefined = undefined;
  /** Whether the workspace was seen not to answer when the list was last
   * read, or at some point since. */
  private wasSilentSinceListed = false;

  private readonly platform: PlatformAdapter;
  private readonly agentId: string;

  constructor(platform: PlatformAdapter, agentId: string) {
    this.platform = platform;
    this.agentId = agentId;
  }

  /** What the workspace last said of its backups; null while it does not
   * answer. */
  private answeredReading(): BackupReading | null {
    const reading = this.platform.workspace.readings.backupsOf(this.agentId);
    return reading !== null && reading.isCurrent ? reading : null;
  }

  private successAt(): number | null | undefined {
    return this.answeredReading()?.state.runs?.last_success_at;
  }

  /** The list is being read now. */
  noteListed(): void {
    this.listedSuccessAt = this.successAt();
    this.wasSilentSinceListed = this.answeredReading() === null;
  }

  /** Take in what the workspace says now: that it does not answer, or its
   * first word on its runs since the list was read, which a list read before
   * the workspace said anything of them is taken to hold. */
  noteReading(): void {
    if (this.answeredReading() === null) {
      this.wasSilentSinceListed = true;
      return;
    }
    if (this.listedSuccessAt === undefined)
      this.listedSuccessAt = this.successAt();
  }

  /** Whether the workspace answers now and did not when the list was read,
   * or at some point since: a list it did not answer then, it may now. */
  isAnsweringAgain(): boolean {
    return this.answeredReading() !== null && this.wasSilentSinceListed;
  }

  /** Whether a backup has succeeded since the list was read. */
  isStale(): boolean {
    const successAt = this.successAt();
    return (
      successAt !== undefined &&
      this.listedSuccessAt !== undefined &&
      successAt !== this.listedSuccessAt
    );
  }
}

/** The paginated snapshot-history table (newest first, server-side paging). */
export class BackupHistoryModel {
  readonly agentId: string;
  offset = 0;
  total = 0;
  snapshots: BackupSnapshot[] = [];
  /** Previous backup destinations whose snapshots are still readable (newest archive first). */
  previousRepositories: PreviousBackupRepository[] = [];
  /** Whether the workspace has current backups; a restore (from any storage) needs them. */
  isBackupsConfigured = false;
  /** Whether the listing found no backup credentials for the workspace on
   * this computer, which `statusMessage` then words as backups turned off.
   * The workspace's own account says whether they are. */
  isUnconfiguredHere = false;
  /** Human status line replacing the table (loading / empty states). */
  statusMessage: string | null = "Loading backup history...";
  /** Why the listing could not be read, shown in place of the table. */
  loadError: UserFacingError | null = null;
  /** The backup-check verdict gating Restore (OFFLINE disables it). */
  checkState: string | null = null;

  private readonly deps: LifecycleDeps;
  private readonly listFreshness: BackupListFreshness;

  constructor(agentId: string, deps: LifecycleDeps) {
    this.agentId = agentId;
    this.deps = deps;
    this.listFreshness = new BackupListFreshness(deps.platform, agentId);
  }

  /** Read the page again once the workspace says a backup has succeeded
   * since it was read. */
  followRuns(): void {
    this.listFreshness.noteReading();
    if (this.listFreshness.isStale()) void this.loadPage();
  }

  get rangeText(): string {
    const first = this.offset + 1;
    const last = this.offset + this.snapshots.length;
    return `Showing ${first}-${last} of ${this.total} backups`;
  }

  get isPaginationShown(): boolean {
    return this.total > BACKUP_HISTORY_PAGE_SIZE;
  }

  get canGoNewer(): boolean {
    return this.offset > 0;
  }

  get canGoOlder(): boolean {
    return this.offset + this.snapshots.length < this.total;
  }

  isRestoreDisabledByCheck(): boolean {
    return this.checkState === "OFFLINE";
  }

  async loadPage(): Promise<void> {
    this.listFreshness.noteListed();
    this.statusMessage = "Loading backup history...";
    this.isUnconfiguredHere = false;
    this.loadError = null;
    this.deps.redraw();
    // Previous destinations do not page and cost the server one restic
    // listing each, so only the first page asks for them; later pages keep
    // the ones already loaded.
    const isFirstPage = this.offset === 0;
    const isPreviousRead =
      isFirstPage && this.deps.platform.capabilities.hasBackupServiceCheck;
    const listed = await this.deps.platform.workspace.backupBrowser.list(
      this.agentId,
      {
        limit: BACKUP_HISTORY_PAGE_SIZE,
        offset: this.offset,
        includePrevious: isPreviousRead,
      },
    );
    const payload = readOrNull(listed) as BackupsListingPayload | null;
    if (payload === null) {
      this.statusMessage = null;
      this.loadError = backupListingFailure(listed);
      this.deps.redraw();
      return;
    }
    // Previous destinations are independent of the current listing's state:
    // a workspace whose backups were turned off may still have readable
    // history. A listing the workspace itself gave names none: this computer
    // reads them.
    if (isPreviousRead) {
      if (payload.previous_repositories !== undefined)
        this.previousRepositories = payload.previous_repositories;
      else void this.loadPreviousRepositories();
    }
    this.isBackupsConfigured = payload.is_configured === true;
    if (payload.snapshots_error) {
      this.statusMessage = null;
      this.loadError = backupHistoryLoadError(payload.snapshots_error);
      this.deps.redraw();
      return;
    }
    if (payload.is_configured !== true) {
      this.statusMessage = "Backups are turned off for this workspace.";
      this.isUnconfiguredHere = true;
      this.deps.redraw();
      return;
    }
    this.snapshots = payload.snapshots ?? [];
    // Fall back to the returned rows if the count is absent (older backend)
    // so a present page never collapses to the empty state.
    this.total =
      typeof payload.snapshots_total === "number"
        ? payload.snapshots_total
        : this.offset + this.snapshots.length;
    this.statusMessage =
      this.total === 0
        ? "No backups yet. The first backup runs within the hour."
        : null;
    this.deps.redraw();
  }

  /** The backups still readable at the workspace's previous destinations,
   * which this computer lists from its own copy of their credentials. */
  private async loadPreviousRepositories(): Promise<void> {
    const payload = readOrNull(
      await askComputer(
        this.deps.platform,
        "hasBackupServiceCheck",
        (computer) =>
          computer.backups.list(this.agentId, {
            limit: 1,
            includePrevious: true,
          }),
      ),
    ) as BackupsListingPayload | null;
    if (payload?.previous_repositories === undefined) return;
    this.previousRepositories = payload.previous_repositories;
    this.deps.redraw();
  }

  async fetchCheckState(): Promise<void> {
    const payload = readOrNull(
      await askComputer(
        this.deps.platform,
        "hasBackupServiceCheck",
        (computer) => computer.backups.check(this.agentId),
      ),
    ) as { check_state?: string } | null;
    if (payload?.check_state !== undefined) {
      this.checkState = payload.check_state;
      this.deps.redraw();
    }
  }

  goNewer(): void {
    this.offset = Math.max(0, this.offset - BACKUP_HISTORY_PAGE_SIZE);
    void this.loadPage();
  }

  goOlder(): void {
    this.offset += BACKUP_HISTORY_PAGE_SIZE;
    void this.loadPage();
  }
}

/** How many recent backups the settings group lists before linking to the full history. */
export const BACKUP_SETTINGS_RECENT_LIMIT = 5;

/** How often a workspace is read again while a backup a page asked for runs,
 * and for how long: a backup of a large workspace takes minutes. */
export const BACKUP_RUN_POLL_INTERVAL_MS = 5_000;
export const BACKUP_RUN_WAIT_MAX_MS = 600_000;

/** Each backup-service problem in the words the person reading it needs.
 *
 * Every one of these points at the same idempotent converge, which is the only
 * action available for any of them -- so the label's job is to say what is
 * wrong, and that the one button fixes it.
 */
const BACKUP_PROBLEM_LABELS: Record<string, string> = {
  NOT_CONFIGURED:
    'Backups are turned off for this workspace. Turn them on under "Where your backups are stored".',
  CODE_OUTDATED:
    'The backup software in this workspace is out of date. Click "Update backup software" to fix this.',
  ENV_MISSING:
    'This workspace has lost its backup storage settings. Click "Update backup software" to restore them.',
  ENV_MISMATCH:
    'This workspace is set up to back up somewhere different than expected. Click "Update backup software" to fix this.',
  SERVICE_NOT_RUNNING:
    'The backup software in this workspace is not running. Click "Update backup software" to restart it.',
  UNVERIFIABLE:
    "Imbue Studio couldn't finish checking this workspace's backups. " +
    'Try "Update backup software"; if that fails too, try again in a few minutes.',
  BACKUPS_STALE:
    'This workspace has not backed up recently even though it is running. Click "Update backup software" to fix this.',
};

/** The listing of a workspace's backups could not be read: the route did not
 * answer, or restic failed (its message is the detail). */
export function backupHistoryLoadError(listingError: string): UserFacingError {
  return {
    message: fallbackErrorSentence(
      "Couldn't load this workspace's backup history",
    ),
    details: listingError,
  };
}

/** A listing that was not answered, as the page tells it: the refusal's own
 * sentence where it carries one a person can act on, and the general one
 * otherwise. */
export function backupListingFailure(listed: RequestResult): UserFacingError {
  if (listed.ok) return backupHistoryLoadError("");
  const outcome = outcomeOf(listed);
  const said =
    errorCodeFromBody(outcome.body) === null
      ? ""
      : errorMessageFromBody(outcome.body, "");
  return said === ""
    ? backupHistoryLoadError("")
    : { message: said, details: responseDetails(outcome) };
}

interface BackupCheckPayload {
  check_state?: string;
  problems?: string[];
  installed_version?: string | null;
  minimum_version?: string | null;
  update_target_version?: string | null;
  check_detail?: string;
  is_verification_enabled?: boolean;
}

/**
 * The Backup group in Workspace settings: the snapshot summary and the recent
 * rows (fast, restic runs on this machine) plus the backup-service verdict
 * (slow, it execs into the machine), loaded independently so the slow half
 * never gates the fast one.
 */
export class BackupSettingsModel {
  readonly agentId: string;
  isConfigured = false;
  /** Whether the workspace's backups can be restored from this computer only: its backup credentials stay
   * here, since its account has no master password and it is not on Imbue Cloud. */
  isRestorableFromThisDeviceOnly = false;
  /** Whether turning this workspace's backups on would raise the question of setting a master password:
   * it is not on Imbue Cloud, and is under an account that has none and has not answered "Not now" here. */
  private isQuestionRaisedByEnabling = false;

  /** Whether the workspace's backups may go to storage of the user's own
   * only once its account has a master password: it is on Imbue Cloud under
   * an account with none, whose record of it would carry that storage's keys
   * under a key Imbue Cloud can derive. Null until whoever knows has said,
   * and the choice is not offered before then. */
  isMasterPasswordNeededForOwnStorage: boolean | null = null;
  isBackingUp = false;
  snapshots: BackupSnapshot[] = [];
  snapshotsTotal = 0;
  /** Whether the listing failed, which reads as "unknown" rather than "none". */
  isSnapshotsErrored = false;
  /** The listing's own reason when it failed; "" when the route did not answer. */
  snapshotsErrorDetail = "";
  isSnapshotsLoaded = false;
  check: BackupCheckPayload | null = null;
  isCheckLoading = true;
  isVerificationPending = false;
  /** A failed verification write, which has no operation strip of its own. */
  verificationError: UserFacingError | null = null;
  /** Whether the verification write failed because this window's login with
   * Imbue Studio has lapsed, which only restarting the app mends. */
  isVerificationReconnectNeeded = false;
  /** Why the listing was not answered, in the listing's own words where it
   * has some; null when it was answered. */
  listingFailure: UserFacingError | null = null;
  /** The code the unanswered listing carried; null when it carried none. */
  listingFailureCode: string | null = null;
  /** Whether a backup this page asked for has yet to end. */
  isBackupRequested = false;
  /** Why the last "Back up now" did not start a backup. */
  backupRunError: UserFacingError | null = null;
  isIntervalPending = false;
  /** Why the last change of the interval was not taken. */
  intervalError: UserFacingError | null = null;
  /** The interval the last change asked for, and the one the workspace named
   * when it was asked: the page shows the first for as long as the workspace
   * still names the second, which it does until it is read again. Null once
   * the change was refused, or the workspace has named another interval. */
  private intervalChange: { asked: number; replaced: number } | null = null;
  /** What the failed verification write asked for, so its Try again sends the same. */
  private failedVerificationTarget: boolean | null = null;

  private readonly deps: LifecycleDeps;
  private readonly listFreshness: BackupListFreshness;
  private isStopped = false;

  constructor(agentId: string, deps: LifecycleDeps) {
    this.agentId = agentId;
    this.deps = deps;
    this.listFreshness = new BackupListFreshness(deps.platform, agentId);
  }

  /** Stop adopting responses; the group was closed while reads were in flight. */
  stop(): void {
    this.isStopped = true;
  }

  /** What was last read of the workspace's own account of its backups; null
   * for a workspace that gives none. */
  get reading(): BackupReading | null {
    return this.deps.platform.workspace.readings.backupsOf(this.agentId);
  }

  async load(): Promise<void> {
    await Promise.all([this.loadSnapshots(), this.loadCheck()]);
  }

  /** Read again what could not be read: the listing, and the service check
   * too when it reached no verdict. */
  async reloadFailedReads(): Promise<void> {
    await Promise.all([
      this.loadSnapshots(),
      this.isCheckVerdictMissing ? this.loadCheck() : Promise.resolve(),
    ]);
  }

  /** Read the list again once the workspace says a backup has succeeded
   * since it was read, and once a workspace that did not answer the listing
   * answers again. */
  followRuns(): void {
    if (this.isStopped) return;
    this.listFreshness.noteReading();
    const isStale = this.listFreshness.isStale();
    const isUnansweredListingWorthAsking =
      this.listFreshness.isAnsweringAgain() && this.listingFailure !== null;
    if (isStale || isUnansweredListingWorthAsking) void this.loadSnapshots();
  }

  async loadSnapshots(): Promise<void> {
    this.listFreshness.noteListed();
    const listed = await this.deps.platform.workspace.backupBrowser.list(
      this.agentId,
      { limit: BACKUP_SETTINGS_RECENT_LIMIT },
    );
    const payload = readOrNull(listed) as BackupsListingPayload | null;
    if (this.isStopped) return;
    this.isSnapshotsLoaded = true;
    this.listingFailure = null;
    this.listingFailureCode = null;
    if (payload === null) {
      // The route itself did not answer, which says nothing about the backups.
      this.isSnapshotsErrored = true;
      this.snapshotsErrorDetail = "";
      this.listingFailure = backupListingFailure(listed);
      this.listingFailureCode = errorCodeFromBody(outcomeOf(listed).body);
      this.deps.redraw();
      return;
    }
    this.isConfigured = payload.is_configured === true;
    // A listing the workspace itself gave says nothing of where its backup
    // credentials are kept: this computer answers that.
    const isThisComputerAsked =
      payload.is_restorable_from_this_device_only === undefined ||
      payload.is_master_password_needed_for_own_storage === undefined;
    this.takeCredentialFacts(payload);
    if (isThisComputerAsked) void this.loadCredentialFactsFromThisComputer();
    this.isBackingUp = payload.is_backing_up === true;
    this.isSnapshotsErrored = Boolean(payload.snapshots_error);
    this.snapshotsErrorDetail = payload.snapshots_error ?? "";
    this.snapshots = payload.snapshots ?? [];
    this.snapshotsTotal =
      typeof payload.snapshots_total === "number"
        ? payload.snapshots_total
        : this.snapshots.length;
    this.deps.redraw();
  }

  /** Keep what a listing says of where the workspace's backup credentials
   * are kept; what it leaves out stays as it was. */
  private takeCredentialFacts(payload: BackupsListingPayload): void {
    if (payload.is_restorable_from_this_device_only !== undefined)
      this.isRestorableFromThisDeviceOnly = payload.is_restorable_from_this_device_only;
    if (payload.is_master_password_needed_for_own_storage !== undefined)
      this.isMasterPasswordNeededForOwnStorage = payload.is_master_password_needed_for_own_storage;
    if (payload.is_master_password_question_raised_by_enabling !== undefined)
      this.isQuestionRaisedByEnabling = payload.is_master_password_question_raised_by_enabling;
  }

  /** What the computer that keeps the workspace's credentials says of them
   * with its own listing. A platform with no such computer is asked nothing. */
  private async loadCredentialFactsFromThisComputer(): Promise<void> {
    const payload = readOrNull(
      await askComputer(this.deps.platform, "hasBackupServiceCheck", (computer) =>
        computer.backups.list(this.agentId, { limit: 1 }),
      ),
    ) as BackupsListingPayload | null;
    if (this.isStopped || payload === null) return;
    this.takeCredentialFacts(payload);
    this.deps.redraw();
  }

  async loadCheck(): Promise<void> {
    // The check is this computer's: a platform without one has no verdict
    // to wait for.
    if (!this.deps.platform.capabilities.hasBackupServiceCheck) {
      this.isCheckLoading = false;
      return;
    }
    this.isCheckLoading = true;
    const payload = readOrNull(
      await askComputer(
        this.deps.platform,
        "hasBackupServiceCheck",
        (computer) => computer.backups.check(this.agentId),
      ),
    ) as BackupCheckPayload | null;
    if (this.isStopped) return;
    this.isCheckLoading = false;
    // A verdict that did not arrive leaves `check` null, which the group reads
    // as "no verdict" -- never as a clean bill of health.
    this.check = payload;
    this.deps.redraw();
  }

  private get isTurnedOff(): boolean {
    return isBackupsTurnedOff(this.isConfigured, this.reading);
  }

  /** How the workspace's backup runs stand, as it says itself; null for a
   * workspace that says nothing of them, or that has stopped answering. */
  get runs(): BackupRuns | null {
    const reading = this.reading;
    return reading !== null && reading.isCurrent ? reading.state.runs : null;
  }

  /** Whether saving `provider` as where the backups go raises the question of setting a master password:
   * it turns backups on, or names a destination, for a workspace that has none, and the account has yet to
   * answer. Backups that are already on were answered for when they were turned on. */
  isMasterPasswordQuestionRaisedBySaving(provider: string): boolean {
    return provider !== "NONE" && this.isTurnedOff && this.isQuestionRaisedByEnabling;
  }

  /** The account answered the question, so saving raises it no more. */
  noteMasterPasswordQuestionAnswered(): void {
    this.isQuestionRaisedByEnabling = false;
  }

  /** What the workspace's backups are doing, or "" when `statusError` says it instead. */
  get statusLine(): string {
    const runs = this.runs;
    if (runs !== null) return backupRunsLine(runs);
    // CLEANUP: the line drawn from the listing below goes, with `statusError`,
    // once every supported workspace answers how its backup runs stand
    // (`runs` in its backup state). It stays for a workspace that does not
    // answer, where this computer's listing is all there is.
    if (!this.isSnapshotsLoaded) return "Loading backup status...";
    if (this.isBackingUp) return "Backing up now...";
    const newest = this.snapshots.length > 0 ? this.snapshots[0].time : null;
    if (newest !== null)
      return `Last backup: ${new Date(newest).toLocaleString()}`;
    if (this.isSnapshotsErrored) return "";
    if (this.isTurnedOff) return "Backups are turned off for this workspace.";
    // The workspace's own account says why a destination has no backups yet.
    if (!this.isConfigured) return "";
    return "No successful backup yet.";
  }

  /** The status the listing could not establish, or null when it could. A
   * workspace that says how its runs stand needs no listing for it. */
  get statusError(): UserFacingError | null {
    if (this.runs !== null) return null;
    if (!this.isSnapshotsLoaded || this.isBackingUp || !this.isSnapshotsErrored)
      return null;
    if (this.snapshots.length > 0) return null;
    return {
      message: fallbackErrorSentence(
        "Imbue Studio couldn't check this workspace's backups",
      ),
      details: this.snapshotsErrorDetail,
    };
  }

  /** What the service check concluded, or "" when it reached no verdict. */
  get checkLine(): string {
    const state = this.check?.check_state;
    if (state === "DISABLED")
      return "Backup service verification is disabled for this workspace.";
    if (state === "OFFLINE")
      return "This workspace is offline; its backups will be checked when it is back online.";
    if (state === "OK") return "The backup service is up to date.";
    return "";
  }

  /** Whether the service check has finished without reaching a verdict: it
   * could not run, did not answer in time, or its route did not answer. Kept
   * apart from a clean result, which it must never read as. */
  get isCheckVerdictMissing(): boolean {
    if (this.isCheckLoading) return false;
    return this.check === null || this.check.check_state === "UNKNOWN";
  }

  /** Why the recent-backups table is empty, or null when there are rows to show. */
  get emptyHistoryMessage(): string | null {
    if (!this.isSnapshotsLoaded) return "Loading backup history...";
    // Before the configured check, and in the order `statusLine` uses: a route
    // that did not answer leaves `isConfigured` at its default, which is not a
    // reading of anything.
    if (this.isSnapshotsErrored) return backupHistoryLoadError("").message;
    if (this.isTurnedOff) return BACKUP_PROBLEM_LABELS.NOT_CONFIGURED;
    if (!this.isConfigured) return "No backups yet.";
    if (this.snapshots.length > 0) return null;
    return this.isBackingUp || this.runs?.state === "RUNNING"
      ? "Backing up now... the first backup will appear shortly."
      : "No backups yet. The first backup runs within the hour.";
  }

  /** Whether "Back up now" is offered: the workspace answers, its backups
   * are set up, and it says how its runs stand, which a template that takes
   * the request does. */
  get isBackupRunOffered(): boolean {
    return this.runs !== null;
  }

  /** Whether a backup is being taken, or one this page asked for is yet to
   * be. */
  get isBackupRunning(): boolean {
    return this.isBackupRequested || this.runs?.state === "RUNNING";
  }

  /** Ask the workspace for a backup now, and read it until that backup has
   * ended or `BACKUP_RUN_WAIT_MAX_MS` have passed. */
  async backUpNow(): Promise<void> {
    const before = this.runs;
    this.isBackupRequested = true;
    this.backupRunError = null;
    this.deps.redraw();
    const started = await this.deps.platform.workspace.backupService.startRun(
      this.agentId,
    );
    if (this.isStopped) return;
    if (!started.ok) {
      this.isBackupRequested = false;
      this.backupRunError = errorFromSentenceResponse(
        "Couldn't start a backup of this workspace",
        outcomeOf(started),
      );
      this.deps.redraw();
      return;
    }
    this.deps.redraw();
    this.awaitBackupRunEnd(before, 0);
  }

  private awaitBackupRunEnd(before: BackupRuns | null, waitedMs: number): void {
    this.deps.schedule(() => {
      if (this.isStopped) return;
      const runs = this.runs;
      const isEnded =
        runs !== null &&
        runs.state !== "RUNNING" &&
        (runs.last_success_at !== (before?.last_success_at ?? null) ||
          runs.last_failure_at !== (before?.last_failure_at ?? null));
      const waited = waitedMs + BACKUP_RUN_POLL_INTERVAL_MS;
      if (isEnded || waited >= BACKUP_RUN_WAIT_MAX_MS) {
        this.isBackupRequested = false;
        this.followRuns();
        this.deps.redraw();
        return;
      }
      this.deps.platform.workspace.readings.refresh(this.agentId);
      this.awaitBackupRunEnd(before, waited);
    }, BACKUP_RUN_POLL_INTERVAL_MS);
  }

  /** How long the workspace waits between two backups, as it says itself;
   * null for a workspace that does not say, or that has stopped answering. */
  private get saidIntervalSeconds(): number | null {
    const reading = this.reading;
    return reading !== null && reading.isCurrent
      ? (reading.state.settings?.interval_seconds ?? null)
      : null;
  }

  /** How long the workspace waits between two backups: what this page last
   * asked for while the workspace still names the interval that change
   * replaces, and the workspace's own word otherwise. Null for a workspace
   * that does not say, or that has stopped answering. */
  get intervalSeconds(): number | null {
    const said = this.saidIntervalSeconds;
    const change = this.intervalChange;
    return change !== null && change.replaced === said ? change.asked : said;
  }

  /** Let go of the change this page asked for once the workspace names
   * another interval than the one it replaced: from then on the workspace's
   * own word is shown, whoever changes it next. */
  followSettings(): void {
    const change = this.intervalChange;
    if (change === null || this.isIntervalPending) return;
    if (this.saidIntervalSeconds !== change.replaced)
      this.intervalChange = null;
  }

  async changeInterval(intervalSeconds: number): Promise<void> {
    const replaced = this.saidIntervalSeconds;
    this.intervalChange =
      replaced === null ? null : { asked: intervalSeconds, replaced };
    this.isIntervalPending = true;
    this.intervalError = null;
    this.deps.redraw();
    const written = await this.deps.platform.workspace.backupService.setInterval(
      this.agentId,
      intervalSeconds,
    );
    if (this.isStopped) return;
    this.isIntervalPending = false;
    if (!written.ok) {
      this.intervalChange = null;
      this.intervalError = errorFromSentenceResponse(
        "Couldn't change how often this workspace backs up",
        outcomeOf(written),
      );
    }
    this.deps.redraw();
  }

  get isViewAllShown(): boolean {
    return this.snapshotsTotal > BACKUP_SETTINGS_RECENT_LIMIT;
  }

  /** The installed / required / would-install versions, or "" when none are known. */
  get versionLine(): string {
    const check = this.check;
    if (check === null) return "";
    const parts: string[] = [];
    if (check.installed_version)
      parts.push(`Installed backup service: ${check.installed_version}`);
    if (check.minimum_version)
      parts.push(`minimum required: ${check.minimum_version}`);
    if (
      check.update_target_version &&
      check.update_target_version !== check.minimum_version
    ) {
      parts.push(`update installs: ${check.update_target_version}`);
    }
    return parts.join(" / ");
  }

  /** Every problem the check found, in plain words. A workspace that names
   * a destination and has no credentials in place yet is not turned off, as
   * the check words it: its own account says how its setup stands. */
  get problemLines(): string[] {
    const check = this.check;
    if (check === null || check.check_state !== "PROBLEMS") return [];
    const reading = this.reading;
    const isDestinationNamed =
      reading !== null && reading.state.destination !== "NONE";
    return (check.problems ?? [])
      .filter(
        (problem) => !(problem === "NOT_CONFIGURED" && isDestinationNamed),
      )
      .map((problem) => BACKUP_PROBLEM_LABELS[problem] ?? problem);
  }

  /** Whether "Update backup software" fixes any of the problems the check
   * found; turning backups on (NOT_CONFIGURED) is the storage form's job. */
  get isProblemFixedByUpdate(): boolean {
    const check = this.check;
    if (check === null || check.check_state !== "PROBLEMS") return false;
    return (check.problems ?? []).some(
      (problem) => problem !== "NOT_CONFIGURED",
    );
  }

  /** The check's own account of what it ran into, for See details under the
   * problems; "" when it has none. */
  get problemDetail(): string {
    const check = this.check;
    if (check === null || check.check_state !== "PROBLEMS") return "";
    return check.check_detail ?? "";
  }

  /** Whether the update is offered at all.
   *
   * It is an idempotent converge, so it stays on offer even for a machine that
   * reports no problems -- resetting a wedged backup service is exactly what it
   * is for. The two exceptions are a machine that cannot be reached to run it,
   * and one the server would refuse anyway for being too old.
   */
  isUpdateOffered(isRecreationRequired: boolean): boolean {
    if (isRecreationRequired) return false;
    return this.check?.check_state !== "OFFLINE";
  }

  get isRestoreDisabledByCheck(): boolean {
    return this.check?.check_state === "OFFLINE";
  }

  /** The workspace's own word where it gives one now. A workspace that has
   * stopped answering holds what it said last, while the platform keeps a
   * change made since for it: the check's word is then the one to show.
   * Verification defaults to on, so an unread verdict must not read as off. */
  get isVerificationEnabled(): boolean {
    const reading = this.reading;
    if (reading !== null && reading.isCurrent)
      return reading.state.is_verification_enabled;
    return this.check?.is_verification_enabled !== false;
  }

  async toggleVerification(): Promise<void> {
    await this.changeVerification(!this.isVerificationEnabled);
  }

  /** Whether the verification change that failed can be sent again: not one
   * refused for a workspace this build is too old for, nor one a lapsed
   * window login refused. */
  get isVerificationRetryOffered(): boolean {
    return this.failedVerificationTarget !== null;
  }

  /** Send the verification change that failed again. */
  async retryVerificationChange(): Promise<void> {
    if (this.failedVerificationTarget === null) return;
    await this.changeVerification(this.failedVerificationTarget);
  }

  private async changeVerification(target: boolean): Promise<void> {
    this.isVerificationPending = true;
    this.verificationError = null;
    this.isVerificationReconnectNeeded = false;
    this.failedVerificationTarget = null;
    this.deps.redraw();
    const sent =
      await this.deps.platform.workspace.backupService.setVerification(
        this.agentId,
        { enabled: target },
      );
    const result = writeOutcome(sent);
    if (this.isStopped) return;
    if (result.status >= 400 || result.status === 0) {
      this.isVerificationPending = false;
      // The refusal of a workspace this build is too old for says what to
      // do, and so does the refusal of a window whose login has lapsed:
      // trying again changes neither.
      const isTooNew = errorCodeFromBody(result.body) === NEWER_WORKSPACE_CODE;
      this.isVerificationReconnectNeeded = !sent.ok && isReconnectNeeded(sent);
      this.verificationError = this.isVerificationReconnectNeeded
        ? reconnectError(result)
        : {
            message: isTooNew
              ? errorMessageFromBody(result.body, NEWER_WORKSPACE_SENTENCE)
              : "Could not change the verification setting. Try again.",
            details: responseDetails(result),
          };
      this.failedVerificationTarget =
        isTooNew || this.isVerificationReconnectNeeded ? null : target;
      this.deps.redraw();
      return;
    }
    // Re-reading also re-runs the (slow) service check, so the pending flag
    // stays up until the fresh verdict lands rather than snapping back to a
    // stale one.
    await this.loadCheck();
    if (this.isStopped) return;
    this.isVerificationPending = false;
    this.deps.redraw();
  }
}

export interface DestroyedWorkspaceRow {
  agent_id: string;
  display_name: string;
  is_orphan: boolean;
  account_label: string;
  destroyed_at_display: string;
  days_left_display: string;
  has_backup: boolean;
  can_download: boolean;
  is_locked: boolean;
  can_delete: boolean;
  delete_hint: string;
  /** How much the backup holds, in words; absent where the listing does not say. */
  size_display?: string;
  /** Where the backup is downloaded, for a row that offers no download here. */
  download_hint?: string;
}

interface DestroyedWorkspacesPayload {
  retention_days: number;
  rows: DestroyedWorkspaceRow[];
}

/** A Remove that did not delete its backup: how it is told, and the row it
 * was for, so Try again sends the same delete. */
export interface DeleteBackupFailure {
  agentId: string;
  notice: RefusalNotice;
}

/** The recently-destroyed page: rows + retention header + delete/download actions. */
export class DestroyedWorkspacesModel {
  rows: DestroyedWorkspaceRow[] = [];
  retentionDays = 0;
  isLoaded = false;
  /** Why the rows could not be read, shown in their place. */
  loadError: UserFacingError | null = null;
  /** Why the last Remove could not delete its backup, if it could not. */
  deleteFailure: DeleteBackupFailure | null = null;
  /** The row whose Remove has been armed (inline confirm), if any. */
  armedDeleteAgentId: string | null = null;
  downloadingAgentIds = new Set<string>();
  deletingAgentIds = new Set<string>();

  private readonly deps: LifecycleDeps;

  constructor(deps: LifecycleDeps) {
    this.deps = deps;
  }

  async load(): Promise<void> {
    const payload = readOrNull(
      await this.deps.platform.account.destroyedWorkspaces.list(),
    ) as DestroyedWorkspacesPayload | null;
    if (payload === null) {
      this.loadError = {
        message: "Could not load recently destroyed workspaces.",
        details: "",
      };
      this.isLoaded = true;
      this.deps.redraw();
      return;
    }
    this.loadError = null;
    this.rows = payload.rows;
    this.retentionDays = payload.retention_days;
    this.isLoaded = true;
    this.deps.redraw();
  }

  async deleteBackup(agentId: string): Promise<void> {
    this.armedDeleteAgentId = null;
    this.deleteFailure = null;
    this.deletingAgentIds.add(agentId);
    this.deps.redraw();
    const result = writeOutcome(
      await this.deps.platform.account.destroyedWorkspaces.deleteBackup(
        agentId,
      ),
    );
    this.deletingAgentIds.delete(agentId);
    // A 404 is the backup already gone: the list, read again, shows that.
    if (
      (result.status >= 400 || result.status === 0) &&
      result.status !== 404
    ) {
      this.deleteFailure = {
        agentId,
        notice: deleteBackupFailureFor(result),
      };
      this.deps.redraw();
      return;
    }
    await this.load();
  }
}

/** How a Remove on the recently-destroyed page that did not delete its backup
 * is told: the restart remedy for a lapsed window login, else a Try again. */
export function deleteBackupFailureFor(outcome: RequestOutcome): RefusalNotice {
  if (isReconnectNeeded(outcome))
    return {
      error: reconnectError(outcome),
      isBugReportOffered: false,
      isRestartAppOffered: true,
    };
  const whatFailed = "Couldn't delete this backup";
  return {
    error: {
      message:
        outcome.status === 0
          ? NO_RESPONSE_SENTENCE
          : fallbackErrorSentence(whatFailed),
      details: responseDetails(outcome),
    },
    isBugReportOffered: outcome.status !== 0,
    isRestartAppOffered: false,
  };
}

/** "confirming": the removal finished, and its host is not yet seen gone. */
export type DestroyStatus = DestroyStep;

/** The destroy detail page driver: follows the removal, and offers retry / dismiss. */
export class DestroyingModel {
  readonly agentId: string;
  status: DestroyStatus = "running";
  logText = "";
  /** Whether the log stream failed before it delivered anything. */
  isLogUnavailable = false;
  /** Why the last Retry could not start the removal again, if it was refused. */
  retryFailure: DestroyRefusal | null = null;
  /** Set once the destroy reports done; the page routes home. */
  onDone: (() => void) | null = null;

  private readonly deps: LifecycleDeps;
  private unfollow: (() => void) | null = null;

  constructor(agentId: string, deps: LifecycleDeps) {
    this.agentId = agentId;
    this.deps = deps;
  }

  start(): void {
    this.follow(
      this.deps.platform.lifecycle.workspaces.destroyUnderWay(
        this.agentId,
        operationOptionsOf(this.deps),
      ),
    );
  }

  stop(): void {
    this.unfollow?.();
    this.unfollow = null;
  }

  async retry(): Promise<void> {
    this.retryFailure = null;
    const started = await this.deps.platform.lifecycle.workspaces.destroy(
      this.agentId,
      operationOptionsOf(this.deps),
    );
    if (!started.ok) {
      this.retryFailure = destroyDispatchFailureFor({
        status: started.status,
        body: started.body,
      });
      this.deps.redraw();
      return;
    }
    this.logText = "";
    this.isLogUnavailable = false;
    this.status = "running";
    this.deps.redraw();
    this.follow(started.body);
  }

  async dismiss(): Promise<void> {
    await askComputer(this.deps.platform, "hasComputer", (computer) =>
      computer.failedDestroys.dismiss(this.agentId),
    );
    this.onDone?.();
  }

  private follow(operation: Operation<DestroyStep, DestroyEnd>): void {
    this.stop();
    this.unfollow = operation.subscribe((progress) =>
      this.applyProgress(progress),
    );
  }

  private applyProgress(progress: OperationProgress<DestroyStep>): void {
    const logText = progress.logLines.join("\n");
    const isStatusNew = progress.step !== this.status;
    if (
      !isStatusNew &&
      logText === this.logText &&
      progress.isLogUnavailable === this.isLogUnavailable
    )
      return;
    this.logText = logText;
    this.isLogUnavailable = progress.isLogUnavailable;
    this.status = progress.step;
    this.deps.redraw();
    if (isStatusNew && progress.step === "done") this.onDone?.();
  }
}

export interface RecoveryInfo {
  agent_id: string;
  workspace_name: string;
  health: string;
  health_error: string;
  /** Which recovery is in flight, or which one failed. A full stop+start
   * bounce is only ever dispatched by the user's own click, so "restart" is
   * what makes "Restarting" an honest claim rather than a guess. Null outside a
   * recovery. */
  recovery_kind: RecoveryKind | null;
  /** Which step of a failed recovery failed; null unless health is recovery_failed. */
  recovery_failure_cause?: RecoveryFailureCause | null;
  ssh_command: string;
  is_host_offline: boolean;
  device_environment: EnvironmentCondition;
  is_backend_unreachable: boolean;
  provider_label: string;
  unreachable_reason: string;
  /** The concise next step the provider named for its error ("start Docker"),
   * "" when it named none. */
  unreachable_remediation?: string;
  /** Whether the machine refused this device's connection key, rather than the
   * provider reporting an error of its own. */
  is_access_rejected?: boolean;
  is_device_cannot_connect: boolean;
  device_error_detail: string;
}

/** The workspace operations the app runs one at a time (WorkspaceOperationKind). */
type WorkspaceOperationKind = "RECOVERY" | "BACKUP_UPDATE" | "BACKUP_CONFIGURE" | "BACKUP_RESTORE";

/** What each operation that can hold the workspace is doing, for the sentence
 * that refuses a restart while it runs. */
const OPERATION_IN_PROGRESS_PHRASES: Record<WorkspaceOperationKind, string> = {
  RECOVERY: "bringing it back",
  BACKUP_UPDATE: "updating its backup software",
  BACKUP_CONFIGURE: "changing its backup settings",
  BACKUP_RESTORE: "restoring a backup",
};

function isWorkspaceOperationKind(value: string): value is WorkspaceOperationKind {
  return Object.prototype.hasOwnProperty.call(OPERATION_IN_PROGRESS_PHRASES, value);
}

/** The error for a restart (or start) the app refused to begin. */
export function recoveryDispatchError(kind: RecoveryKind, outcome: RequestOutcome): UserFacingError {
  const operationKind = operationKindFromBody(outcome.body);
  if (outcome.status === 409 && operationKind !== null) {
    const doing = isWorkspaceOperationKind(operationKind)
      ? OPERATION_IN_PROGRESS_PHRASES[operationKind]
      : "with something else";
    return {
      message: `Imbue Studio is already working on this workspace (${doing}). Wait for that to finish, then try again.`,
      details: responseDetails(outcome),
    };
  }
  const whatFailed =
    kind === "start" ? "Imbue Studio couldn't start this workspace" : "Imbue Studio couldn't restart this workspace";
  return errorFromResponse(whatFailed, outcome);
}

/**
 * The sentence for a recovery that failed, by the step that failed and the
 * kind of recovery that ran. The app's own start is not called a restart: it
 * only starts the workspace, and may find it already running.
 */
export function recoveryFailureSentence(
  cause: RecoveryFailureCause | null,
  kind: RecoveryKind | null,
): string {
  const verb = kind === "restart" ? "restart" : "start";
  switch (cause) {
    case "PROVIDER_UNREACHABLE":
      return fallbackErrorSentence(
        `Imbue Studio couldn't reach the service that runs this workspace, so it couldn't ${verb} it`,
      );
    case "WORKSPACE_NOT_FOUND":
      return fallbackErrorSentence(
        `Imbue Studio lost track of this workspace, so it couldn't ${verb} it`,
      );
    case "LOST_AFTER_START":
      return fallbackErrorSentence(
        "Imbue Studio started this workspace, then lost track of it, so it can't tell whether it's back",
      );
    case "NOT_ANSWERING_AFTER_START":
      return fallbackErrorSentence(
        "Imbue Studio tried to bring this workspace back, but it still isn't answering",
      );
    case "HOST_KEY_MISMATCH":
      return (
        "Something has gone wrong with this device's connection to this workspace, and Imbue Studio " +
        "can't fix it automatically. *Report a bug* so we can look into it."
      );
    case "STEP_FAILED":
    case "WORKER_NOT_STARTED":
    case "WORKER_CRASHED":
    case null:
      return fallbackErrorSentence(`Imbue Studio couldn't ${verb} this workspace`);
  }
}

/** What the recovery card shows when it cannot read the workspace's state. */
export const RECOVERY_LOAD_ERROR: UserFacingError = {
  message: "Imbue Studio can't read this workspace's status right now.",
  details: "The workspace's recovery state could not be read from Imbue Studio.",
};

/** What a declined start says when the app reported no reason of its own. */
const RECOVERY_DECLINED_FALLBACK_MESSAGE =
  "The workspace could not be started right now. Nothing was changed.";

/**
 * The recovery card's driver: follow the machine's recovery state, dispatch a
 * recovery, and follow it (status + log stream) to a terminal state. Never
 * navigates on its own -- the surfaces offer links.
 *
 * The state is re-read for as long as a card is mounted, not sampled once when
 * it opened. A recovery episode is exactly when the app's picture of a machine
 * is changing: discovery re-observes the host, a provider error lands or
 * clears, something else restarts it. A card that had frozen its first reading
 * would keep describing a condition that had already been superseded, and go on
 * offering the action that suited it.
 */
export class RecoveryModel {
  readonly workspaceAnyId: string;
  info: RecoveryInfo | null = null;
  loadError: UserFacingError | null = null;
  isRecoveryRunning = false;
  /** Which recovery *this model dispatched*, or null when the one it is
   * following was dispatched elsewhere and only attached to. A surface
   * describing a recovery in flight needs the difference: its own click is known
   * from the click, while an unattended or other-window dispatch is only ever
   * as good as what the tracker publishes about it. */
  dispatchedRecoveryKind: RecoveryKind | null = null;
  /** Which recovery this model is following: its own dispatch's kind, or the
   * tracker's word for one it attached to (null when the tracker gave none). */
  followedRecoveryKind: RecoveryKind | null = null;
  /** Why this card's own restart was refused or failed. */
  recoveryError: UserFacingError | null = null;
  /** Whether this card stopped following a restart whose status it could not
   * read; the workspace's own state above keeps updating. */
  isRecoveryFollowLost = false;
  /** The reason a start was refused before it changed anything (an operator
   * holds the machine): an outcome that is neither a success -- the machine is
   * not answering -- nor a failure of the machine or this device. */
  recoveryNotice: string | null = null;
  isRecoverySucceeded = false;
  logLines: string[] = [];

  private readonly deps: LifecycleDeps;
  /** The recovery being followed, or the last one that was. */
  private recovery: Operation<RecoveryStep, RecoveryEnd> | null = null;
  private unfollowRecovery: (() => void) | null = null;
  private isStopped = false;

  constructor(workspaceAnyId: string, deps: LifecycleDeps) {
    this.workspaceAnyId = workspaceAnyId;
    this.deps = deps;
  }

  get agentId(): string | null {
    return this.info?.agent_id ?? null;
  }

  async load(): Promise<void> {
    const payload = await this.fetchInfo();
    // A card removed while its first read was in flight adopts nothing and arms
    // nothing. Leaving `info` null is also what keeps the surfaces' own
    // post-load work off a dead model -- the recovery page's ?intent=restart
    // dispatches on this promise, and dispatchRecovery no-ops without an agent id.
    if (this.isStopped) return;
    // The poll is armed either way. A first read that fails is no more final
    // than any later one -- it is the local app's own endpoint, mid-episode --
    // and without the poll the surface would hold that error until the window
    // was reloaded, while the machine recovered behind it.
    if (payload === null) {
      this.loadError = RECOVERY_LOAD_ERROR;
    } else {
      this.applyInfo(payload);
    }
    this.pollInfoSoon();
    this.deps.redraw();
  }

  stop(): void {
    this.isStopped = true;
    this.unfollowRecovery?.();
    this.unfollowRecovery = null;
  }

  private async fetchInfo(): Promise<RecoveryInfo | null> {
    return readOrNull(
      await this.deps.platform.lifecycle.recovery.state(this.workspaceAnyId),
    ) as RecoveryInfo | null;
  }

  /**
   * Adopt a reading of the machine's state.
   *
   * Only ``info`` is written: the recovery fields belong to a recovery this
   * model is running and are owned by ``dispatchRecovery`` /
   * ``applyRecoveryEnd``, which follow the operation itself rather than the
   * tracker's summary of it.
   *
   * A recovery this model is not already running is attached to, so one
   * dispatched elsewhere -- the unattended start, or the same machine's card in
   * another window -- shows its progress and its logs here too. Attaching
   * clears the previous recovery's outcome, which describes a different run.
   * Readings taken before a recovery this model was following reported its
   * outcome never get here (``pollInfoOnce`` drops them), so an outcome is
   * only ever cleared by a recovery that started after it.
   *
   * The one recovery never attached to is the one this model has already given
   * up following (the operation's result is a failure). The tracker goes on reporting
   * it as running -- that is the state whose status could not be read -- so
   * attaching would clear the lost-contact report and start the bound over,
   * every poll, for as long as the tracker says so. The tracker leaving
   * "recovering" ends that run, and the next one is a different recovery.
   */
  private applyInfo(payload: RecoveryInfo): void {
    this.info = payload;
    // A declined start's notice describes a machine that is not answering;
    // once it is (the operator's start landed), the notice is stale.
    if (payload.health === "healthy" && !payload.is_host_offline)
      this.recoveryNotice = null;
    if (payload.health !== "recovering") {
      this.isRecoveryFollowAbandoned = false;
      // The run it lost track of has ended; the heading now says where the
      // workspace ended up.
      this.isRecoveryFollowLost = false;
      return;
    }
    if (
      this.isRecoveryRunning ||
      this.isRecoveryFollowAbandoned ||
      this.isStopped
    )
      return;
    this.isRecoveryRunning = true;
    // Attached, not dispatched: this model has no first-hand account of what
    // was run, so a surface must take the tracker's word for which it was.
    this.dispatchedRecoveryKind = null;
    this.followedRecoveryKind = payload.recovery_kind;
    this.isRecoverySucceeded = false;
    this.recoveryError = null;
    this.isRecoveryFollowLost = false;
    this.recoveryNotice = null;
    this.logLines = [];
    this.followRecovery(
      this.deps.platform.lifecycle.recovery.recoveryUnderWay(
        payload.agent_id,
        operationOptionsOf(this.deps),
      ),
    );
  }

  private pollInfoSoon(): void {
    this.deps.schedule(
      () => void this.pollInfoOnce(),
      OPERATION_POLL_INTERVAL_MS,
    );
  }

  async pollInfoOnce(): Promise<void> {
    if (this.isStopped) return;
    const outcomeCount = this.recoveryOutcomeCount;
    const payload = await this.fetchInfo();
    if (this.isStopped) return;
    // A failed read is not news about the machine. The last good reading stays
    // on screen -- replacing a described condition with a fetch error would
    // tell the user less than they already had -- and the poll keeps running,
    // unbounded on purpose: this loop lives only as long as the card is open,
    // and the endpoint it reads is the local app's own.
    //
    // A reading that was in flight while the recovery being followed reported
    // its outcome is dropped whole: the server moves the tracker out of
    // "recovering" before the operation reports done, so such a reading still
    // says "recovering" and would re-report a recovery that has finished.
    if (payload !== null && outcomeCount === this.recoveryOutcomeCount) {
      this.loadError = null;
      this.applyInfo(payload);
      this.deps.redraw();
    }
    this.pollInfoSoon();
  }

  /** How many recoveries this model was following have reported an outcome.
   * Stamped on each recovery-info read so a late one can be told apart from a
   * current one. */
  private recoveryOutcomeCount = 0;
  /** Whether the recovery the tracker is still reporting is one this model has
   * stopped following. Cleared by the tracker leaving "recovering", and by a
   * recovery dispatched from here. */
  private isRecoveryFollowAbandoned = false;

  /**
   * Dispatch a host recovery for this machine and follow it.
   *
   * ``kind`` of "start" skips the stop step, running only the idempotent ``mngr
   * start``: the "open this stopped machine" click-through, which has nothing
   * to bounce. The card's own Restart workspace button asks for "restart", since
   * it may be aimed at a running-but-wedged container that only a bounce fixes.
   */
  async dispatchRecovery(kind: RecoveryKind = "restart"): Promise<void> {
    const agentId = this.agentId;
    if (agentId === null || this.isRecoveryRunning) return;
    this.isRecoveryRunning = true;
    this.dispatchedRecoveryKind = kind;
    this.followedRecoveryKind = kind;
    this.recoveryError = null;
    this.isRecoveryFollowLost = false;
    this.recoveryNotice = null;
    this.isRecoverySucceeded = false;
    this.isRecoveryFollowAbandoned = false;
    this.logLines = [];
    this.deps.redraw();
    const started = await this.deps.platform.lifecycle.recovery.recover(
      agentId,
      kind,
      operationOptionsOf(this.deps),
    );
    // The card may have gone away while the request was in flight; a stopped
    // model must not follow a recovery nothing will ever stop following.
    if (this.isStopped) return;
    // A request nothing answered dispatched nothing, as a refused one did.
    if (!started.ok) {
      this.isRecoveryRunning = false;
      this.recoveryError = recoveryDispatchError(kind, {
        status: started.status,
        body: started.body,
      });
      this.deps.redraw();
      return;
    }
    this.followRecovery(started.body);
  }

  /** Follow a recovery to its end. The one followed before is let go of,
   * which is what stops its output arriving. */
  private followRecovery(operation: Operation<RecoveryStep, RecoveryEnd>): void {
    this.unfollowRecovery?.();
    this.recovery = operation;
    this.unfollowRecovery = operation.subscribe((progress) => {
      if (progress.logLines.length === this.logLines.length) return;
      this.logLines = [...progress.logLines];
      this.deps.redraw();
    });
    void operation.result.then((result) =>
      this.applyRecoveryEnd(operation, result),
    );
  }

  private applyRecoveryEnd(
    operation: Operation<RecoveryStep, RecoveryEnd>,
    result: ClientResult<RecoveryEnd>,
  ): void {
    if (this.isStopped || this.recovery !== operation) return;
    this.isRecoveryRunning = false;
    if (!result.ok) {
      // The recovery's status could not be read for a bounded run of checks.
      // The tracker still calls this recovery running, and will until it
      // ends. Marking it abandoned is what keeps the recovery-info poll from
      // re-attaching to it and starting this same bounded run over.
      this.isRecoveryFollowAbandoned = true;
      // The card's own state poll is a separate loop, still running against
      // the same origin, and it is what reports where the machine ended up.
      this.isRecoveryFollowLost = true;
      this.deps.redraw();
      return;
    }
    this.recoveryOutcomeCount += 1;
    const end = result.body;
    if (end.outcome === "declined") {
      // Refused before anything changed: the machine is no more answering
      // than before, so this is not a success the page may leave on.
      this.recoveryNotice = end.reason ?? RECOVERY_DECLINED_FALLBACK_MESSAGE;
    } else if (end.outcome === "done") {
      this.isRecoverySucceeded = true;
    } else {
      // The card words this from the step that failed once the workspace's
      // state reports it; until then it has only the operation's own account.
      this.recoveryError = {
        message: recoveryFailureSentence(null, this.followedRecoveryKind),
        details: end.error,
      };
    }
    this.deps.redraw();
  }
}

/** Browser-default dependency wiring (pages use this; tests inject fakes). */
export function browserLifecycleDeps(redraw: () => void): LifecycleDeps {
  return {
    platform: getPlatform(),
    schedule(callback: () => void, delayMs: number): void {
      setTimeout(callback, delayMs);
    },
    redraw,
  };
}

/** How a download a page asked for began: under way, or why it is not. */
export type BackupDownloadStart =
  | { readonly isStarted: true }
  | { readonly isStarted: false; readonly message: string };

const DOWNLOAD_FAILED_SENTENCE = "Could not download this backup.";
export const DOWNLOAD_NOT_PREPARED_SENTENCE =
  "This backup could not be prepared for download. Try again.";

/** What each refusal of a download says, by its code. */
const DOWNLOAD_REFUSAL_SENTENCES: Readonly<Record<string, string>> = {
  [EXPORT_RUNNING_CODE]:
    "Another download of this workspace's backups is being prepared. Try again when it has finished.",
  [BACKUP_OPERATION_RUNNING_CODE]:
    "Another backup task is running in this workspace. Try again when it has finished.",
  [NO_ROOM_TO_EXPORT_CODE]:
    "This workspace has too little free disk to prepare a download.",
  [UNKNOWN_SNAPSHOT_CODE]: "This backup is no longer kept.",
  [BACKUPS_NOT_CONFIGURED_CODE]: "Backups are turned off for this workspace.",
};

/** How long the frame a download was started in is kept. The request is the
 * frame's own until the workspace sends the zip's first bytes, which it does
 * only once it has restored the first part of the backup, and removing the
 * frame before then would end the download. One that has begun no longer
 * needs its frame. */
export const DOWNLOAD_FRAME_LIFETIME_MS = 1_800_000;

/** Have the browser save one backup as a file. An archive id names a backup
 * at one of the workspace's previous destinations; null one at the
 * destination in use. `onFailedLater` is told of a download that began and
 * then turned out to have nothing to send, which only a download fetched by
 * a frame can do. */
export async function downloadSnapshotExport(
  agentId: string,
  snapshotId: string,
  repositoryId: string | null = null,
  platform: PlatformAdapter = getPlatform(),
  onFailedLater: (message: string) => void = () => undefined,
): Promise<BackupDownloadStart> {
  const download = await platform.workspace.backupBrowser.download(
    agentId,
    snapshotId,
    repositoryId,
  );
  if (download.kind === "FAILED") {
    const outcome = outcomeOf(download.failure);
    const code = errorCodeFromBody(outcome.body) ?? "";
    return {
      isStarted: false,
      message:
        DOWNLOAD_REFUSAL_SENTENCES[code] ??
        errorMessageFromBody(outcome.body, DOWNLOAD_FAILED_SENTENCE),
    };
  }
  if (download.kind === "FRAME") {
    const frame = document.createElement("iframe");
    frame.hidden = true;
    // A browser fires no load for a response it saves as a file. A frame that
    // loads was answered a page instead: the workspace's word that it has no
    // zip to send, which the page cannot read across origins.
    frame.addEventListener("load", () => {
      frame.remove();
      onFailedLater(DOWNLOAD_NOT_PREPARED_SENTENCE);
    });
    frame.src = download.url;
    document.body.appendChild(frame);
    setTimeout(() => frame.remove(), DOWNLOAD_FRAME_LIFETIME_MS);
    return { isStarted: true };
  }
  const response = download.response;
  const disposition = response.headers.get("Content-Disposition") ?? "";
  const match = /filename="?([^"]+)"?/.exec(disposition);
  const filename = match ? match[1] : `${agentId}-backup.zip`;
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  URL.revokeObjectURL(url);
  return { isStarted: true };
}
