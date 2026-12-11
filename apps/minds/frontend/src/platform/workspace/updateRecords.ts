// A workspace's own account of its updates, as a client reads it: the
// document its update read answers and every write of its update routes
// answers with, the vocabulary that document is written in, and how
// `minds-v*` versions order.
//
// The workspace works out what its update is doing. A client reads that as
// it is given, and decides for itself only whether an update is on offer
// (`updateRow.ts`).

import type { JsonObject } from "../result";

export function isOneOf<Value extends string>(
  values: readonly Value[],
  value: unknown,
): value is Value {
  return (values as readonly unknown[]).includes(value);
}

export const UPDATE_VERDICTS = [
  // The workspace is now on the target ref and healthy.
  "UPDATED",
  // Applied, but something the agent could not finish needs a person.
  "UPDATED_WITH_REBUILD_ITEMS",
  // Nothing to apply. Not a failure, unlike REFUSED: a no-op is an ordinary
  // outcome for a workspace read from a stale label or with no readable version.
  "ALREADY_CURRENT",
  // The target cannot be applied in place. Surfaced like any other failure:
  // the run's own chat says why.
  "NEEDS_RECREATION",
  // A fault stopped the run and its lead could not recover from it, or the
  // lead's chat was deleted.
  "STUCK",
  // Nothing was applied, e.g. no target was admissible, or the apply rolled back.
  "REFUSED",
  // Nothing was applied: the update cannot keep something the user built. The
  // worker's branch is kept, and the user's answer in the run's own chat is
  // what lands it.
  "NEEDS_DECISION",
] as const;
/** How an update run ended. Exactly one is recorded per run. */
export type UpdateVerdict = (typeof UPDATE_VERDICTS)[number];

export const UPDATE_AVAILABILITIES = [
  // A positive read on both sides, and the workspace is at the ceiling.
  "UP_TO_DATE",
  // A positive read on both sides, and the workspace is on an earlier minor
  // release than the ceiling, or sorts below it at all on the alpha channel.
  "OUT_OF_DATE",
  // A positive read on both sides, and the workspace sorts below the ceiling
  // within its minor release, on a channel other than alpha: never prompted
  // for, but may be updated or scheduled by hand, and a workspace that arms
  // its own updates arms this one like any other.
  "PATCH_AVAILABLE",
  // A positive read on both sides, the workspace sorts below the security
  // floor, and the ceiling does not: prompted for however small the gap.
  "SECURITY_UPDATE",
  // No comparable version on one side or the other.
  "UNKNOWN",
  // The workspace is newer than the ceiling: there is nothing to run here.
  "APP_BEHIND",
  // A positive read that the workspace predates the oldest release that can
  // be updated in place: the user must create a new workspace and migrate.
  "NEEDS_RECREATION",
] as const;
/** Where a workspace's version stands against the ceiling, as far as both can be read. */
export type UpdateAvailability = (typeof UPDATE_AVAILABILITIES)[number];

export const UPDATE_UNKNOWN_REASONS = [
  // The client names no supported release, so nothing can be compared against it.
  "NO_APP_VERSION",
  // The workspace has read no version for its release channel.
  "NO_CHANNEL_VERSION",
  // No `minds-v*` version could be read for the machine itself.
  "NO_MACHINE_VERSION",
  // The workspace is too new for this client to read its update state.
  "NEWER_WORKSPACE",
] as const;
/** Which side of the comparison had no version, when the answer is UNKNOWN.
 * A branch-pinned build reads UNKNOWN for every machine, and must not be told
 * as the machine being unreadable. */
export type UpdateUnknownReason = (typeof UPDATE_UNKNOWN_REASONS)[number];

export const UPDATE_ACTIVITIES = [
  // No run in flight.
  "IDLE",
  // A start was accepted and the run's chat is still being created.
  "STARTING",
  // The run's chat exists and is preparing in its own branch and worktree;
  // the live workspace is untouched.
  "RUNNING",
  // The run's lead waits on the user: on a hold it recorded, or because
  // nothing but the user will move it or its worker.
  "WAITING",
  // The merge-and-reveal is landing. The outage of the workspace's own page
  // this causes is expected.
  "APPLYING",
  // The apply has landed and the run's chat is finishing its checks before it
  // records a verdict.
  "FINISHING",
  // The run has no verdict and nothing will carry it on. Not final: a lead
  // that comes back reads as under way again.
  "STALLED",
] as const;
/** What an update run for a workspace is doing, as the workspace says. */
export type UpdateActivity = (typeof UPDATE_ACTIVITIES)[number];

