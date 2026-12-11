// One workspace's update row: whether the workspace is behind the newest
// supported release, and what is being done about it.
//
// What an update is doing is the workspace's own to say (`updateRecords.ts`).
// What a client decides is whether one is on offer: it compares the version
// the workspace is on with the newest it may take, against the release
// floors that move with the client's build. `composeUpdateRow` puts the two
// together, with what only this client knows, into the one model every
// surface draws.
//
// Detection is a positive read: OUT_OF_DATE only when both sides parse as
// `minds-v*` and the workspace is on an earlier minor release, or sorts
// below at all on the alpha channel; anything unreadable is UNKNOWN, never
// reported as behind.

import type {
  UiWorkspaceAutoUpdateOverride,
  UiWorkspaceUpdate,
  WorkspaceAutoUpdateMode,
} from "../feed/messages";
import type { MachineUpdateRow } from "./machineUpdateRow";
import type { QuietHoursRow } from "./ownQuietHours";
import {
  describeSkipReason,
  formatUpdateWindow,
  IN_FLIGHT_ACTIVITIES,
  isEveryReleaseOffered,
  isMindsVersionBefore,
  isSameMinorRelease,
  parseMindsVersion,
} from "./updateRecords";
import type {
  ReleaseChannel,
  UpdateActivity,
  UpdateAvailability,
  UpdateDispatchFailure,
  UpdateStartFailure,
  UpdateState,
  UpdateUnknownReason,
} from "./updateRecords";

// The oldest template release an update can still be applied to in place. A
// workspace below it is badged as needing recreation without a run being sent
// in to find that out.
export const OLDEST_IN_PLACE_UPDATABLE_VERSION = "minds-v0.3.10";

// The oldest template release with no known security issue. A workspace below
// it is prompted to update however small the gap, but only by a build whose
// ceiling is at or above it: a build that cannot deliver the fix does not
// claim to. Raised to a release's own tag by the release that fixes a
// security issue, never lowered. It stays above the in-place cutoff, so a
// workspace that needs recreating is missing the fix as well.
export const SECURITY_FLOOR_VERSION = "minds-v0.9.0";

/** One workspace's verdict against the ceiling, and why it is UNKNOWN when it is. */
export interface UpdateDetection {
  readonly availability: UpdateAvailability;
  /** Which side had no version; null whenever the verdict is not UNKNOWN,
   * and for a workspace that was never read, where neither side is known to
   * lack one. */
  readonly unknown_reason: UpdateUnknownReason | null;
}

/** Whose version the ceiling is: the client's own build, the workspace's
 * release channel as the workspace last read it, or nobody's yet, for a
 * workspace whose update state has never answered. */
export type UpdateCeilingSource = "APP" | "CHANNEL" | "UNREAD";

/** What a missing ceiling is blamed on, by whose version it would have been. */
const MISSING_CEILING_REASONS: Record<
  UpdateCeilingSource,
  UpdateUnknownReason | null
> = {
  APP: "NO_APP_VERSION",
  CHANNEL: "NO_CHANNEL_VERSION",
  // The workspace may well have read its channel's version: it never said.
  UNREAD: null,
};

/** Whether a workspace's own version predates everything an in-place update supports.
 *
 * A fact about the workspace alone, not about this build, so it is
 * answerable without a ceiling, and it gates every change that checks the
 * running release's template code out onto the workspace, not only the full
 * update. An unreadable version is never below the floor: refusing on a
 * version nobody could read would strand ordinary workspaces. */
export function isBelowInPlaceUpdateFloor(
  workspaceRef: string | null,
): boolean {
  const workspaceVersion = parseMindsVersion(workspaceRef);
  const cutoffVersion = parseMindsVersion(OLDEST_IN_PLACE_UPDATABLE_VERSION);
  if (cutoffVersion === null)
    throw new Error("The in-place update cutoff is not a minds-v* version");
  return (
    workspaceVersion !== null &&
    isMindsVersionBefore(workspaceVersion, cutoffVersion)
  );
}