/** Named once so a surface's read and the claim of the run slot cannot
 * disagree about what "in flight" means. */
export const IN_FLIGHT_ACTIVITIES: ReadonlySet<UpdateActivity> = new Set([
  "STARTING",
  "RUNNING",
  "WAITING",
  "APPLYING",
  "FINISHING",
]);

export const UPDATE_SKIP_REASONS = [
  "UPDATE_IN_FLIGHT",
  "LEASE_HELD",
  "NEEDS_SIGN_IN",
  "DISPATCH_FAILED",
  "WINDOW_CLOSED",
] as const;
/** Why an update window closed without its scheduled run starting, as the
 * workspace's dispatcher recorded it. Every one leaves the schedule armed for
 * the next window. */
export type UpdateSkipReason = (typeof UPDATE_SKIP_REASONS)[number];
/** Every skip code this build words: the closed list, and those a workspace
 * carries in last_skip_code alone. */
const SKIP_CODES = [...UPDATE_SKIP_REASONS, "CHAT_BUSY"] as const;

// Each names the condition, not the code path. Window-relative rather than
// "last night": the window is configurable to any hours.
const SKIP_REASON_MESSAGES: Readonly<
  Record<(typeof SKIP_CODES)[number], string>
> = {
  UPDATE_IN_FLIGHT:
    "An update was already running in this workspace during the last update window.",
  LEASE_HELD:
    "An agent was already updating this workspace during the last update window.",
  NEEDS_SIGN_IN:
    "No AI account was signed in to this workspace during the last update window.",
  DISPATCH_FAILED:
    "The update couldn't be started during the last update window.",
  WINDOW_CLOSED: "The last update window closed before the update could start.",
  CHAT_BUSY:
    "The Updates chat was in use, so this window's update did not start.",
};

/** The line for a skip whose code only a newer workspace knows. */
const UNKNOWN_SKIP_SENTENCE =
  "The last update window passed without the update starting.";

/** The line for a skip, by the code the workspace's dispatcher recorded; ""
 * for none. */
export function describeSkipReason(code: string): string {
  if (code === "") return "";
  return isOneOf(SKIP_CODES, code)
    ? SKIP_REASON_MESSAGES[code]
    : UNKNOWN_SKIP_SENTENCE;
}

function formatHour(hour: number): string {
  const suffix = hour < 12 ? "AM" : "PM";
  return `${hour % 12 || 12}:00 ${suffix}`;
}

/** An hour window the way a person reads a clock. */
export function formatUpdateWindow(window: readonly [number, number]): string {
  return `${formatHour(window[0])}-${formatHour(window[1])}`;
}

export const UPDATE_STARTED_BYS = [
  // The workspace's own cron tick dispatched it inside the update window.
  "SCHEDULED",
  // The user pressed "Update now" (or "Update all").
  "IMMEDIATE",
] as const;
/** How an update run was started, as the workspace stamped it. */
export type UpdateStartedBy = (typeof UPDATE_STARTED_BYS)[number];

export const UPDATE_ACTIONS = [
  "START",
  "SCHEDULE",
  "CANCEL_SCHEDULE",
  "SKIP",
  "DISMISS_OUTCOME",
  "DISMISS_NOTE",
] as const;
/** Something a client may ask of a workspace's updates as they stand. */
export type UpdateAction = (typeof UPDATE_ACTIONS)[number];

/** Why an asked-for run never went out: one sentence, and what the machine
 * or whatever carried the request said. */
export interface UpdateDispatchFailure {
  /** One plain-English sentence saying what did not happen. */
  readonly message: string;
  /** Bounded verbatim output; "" when there was none. */
  readonly detail: string;
  /** Which failure this was, for a surface that offers the remedy for one or
   * decides whether it asks for a bug report. */
  readonly code: string;
}

/** The update settings a workspace holds: the release channel it follows, and when it arms its own updates. */
export interface UpdateWorkspaceSettings {
  readonly channel: string;
  /** Where that channel's file is read from; "" on a tier that publishes none. */
  readonly feed_base_url: string;
  /** Whether the account's workspaces arm their own updates. */
  readonly is_auto_update_enabled: boolean;
  /** This workspace's own answer, which wins over the account's; null when it has none. */
  readonly is_auto_update_enabled_here: boolean | null;
  /** The hour of the owner's day an armed update may start from. */
  readonly window_start_hour: number;
  /** The hour it may no longer start at; an earlier hour than the start is the next day's. */
  readonly window_end_hour: number;
  /** This workspace's own hours, which win over the account's: both set, or both null when it has none. */
  readonly window_start_hour_here: number | null;
  readonly window_end_hour_here: number | null;
}