/** Classify one workspace against the in-place cutoff, its machine, and the template ceiling.
 *
 * The two reasons for recreation are checked first and need only the
 * workspace's side: a template below the in-place cutoff, and a machine the
 * platform's own source says keeps its gateway for good
 * (`isMachineRecreationRequired`). Past them, both sides must parse as
 * `minds-v*`; a branch ceiling (a dev build) makes every workspace UNKNOWN.
 * With neither side readable the missing ceiling is reported, since it
 * explains every row at once. A workspace below the security floor is
 * SECURITY_UPDATE when the ceiling is not, whatever the size of the gap.
 * Otherwise only a newer minor release is prompted for: a workspace behind by
 * patch or prerelease alone is PATCH_AVAILABLE, except on a `channel` that is
 * offered every release.
 *
 * `ceilingSource` is whose version the ceiling is, which a missing one is
 * blamed on. */
export function deriveUpdateDetection(
  workspaceRef: string | null,
  ceilingRef: string | null,
  channel: ReleaseChannel,
  ceilingSource: UpdateCeilingSource = "APP",
  isMachineRecreationRequired = false,
): UpdateDetection {
  const workspaceVersion = parseMindsVersion(workspaceRef);
  const ceilingVersion = parseMindsVersion(ceilingRef);
  const securityFloorVersion = parseMindsVersion(SECURITY_FLOOR_VERSION);
  if (securityFloorVersion === null)
    throw new Error("The security floor is not a minds-v* version");
  if (isMachineRecreationRequired || isBelowInPlaceUpdateFloor(workspaceRef))
    return { availability: "NEEDS_RECREATION", unknown_reason: null };
  if (ceilingVersion === null)
    return {
      availability: "UNKNOWN",
      unknown_reason: MISSING_CEILING_REASONS[ceilingSource],
    };
  if (workspaceVersion === null)
    return { availability: "UNKNOWN", unknown_reason: "NO_MACHINE_VERSION" };
  if (
    isMindsVersionBefore(workspaceVersion, securityFloorVersion) &&
    !isMindsVersionBefore(ceilingVersion, securityFloorVersion)
  )
    return { availability: "SECURITY_UPDATE", unknown_reason: null };
  if (isMindsVersionBefore(workspaceVersion, ceilingVersion)) {
    const isPatchOnly =
      isSameMinorRelease(workspaceVersion, ceilingVersion) &&
      !isEveryReleaseOffered(channel);
    return {
      availability: isPatchOnly ? "PATCH_AVAILABLE" : "OUT_OF_DATE",
      unknown_reason: null,
    };
  }
  if (isMindsVersionBefore(ceilingVersion, workspaceVersion))
    return { availability: "APP_BEHIND", unknown_reason: null };
  return { availability: "UP_TO_DATE", unknown_reason: null };
}

/** A workspace's version against the newest it may take, as a row says it. */
export interface UpdateRowDetection extends UpdateDetection {
  readonly current_version: string;
  readonly supported_version: string;
}

/** Everything one workspace's row is composed from: the workspace's own
 * account of its updates, and what only a client knows. */
export interface UpdateRowParts {
  /** The workspace's last answer; null when it gave none. */
  readonly state: UpdateState | null;
  readonly detection: UpdateRowDetection;
  /** Whether `state` is what the last read of the workspace answered. A
   * workspace that stopped answering keeps the row it last gave. */
  readonly isCurrent: boolean;
  /** The version named for a start this client sent and has no answer to
   * yet ("" when it named none); null when no start is out. */
  readonly pendingStartTarget: string | null;
  /** Whether an apply is known to be under way that `state` does not show:
   * an apply takes the workspace's services down, so it cannot say so. */
  readonly isApplying: boolean;
  /** Why the last update this client asked for never reached the
   * workspace, or was refused by it; null once one went out, or it was
   * dismissed. */
  readonly failure: UpdateDispatchFailure | null;
}