/** The run a workspace shows: the one under way, or the last one for as
 * long as its outcome or its note has not been dismissed. */
export interface UpdateRun {
  /** The run's start in seconds since the epoch, which is the name a
   * dismissal gives the run: sent back exactly as read. Null while the chat
   * is still being created, and for a run nothing can dismiss. */
  readonly started_at: number | null;
  readonly chat_agent_name: string;
  /** The chat's id, for opening it; "" when unknown, or the chat is gone. */
  readonly chat_id: string;
  readonly is_chat_gone: boolean;
  readonly started_by: UpdateStartedBy | null;
  /** The version the run aims at; "" for a run no start or schedule of the workspace's began. */
  readonly target_ref: string;
  /** The version the user named for the run; "" when it aims at the channel's. */
  readonly override_ref: string;
  /** Whether the run waits on a hold its lead recorded, for the user's go-ahead. */
  readonly is_holding: boolean;
  readonly hold_detail: string;
  /** How the run ended; null while it goes, and once its outcome is dismissed. */
  readonly verdict: UpdateVerdict | null;
  readonly verdict_detail: string;
  /** On REFUSED or NEEDS_RECREATION, the newest version that could still be applied in place. */
  readonly in_place_compatible_ref: string;
  /** The version a run that landed left the workspace on, until that note is dismissed. */
  readonly updated_to: string;
  /** The recurrence of the Updates chat the run is, which tells it from every
   * other update under that chat's name; "" for a run outside a recurring
   * chat, and from a workspace that does not say. */
  readonly recurrence_id: string;
}

/** The last accepted start that made no chat. */
export interface UpdateStartFailure {
  /** The attempt, which a dismissal names. */
  readonly attempt_id: string;
  readonly code: string;
  readonly detail: string;
}

export interface UpdateSchedule {
  readonly target_ref: string;
  /** The version the user named; "" when the schedule follows the channel's. */
  readonly override_ref: string;
  /** Whether auto-update armed it, rather than the user. */
  readonly is_auto_armed: boolean;
  /** When the window the update may start in opens, in seconds since the
   * epoch: the one open now, else the next. Null for a schedule that holds
   * no window. */
  readonly window_opens_at: number | null;
  readonly window_closes_at: number | null;
  /** Why the last window closed without the update starting, as the
   * workspace's dispatcher recorded it, whether or not this build knows it;
   * "" for none. */
  readonly last_skip_code: string;
}

/** Everything a workspace says about its updates, as it worked them out when asked. */
export interface UpdateState {
  /** When the workspace worked this out, by its own clock, in seconds since
   * the epoch. Of two answers the later is the newer. */
  readonly as_of: number;
  /** The version of the workspace's checkout; "" when it names none. */
  readonly installed_version: string;
  /** Null when no client has written any. */
  readonly settings: UpdateWorkspaceSettings | null;
  /** The settings' channel, and the version it is on as the workspace last
   * read it ("" when no read has succeeded); null when it has read nothing
   * for that channel. */
  readonly channel_version: {
    readonly channel: string;
    readonly template_ref: string;
  } | null;
  readonly activity: UpdateActivity;
  /** Null when there is nothing of a run to show. */
  readonly run: UpdateRun | null;
  readonly start_failure: UpdateStartFailure | null;
  /** Null when none is armed. */
  readonly schedule: UpdateSchedule | null;
  /** Whether a start, an arm or a scheduled start found no AI account signed in, and none is signed in now. */
  readonly needs_sign_in: boolean;
  /** Whether the user skipped the version the channel is on. */
  readonly is_update_skipped: boolean;
  /** Whether the update is about to be armed with nobody asking. */
  readonly will_self_arm: boolean;
  readonly is_backup_configured: boolean;
  readonly allowed_actions: readonly UpdateAction[];
}

function asObject(value: unknown): JsonObject | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as JsonObject)
    : null;
}

function textOf(value: unknown): string {
  return typeof value === "string" ? value : "";
}

// The furthest from the epoch, in seconds, that a date can be.
const LAST_DATE_EPOCH_SECONDS = 8.64e12;

/** A time in seconds since the epoch; null for anything a date cannot be
 * made of, which a caller that writes the time out would throw on. */
function epochOf(value: unknown): number | null {
  return typeof value === "number" && Math.abs(value) <= LAST_DATE_EPOCH_SECONDS
    ? value
    : null;
}

const LAST_HOUR_OF_DAY = 23;