/** What tells the user that a start the workspace accepted made no chat. */
export const START_FAILED_SENTENCE =
  "Couldn't start the update agent in this workspace. Try again. If this persists, report a bug.";
export const START_FAILED_CODE = "SPAWN_FAILED";

/** What a start the workspace accepted and then refused, or got no answer
 * for, tells the user, by its code, which the row keeps: each names its own
 * next step. Any other code is a start that failed. */
const START_REFUSAL_SENTENCES: ReadonlyMap<string, string> = new Map([
  ["CHAT_BUSY", "The Updates chat is busy. Try again once it is idle."],
  ["ALREADY_RUNNING", "An update is already starting in this workspace."],
  [
    "NO_ANSWER",
    "The Updates chat did not answer in time. Try again; if the update did start, it will show here.",
  ],
]);

function startFailureOf(
  startFailure: UpdateStartFailure,
): UpdateDispatchFailure {
  const refusal = START_REFUSAL_SENTENCES.get(startFailure.code);
  return refusal === undefined
    ? {
        message: START_FAILED_SENTENCE,
        detail: startFailure.detail,
        code: START_FAILED_CODE,
      }
    : {
        message: refusal,
        detail: startFailure.detail,
        code: startFailure.code,
      };
}

/** What the row's run is doing: the workspace's word, under what this
 * client knows that the workspace has not said yet. A start on its way reads
 * as starting, and an apply the workspace cannot report as applying. */
export function shownUpdateActivity(parts: UpdateRowParts): UpdateActivity {
  const activity = parts.state?.activity ?? "IDLE";
  const isInFlight = IN_FLIGHT_ACTIVITIES.has(activity);
  if (parts.pendingStartTarget !== null && !isInFlight) return "STARTING";
  if (parts.isApplying && activity !== "STARTING") return "APPLYING";
  return activity;
}

function isoOfEpochSeconds(epochSeconds: number | null): string | null {
  return epochSeconds === null
    ? null
    : new Date(epochSeconds * 1000).toISOString();
}

/** The row as every surface draws it. `kernel` is the machine's kernel
 * slice, which the workspace's account does not hold. Nor does it hold what
 * the machine says of its own software: `updateRowOf` adds that. */
export function composeUpdateRow(
  parts: UpdateRowParts,
  kernel: UiWorkspaceUpdate["kernel"],
): UiWorkspaceUpdate {
  const { state, detection } = parts;
  const activity = shownUpdateActivity(parts);
  // A run this client knows of that the workspace has not shown yet is not
  // the run the workspace last showed: that one's outcome and its chat must
  // not read as the new one's.
  const isRunUnseen =
    IN_FLIGHT_ACTIVITIES.has(activity) &&
    !IN_FLIGHT_ACTIVITIES.has(state?.activity ?? "IDLE");
  const run = isRunUnseen ? null : (state?.run ?? null);
  const schedule = state?.schedule ?? null;
  const startFailure = state?.start_failure ?? null;
  const failure: UpdateDispatchFailure | null = isRunUnseen
    ? null
    : (parts.failure ??
      (startFailure === null ? null : startFailureOf(startFailure)));
  const isHolding = activity === "WAITING" && (run?.is_holding ?? false);
  return {
    availability: detection.availability,
    unknown_reason: detection.unknown_reason,
    current_version: detection.current_version,
    supported_version: detection.supported_version,
    is_workspace_readable: parts.isCurrent,
    activity,
    run_started_at: isoOfEpochSeconds(run?.started_at ?? null),
    is_hold_recorded: isHolding,
    hold_detail: isHolding ? (run?.hold_detail ?? "") : "",
    target_override: parts.pendingStartTarget ?? run?.override_ref ?? "",
    verdict: run?.verdict ?? null,
    verdict_detail: run?.verdict_detail ?? "",
    in_place_compatible_ref: run?.in_place_compatible_ref ?? "",
    is_scheduled: schedule !== null,
    override_ref: schedule?.override_ref ?? "",
    is_schedule_auto_armed: schedule?.is_auto_armed ?? false,
    schedule_window_opens_at: schedule?.window_opens_at ?? null,
    schedule_window_closes_at: schedule?.window_closes_at ?? null,
    last_skip_reason: describeSkipReason(schedule?.last_skip_code ?? ""),
    needs_sign_in: state?.needs_sign_in ?? false,
    is_update_skipped: state?.is_update_skipped ?? false,
    is_decision_pending: run?.verdict === "NEEDS_DECISION",
    started_by: run?.started_by ?? null,
    dispatch_failure: failure?.message ?? "",
    dispatch_failure_detail: failure?.detail ?? "",
    dispatch_failure_code: failure?.code ?? "",
    success_note_version: state?.run?.updated_to ?? "",
    chat_agent_name: run?.chat_agent_name ?? "",
    chat_agent_id: run === null || run.is_chat_gone ? "" : run.chat_id,
    is_chat_gone: run?.is_chat_gone ?? false,
    will_self_arm: state?.will_self_arm ?? false,
    is_backup_configured: state?.is_backup_configured ?? false,
    is_auto_update_enabled: false,
    update_window: "",
    auto_update_override: null,
    release_channel: null,
    quiet_hours: null,
    kernel,
    machine: null,
  };
}