function isHourOfDay(value: unknown): value is number {
  return (
    typeof value === "number" &&
    Number.isInteger(value) &&
    value >= 0 &&
    value <= LAST_HOUR_OF_DAY
  );
}

function parseUpdateSettings(raw: unknown): UpdateWorkspaceSettings | null {
  const settings = asObject(raw);
  if (settings === null) return null;
  const {
    channel,
    feed_base_url: feedBaseUrl,
    is_auto_update_enabled: isEnabled,
    is_auto_update_enabled_here: isEnabledHere = null,
    window_start_hour: startHour,
    window_end_hour: endHour,
    window_start_hour_here: startHourHere = null,
    window_end_hour_here: endHourHere = null,
  } = settings;
  const isReadable =
    typeof channel === "string" &&
    channel !== "" &&
    typeof feedBaseUrl === "string" &&
    typeof isEnabled === "boolean" &&
    (isEnabledHere === null || typeof isEnabledHere === "boolean") &&
    isHourOfDay(startHour) &&
    isHourOfDay(endHour) &&
    (startHourHere === null || isHourOfDay(startHourHere)) &&
    (endHourHere === null || isHourOfDay(endHourHere));
  if (!isReadable) return null;
  return {
    channel,
    feed_base_url: feedBaseUrl,
    is_auto_update_enabled: isEnabled,
    is_auto_update_enabled_here: isEnabledHere,
    window_start_hour: startHour,
    window_end_hour: endHour,
    window_start_hour_here: startHourHere,
    window_end_hour_here: endHourHere,
  };
}

function parseChannelVersion(raw: unknown): UpdateState["channel_version"] {
  const version = asObject(raw);
  if (version === null || typeof version.channel !== "string") return null;
  return {
    channel: version.channel,
    template_ref: textOf(version.template_ref),
  };
}

function parseRun(raw: unknown): UpdateRun | null {
  const run = asObject(raw);
  if (run === null) return null;
  return {
    started_at: epochOf(run.started_at),
    chat_agent_name: textOf(run.chat_agent_name),
    chat_id: textOf(run.chat_id),
    is_chat_gone: run.is_chat_gone === true,
    started_by: isOneOf(UPDATE_STARTED_BYS, run.started_by)
      ? run.started_by
      : null,
    target_ref: textOf(run.target_ref),
    override_ref: textOf(run.override_ref),
    is_holding: run.is_holding === true,
    hold_detail: textOf(run.hold_detail),
    verdict: isOneOf(UPDATE_VERDICTS, run.verdict) ? run.verdict : null,
    verdict_detail: textOf(run.verdict_detail),
    in_place_compatible_ref: textOf(run.in_place_compatible_ref),
    updated_to: textOf(run.updated_to),
    recurrence_id: textOf(run.recurrence_id),
  };
}

function parseStartFailure(raw: unknown): UpdateStartFailure | null {
  const failure = asObject(raw);
  if (failure === null || typeof failure.attempt_id !== "string") return null;
  return {
    attempt_id: failure.attempt_id,
    code: textOf(failure.code),
    detail: textOf(failure.detail),
  };
}

function parseSchedule(raw: unknown): UpdateSchedule | null {
  const schedule = asObject(raw);
  if (schedule === null) return null;
  return {
    target_ref: textOf(schedule.target_ref),
    override_ref: textOf(schedule.override_ref),
    is_auto_armed: schedule.is_auto_armed === true,
    window_opens_at: epochOf(schedule.window_opens_at),
    window_closes_at: epochOf(schedule.window_closes_at),
    last_skip_code: skipCodeOf(schedule),
  };
}

function skipCodeOf(schedule: JsonObject): string {
  if ("last_skip_code" in schedule) return textOf(schedule.last_skip_code);
  // CLEANUP: drop this reading of the closed list, with UPDATE_SKIP_REASONS,
  // once WORKSPACE_COMPATIBILITY is next raised: every template this build
  // takes then sends last_skip_code.
  return isOneOf(UPDATE_SKIP_REASONS, schedule.last_skip_reason)
    ? schedule.last_skip_reason
    : "";
}

/** A workspace's account of its updates out of the JSON it answered, or null
 * when that is no such account.
 *
 * Two members decide whether it is one: when it was worked out, which is
 * what orders two answers, and what the run is doing, which a client cannot
 * guess. Every other member is read leniently: one that is absent or of
 * another type reads as its empty value, and an action this build does not
 * know is left out. */