/** One workspace's own auto-update setting; a workspace without one follows the account's. */
export interface WorkspaceAutoUpdateOverride {
  /** Auto-update in its own window, or never. */
  readonly mode: WorkspaceAutoUpdateMode;
  /** Local-clock hours [start, end) for a window of its own; null for none. */
  readonly window: readonly [number, number] | null;
}

function uiAutoUpdateOverride(
  override: WorkspaceAutoUpdateOverride | null,
): UiWorkspaceAutoUpdateOverride | null {
  if (override === null) return null;
  return {
    mode: override.mode,
    window_start_hour: override.window?.[0] ?? null,
    window_end_hour: override.window?.[1] ?? null,
  };
}

/** What a row shows that the workspace's account of its updates does not hold. */
export interface UpdateRowExtras {
  readonly kernel: UiWorkspaceUpdate["kernel"];
  /** Whether the workspace has backups to fall back on, which the confirmation of an update without any keys on. */
  readonly isBackupConfigured: boolean;
  /** The workspace's own setting over its owning account's. */
  readonly isAutoUpdateEnabled: boolean;
  /** The local hours [start, end) the workspace's scheduled updates start in. */
  readonly updateWindow: readonly [number, number];
  readonly autoUpdateOverride: WorkspaceAutoUpdateOverride | null;
  /** The release channel the workspace's own update settings name; null for
   * a workspace that holds none, which follows no channel. */
  readonly releaseChannel: string | null;
  /** The quiet hours in force for the workspace, as its own update settings
   * hold them; null for a workspace that holds none. */
  readonly quietHours: QuietHoursRow | null;
  /** What the workspace's machine said of its own software
   * (`machineUpdateRow.ts`); null for a machine that was not read. */
  readonly machine: MachineUpdateRow | null;
}

/** The composed row, plus the facts about the workspace its account does not hold. */
export function updateRowOf(
  parts: UpdateRowParts,
  extras: UpdateRowExtras,
): UiWorkspaceUpdate {
  return {
    ...composeUpdateRow(parts, extras.kernel),
    is_backup_configured: extras.isBackupConfigured,
    is_auto_update_enabled: extras.isAutoUpdateEnabled,
    update_window: formatUpdateWindow(extras.updateWindow),
    auto_update_override: uiAutoUpdateOverride(extras.autoUpdateOverride),
    release_channel: extras.releaseChannel,
    quiet_hours: extras.quietHours,
    machine: extras.machine,
  };
}