export function parseUpdateState(raw: unknown): UpdateState | null {
  const state = asObject(raw);
  if (state === null) return null;
  const asOf = epochOf(state.as_of);
  if (asOf === null || !isOneOf(UPDATE_ACTIVITIES, state.activity)) return null;
  const actions = Array.isArray(state.allowed_actions)
    ? state.allowed_actions
    : [];
  return {
    as_of: asOf,
    installed_version: textOf(state.installed_version),
    settings: parseUpdateSettings(state.settings),
    channel_version: parseChannelVersion(state.channel_version),
    activity: state.activity,
    run: parseRun(state.run),
    start_failure: parseStartFailure(state.start_failure),
    schedule: parseSchedule(state.schedule),
    needs_sign_in: state.needs_sign_in === true,
    is_update_skipped: state.is_update_skipped === true,
    will_self_arm: state.will_self_arm === true,
    is_backup_configured: state.is_backup_configured === true,
    allowed_actions: actions.filter((action): action is UpdateAction =>
      isOneOf(UPDATE_ACTIONS, action),
    ),
  };
}

/** One dot-separated identifier of a prerelease, as its sort key: numeric
 * identifiers compare numerically and rank below alphanumeric ones. */
type PrereleaseIdentifier = readonly [
  rank: number,
  numeric: number,
  text: string,
];

/** A `minds-v*` tag's version. */
export interface MindsVersion {
  readonly major: number;
  readonly minor: number;
  readonly patch: number;
  /** 0 for a prerelease, 1 for the release it precedes. */
  readonly releaseRank: number;
  /** Sort key of the prerelease identifiers; empty for a stable release. */
  readonly prerelease: readonly PrereleaseIdentifier[];
}

// The grammar and the ordering must match `parse_version` in the template's
// update-self skill (`update_target.py`), which is what picks an update's target.
const TAG_PATTERN = /^minds-v(\d+)\.(\d+)\.(\d+)(?:-(.+))?$/;

function prereleaseSortKey(prerelease: string): PrereleaseIdentifier[] {
  return prerelease
    .split(".")
    .map((identifier) =>
      /^\d+$/.test(identifier)
        ? ([0, Number(identifier), ""] as const)
        : ([1, 0, identifier] as const),
    );
}

/** The version of a `minds-v*` tag, or null for any other ref. */
export function parseMindsVersion(ref: string | null): MindsVersion | null {
  if (ref === null) return null;
  const match = TAG_PATTERN.exec(ref.trim());
  if (match === null) return null;
  const prerelease = match[4];
  return {
    major: Number(match[1]),
    minor: Number(match[2]),
    patch: Number(match[3]),
    releaseRank: prerelease === undefined ? 1 : 0,
    prerelease: prerelease === undefined ? [] : prereleaseSortKey(prerelease),
  };
}

function compareScalars<Value extends number | string>(
  first: Value,
  second: Value,
): number {
  if (first === second) return 0;
  return first < second ? -1 : 1;
}

function comparePrereleases(
  first: readonly PrereleaseIdentifier[],
  second: readonly PrereleaseIdentifier[],
): number {
  const sharedLength = Math.min(first.length, second.length);
  for (let index = 0; index < sharedLength; index += 1) {
    const order =
      compareScalars(first[index][0], second[index][0]) ||
      compareScalars(first[index][1], second[index][1]) ||
      compareScalars(first[index][2], second[index][2]);
    if (order !== 0) return order;
  }
  return compareScalars(first.length, second.length);
}

/** Whether `first` sorts below `second`, the way semver orders. */
export function isMindsVersionBefore(
  first: MindsVersion,
  second: MindsVersion,
): boolean {
  // The order of the terms is the precedence order.
  const order =
    compareScalars(first.major, second.major) ||
    compareScalars(first.minor, second.minor) ||
    compareScalars(first.patch, second.patch) ||
    compareScalars(first.releaseRank, second.releaseRank) ||
    comparePrereleases(first.prerelease, second.prerelease);
  return order < 0;
}

/** Whether both versions share a major and minor version, whatever their patch or prerelease. */
export function isSameMinorRelease(
  first: MindsVersion,
  second: MindsVersion,
): boolean {
  return first.major === second.major && first.minor === second.minor;
}

export const RELEASE_CHANNELS = ["STABLE", "BETA", "ALPHA"] as const;
/** Which release channel updates are taken from. */
export type ReleaseChannel = (typeof RELEASE_CHANNELS)[number];

/** Whether a workspace behind by only a patch or prerelease is offered its update on this channel. */
export function isEveryReleaseOffered(channel: ReleaseChannel): boolean {
  return channel === "ALPHA";
}
