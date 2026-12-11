// Every workspace's update row, the update actions of a workspace that holds
// its own update settings, and what a window last read of such a workspace's
// backups.
//
// A workspace says what its update is doing, and this module keeps what it
// last said: the answer of its update read, at the moments `readings.ts`
// names and every `UPDATE_POLL_INTERVAL_MS` while an update runs, and the
// answer each write of its update routes gives, which is the same account as
// the write left it. A row is composed by `updateRowOf` from that account,
// from the availability this client works out of the two versions in it, and from
// what only this window knows: a start it sent that has no answer yet, and
// an action that never reached the workspace. For a workspace on an older
// template the platform's own source of facts hands the account over, and
// this module only composes.
//
// With each read of everything of a workspace, its machine is read for what
// it says of its own software, where its doorway names that read
// (`machineUpdateRow.ts`). That is the row's `machine`, and nothing else
// reads it.
//
// Nothing is read at those moments while the page is hidden or nobody
// listens, so a client with no window open asks a workspace nothing by
// itself. The read that follows an action on a workspace is made either way.

import type {
  UiWorkspaceUpdate,
  UiWorkspaceUpdateFacts,
  UiWorkspaceUpdateFactsMessage,
  UiWorkspaceUpdatesMessage,
} from "../feed/messages";
import { operationEnd } from "../lifecycle/operation";
import type { LifecycleWorkspaces } from "../lifecycle/workspaces";
import type { MachineClient } from "../machine/client";
import { TextResponseBody } from "../result";
import type { JsonObject, RequestOutcome, RequestResult } from "../result";
import { isAwaitingImbueCloudStorage, readBackupState } from "./backups";
import type {
  BackupState,
  BackupStorageSupply,
  SupplyBackupStorage,
} from "./backups";
import type { WorkspaceHeldSettings } from "./heldSettings";
import { isMachineUpdateServed, machineUpdateRowOf } from "./machineUpdateRow";
import type { MachineUpdateRow } from "./machineUpdateRow";
import type {
  BackupReading,
  BackupStorageSupplyFailure,
  WorkspaceReadings,
} from "./readings";
import {
  LOGIN_LAPSED_STATUS,
  NEWER_WORKSPACE_CODE,
  loginLapsedFailure,
  newerWorkspaceFailure,
  refusalFailure,
  unreachedFailure,
} from "./refusals";
import { newerWorkspaceSentence } from "./routes";
import type {
  GettingCurrent,
  WorkspaceRouteCall,
  WorkspaceRouteRequest,
  WorkspaceRoutes,
} from "./routes";
import {
  IN_FLIGHT_ACTIVITIES,
  RELEASE_CHANNELS,
  isOneOf,
  parseUpdateState,
} from "./updateRecords";
import type {
  ReleaseChannel,
  UpdateAction,
  UpdateDispatchFailure,
  UpdateRun,
  UpdateState,
} from "./updateRecords";
import {
  START_FAILED_SENTENCE,
  deriveUpdateDetection,
  shownUpdateActivity,
  updateRowOf,
} from "./updateRow";
import type { UpdateRowExtras, UpdateRowParts } from "./updateRow";

/** How often a workspace's update state is read with nothing else asking. */
export const UPDATE_SWEEP_INTERVAL_MS = 300_000;
/** How often the tracker looks for a read that is due, which is also how
 * often a workspace is asked about an update it says is running. */
export const UPDATE_POLL_INTERVAL_MS = 20_000;
/** How often a workspace is read while its settings page is open or its
 * backups are being set up, so that a setup's end is seen soon after. */
export const CLOSE_READ_INTERVAL_MS = 30_000;
/** A window that regains focus and becomes visible is told so twice at once:
 * a workspace read this recently is not read again for it. */
export const REFRESH_FLOOR_MS = 5_000;
/** How long a workspace whose storage this window could not supply is left
 * alone before the window tries again by itself. */
export const STORAGE_SUPPLY_RETRY_AFTER_MS = 300_000;
/** When a workspace whose storage is being supplied may next be supplied by
 * the window itself: not before that attempt has ended. */
const SUPPLY_UNDER_WAY = Number.POSITIVE_INFINITY;
/** A workspace that was just given its update settings reads its channel's
 * version at its dispatcher's next minute, so it is read again soon after. */
export const SETTLING_SWEEP_DELAY_MS = 90_000;
const FAILURE_DETAIL_MAX_CHARS = 2_000;

const UPDATE_PATH = "/api/workspace/update";
const READ_UPDATE: WorkspaceRouteRequest = {
  operation: "update.read",
  method: "GET",
  path: UPDATE_PATH,
};
const CANCEL_SCHEDULE: WorkspaceRouteRequest = {
  operation: "update.schedule.cancel",
  method: "DELETE",
  path: `${UPDATE_PATH}/schedule`,
};

// Refuses anything that could read as a flag or shell text in the chat's
// seed prompt; whether the ref exists is for the run to decide.
const OVERRIDE_REF_PATTERN = /^[0-9A-Za-z][0-9A-Za-z._/-]{0,199}$/;

const DISPATCHABLE_AVAILABILITIES: ReadonlySet<string> = new Set([
  "OUT_OF_DATE",
  "SECURITY_UPDATE",
  "PATCH_AVAILABLE",
  "UNKNOWN",
]);
const OFFERED_AVAILABILITIES: ReadonlySet<string> = new Set([
  "OUT_OF_DATE",
  "SECURITY_UPDATE",
]);

/** The outcome of an action on a workspace this build is too old for. */
const TOO_NEW = NEWER_WORKSPACE_CODE;
/** The outcome of an action that never reached the workspace because the
 * platform's own carrier refused this window's login with it. */
const LOGIN_LAPSED = "LOGIN_LAPSED";

type DispatchOutcome =
  | "DISPATCHED"
  | typeof TOO_NEW
  | typeof LOGIN_LAPSED
  | "ALREADY_RUNNING"
  | "KERNEL_RESTART_IN_FLIGHT"
  | "NEEDS_SIGN_IN"
  | "UNSUPPORTED"
  | "NO_CHANNEL_VERSION"
  | "NO_UPDATE_SETTINGS"
  | "START_FAILED"
  | "UNREACHABLE"
  | "SPAWN_FAILED";

/** What each outcome that did not dispatch tells the user. The action
 * answers with it and the row records it, so the Updates tab says the same
 * thing whether or not it stayed open. */
const DISPATCH_REFUSAL_SENTENCES: Record<
  Exclude<DispatchOutcome, "DISPATCHED" | typeof TOO_NEW | typeof LOGIN_LAPSED>,
  string
> = {
  ALREADY_RUNNING: "An update is already running in this workspace.",
  KERNEL_RESTART_IN_FLIGHT:
    "This workspace's machine is restarting for a kernel security update. Try again once it is back.",
  NEEDS_SIGN_IN: "Sign in to an AI account in this workspace, then try again.",
  UNSUPPORTED: "This workspace is too old to update itself.",
  NO_CHANNEL_VERSION:
    "This workspace hasn't yet read which version its release channel is on. Try again in a few minutes, or name a version.",
  NO_UPDATE_SETTINGS:
    "This workspace was only now given its update settings. Try again in a moment.",
  START_FAILED:
    "Couldn't start this workspace to run the update. Try again. If this persists, report a bug.",
  UNREACHABLE:
    "Couldn't reach this workspace to start the update. Try again in a moment.",
  SPAWN_FAILED: START_FAILED_SENTENCE,
};
const DISPATCH_STATUSES: Record<DispatchOutcome, number> = {
  DISPATCHED: 200,
  [TOO_NEW]: 409,
  [LOGIN_LAPSED]: LOGIN_LAPSED_STATUS,
  ALREADY_RUNNING: 409,
  KERNEL_RESTART_IN_FLIGHT: 409,
  NEEDS_SIGN_IN: 409,
  UNSUPPORTED: 409,
  NO_CHANNEL_VERSION: 409,
  NO_UPDATE_SETTINGS: 409,
  START_FAILED: 502,
  UNREACHABLE: 502,
  SPAWN_FAILED: 502,
};

type ScheduleOutcome =
  | "ARMED"
  | typeof TOO_NEW
  | typeof LOGIN_LAPSED
  | "NEEDS_SIGN_IN"
  | "NO_CRON"
  | "UNSUPPORTED"
  | "NO_CHANNEL_VERSION"
  | "NO_UPDATE_SETTINGS"
  | "NOT_RUNNING"
  | "FAILED";

const SCHEDULE_REFUSAL_SENTENCES: Record<
  Exclude<ScheduleOutcome, "ARMED" | typeof TOO_NEW | typeof LOGIN_LAPSED>,
  string
> = {
  NEEDS_SIGN_IN:
    "Sign in to an AI account in this workspace so it can update itself.",
  NO_CRON: "This workspace can't run scheduled updates. Update it now instead.",
  UNSUPPORTED: DISPATCH_REFUSAL_SENTENCES.UNSUPPORTED,
  NO_CHANNEL_VERSION: DISPATCH_REFUSAL_SENTENCES.NO_CHANNEL_VERSION,
  NO_UPDATE_SETTINGS: DISPATCH_REFUSAL_SENTENCES.NO_UPDATE_SETTINGS,
  NOT_RUNNING:
    "Couldn't reach this workspace to schedule its update. Make sure it's running, then try again. It has to be running during quiet hours too.",
  FAILED:
    "Couldn't schedule the update in this workspace. Try again. If this persists, report a bug.",
};
const SCHEDULE_STATUSES: Record<ScheduleOutcome, number> = {
  ARMED: 200,
  [TOO_NEW]: 409,
  [LOGIN_LAPSED]: LOGIN_LAPSED_STATUS,
  NEEDS_SIGN_IN: 409,
  NO_CRON: 409,
  UNSUPPORTED: 409,
  NO_CHANNEL_VERSION: 409,
  NO_UPDATE_SETTINGS: 409,
  NOT_RUNNING: 409,
  FAILED: 502,
};

const DISPATCH_RAISED_FAILURE: UpdateDispatchFailure = {
  message:
    "Something went wrong starting the update. Try again. If this persists, report a bug.",
  detail: "",
  code: "DISPATCH_RAISED",
};
const DECISION_PENDING_SENTENCE =
  "This workspace's update is waiting on your decision in its chat.";
const INVALID_REF_SENTENCE =
  "That doesn't look like a version, branch, or git ref.";
const CANCEL_FAILURE_SENTENCE =
  "Couldn't reach this workspace to cancel its scheduled update. Make sure it's running, then try again.";
const SKIP_FAILURE_SENTENCE =
  "Couldn't reach this workspace to skip its update. Make sure it's running, then try again.";
const NOTHING_TO_SKIP_SENTENCE =
  "This workspace hasn't read which version its release channel is on yet, so there is no version to skip. Try again in a moment.";
const DISMISS_FAILURE_SENTENCE =
  "Couldn't reach this workspace to put this away. Make sure it's running, then try again.";
const NOT_TRACKED_DETAIL =
  "this workspace's update state is not read through its own routes";

const OK: RequestResult = { ok: true, status: 200, body: { ok: true } };

interface Dispatch {
  readonly outcome: DispatchOutcome;
  readonly detail: string;
}

interface Schedule {
  readonly outcome: ScheduleOutcome;
  readonly detail: string;
}

/** A workspace whose update state is read here. */
interface Tracked {
  /** The workspace's last account of its updates; null until it gave one. */
  state: UpdateState | null;
  /** When this window took that account, by its own clock; 0 before the first. */
  stateTakenAt: number;
  /** The version its status last named; null until it named one. A status
   * that goes unanswered is no evidence that the version moved. */
  currentVersion: string | null;
  /** Its compatibility number is higher than this build knows: nothing but
   * its status is read, which is what says when that is no longer so. */
  isTooNew: boolean;
  /** Whether a read of it has ended, answered or not. Until one has, silence
   * is not a reading and the workspace has no row. */
  hasBeenAsked: boolean;
  /** Whether its last read came back with its update state, or with a
   * status that makes it too new to ask for one. */
  isLastReadAnswered: boolean;
  /** When its update state is next read whatever else happens. */
  nextSweepAt: number;
  /** When a read of it last began; 0 before the first. */
  lastSweptAt: number;
  /** The last answer of its backup read; null until one came, and for a
   * workspace that serves no such read. */
  backups: BackupState | null;
  /** Whether the last read of its backups was answered: a workspace that
   * stopped answering is not known to be doing what it last said. */
  isBackupReadAnswered: boolean;
  /** How this window's last attempt to supply its storage ended, while that
   * left the workspace without any. */
  storageSupplyFailure: BackupStorageSupplyFailure | null;
  /** When this window may next supply its storage by itself. */
  nextStorageSupplyAt: number;
  /** Whether it was read again early once, for the settings it was given. */
  hasSettled: boolean;
  isSweeping: boolean;
  /** Whether a read was asked for while one was on its way: that one began
   * before whatever asked, so its answer is set aside and the workspace is
   * read again when it ends. */
  isSweepOwed: boolean;
  isPolling: boolean;
  /** The version named for a start this window sent that has no answer yet
   * ("" when it named none); null when no start is out. */
  pendingStartTarget: string | null;
  /** Why the last update this window asked for never went out; null once
   * one did, or it was put away. */
  failure: UpdateDispatchFailure | null;
  /** When the platform's own source began saying an apply is under way, by
   * this window's clock; null while it does not say so. */
  applyingSince: number | null;
  /** Whether the platform's own source says its machine keeps its gateway for
   * good, which makes the workspace one that needs recreating whatever its
   * template's version. */
  isMachineRecreationRequired: boolean;
  /** The run the platform was last told is under way, so that it is told of
   * each run once. */
  toldRun: string;
  /** What its machine last said of its own software; null until it said
   * so, and for a machine whose doorway does not name that read. */
  machine: MachineUpdateRow | null;
  /** Whether a read of its machine is out: no second one is sent beside it. */
  isMachineReadOut: boolean;
}

/** What the tracker asks of a workspace's machine. */
export type MachineUpdateSource = Pick<MachineClient, "update"> & {
  readonly doorway: Pick<MachineClient["doorway"], "keptStatus">;
};

export interface UpdateTrackerDeps {
  readonly routes: WorkspaceRoutes;
  /** Gives a workspace that holds no update settings yet its settings. */
  readonly heldSettings: Pick<WorkspaceHeldSettings, "write">;
  /** Starts a stopped workspace's machine, for an update asked of one. */
  readonly startWorkspace: (
    workspaceId: string,
  ) => Promise<{ readonly isStarted: boolean; readonly failureDetail: string }>;
  readonly now?: () => Date;
  /** Calls `tick` after `milliseconds`, and answers how to call that off. */
  readonly schedule?: (tick: () => void, milliseconds: number) => () => void;
  /** Whether anyone can see the page: nothing but the read that follows an
   * action is made while nobody can. */
  readonly isVisible?: () => boolean;
  /** Supplies the Imbue Cloud backup storage of a workspace read as awaiting
   * it. A platform that gives none supplies nothing by itself. */
  readonly supplyStorage?: SupplyBackupStorage;
  /** Told of each run a workspace says is under way, once its chat exists:
   * a platform whose own backend follows a run learns of it here. */
  readonly onRunUnderWay?: (workspaceId: string, run: UpdateRun) => void;
  /** The machine client, for what each workspace's machine says of its own
   * software. A tracker that is given none reads no machine. */
  readonly machine?: MachineUpdateSource;
}

/** Every workspace's update row, as the stores take them. */
export interface WorkspaceUpdateRows {
  /** What the platform's own source knows of each workspace. A workspace
   * with no row state in it is one whose update state is read here. */
  setFacts(message: UiWorkspaceUpdateFactsMessage): void;
  /** Every row as it stands. */
  current(): UiWorkspaceUpdatesMessage;
  /** Hear of every change to a row. Reading goes on only while someone listens. */
  subscribe(listener: () => void): () => void;
  /** Whether the workspace's update state is read here. Such a workspace
   * holds its own update settings and arms its own updates. */
  tracks(workspaceId: string): boolean;
}

/** A start of a workspace's machine as the tracker asks for one, carried
 * out by the lifecycle client's start and followed to its end. */
export function startThroughLifecycle(
  workspaces: Pick<LifecycleWorkspaces, "start">,
): UpdateTrackerDeps["startWorkspace"] {
  const detailOf = (outcome: RequestOutcome): string => {
    const body = outcome.body;
    if (body === null) return `HTTP ${outcome.status}`;
    if (body instanceof TextResponseBody) return body.error;
    return [body.error, body.detail]
      .filter((part): part is string => typeof part === "string" && part !== "")
      .join(" ");
  };
  return async (workspaceId) => {
    const started = await workspaces.start(workspaceId);
    if (!started.ok)
      return { isStarted: false, failureDetail: detailOf(started) };
    const end = await operationEnd(started.body);
    return end.ok
      ? { isStarted: true, failureDetail: "" }
      : { isStarted: false, failureDetail: detailOf(end) };
  };
}

const EMPTY_FACTS_MESSAGE: UiWorkspaceUpdateFactsMessage = {
  facts: {},
  update_window: "",
};

function channelOf(state: UpdateState | null): ReleaseChannel {
  const channel = (state?.settings?.channel ?? "").toUpperCase();
  return isOneOf(RELEASE_CHANNELS, channel) ? channel : "STABLE";
}

/** Whether the workspace says a run is in flight. */
function isRunInFlight(state: UpdateState | null): boolean {
  return state !== null && IN_FLIGHT_ACTIVITIES.has(state.activity);
}

/** Whether two accounts say the same of the workspace, whenever each was worked out. */
function isSameAccount(
  first: UpdateState | null,
  second: UpdateState,
): boolean {
  return (
    first !== null &&
    JSON.stringify({ ...first, as_of: 0 }) ===
      JSON.stringify({ ...second, as_of: 0 })
  );
}

function boundedDetail(detail: string): string {
  return detail.slice(0, FAILURE_DETAIL_MAX_CHARS);
}

/** What a start that raised was raised with. */
function detailOfRaised(error: unknown): string {
  return boundedDetail(error instanceof Error ? error.message : String(error));
}

function textField(answer: JsonObject, key: string): string {
  const value = answer[key];
  return typeof value === "string" ? value : "";
}

function callDetail(call: WorkspaceRouteCall<JsonObject>): string {
  return boundedDetail(call.failureDetail || call.refusal?.detail || "");
}

function dispatchResult(
  dispatch: Dispatch,
  gettingCurrent: GettingCurrent,
): RequestResult {
  if (dispatch.outcome === "DISPATCHED") return OK;
  if (dispatch.outcome === TOO_NEW)
    return newerWorkspaceFailure(gettingCurrent);
  if (dispatch.outcome === LOGIN_LAPSED) return loginLapsedFailure();
  return {
    ok: false,
    status: DISPATCH_STATUSES[dispatch.outcome],
    body: {
      error: DISPATCH_REFUSAL_SENTENCES[dispatch.outcome],
      detail: dispatch.detail,
      code: dispatch.outcome,
    },
    answeredBy: "upstream",
  };
}

function scheduleResult(
  schedule: Schedule,
  gettingCurrent: GettingCurrent,
): RequestResult {
  if (schedule.outcome === "ARMED") return OK;
  if (schedule.outcome === TOO_NEW)
    return newerWorkspaceFailure(gettingCurrent);
  if (schedule.outcome === LOGIN_LAPSED) return loginLapsedFailure();
  return {
    ok: false,
    status: SCHEDULE_STATUSES[schedule.outcome],
    body: {
      error: SCHEDULE_REFUSAL_SENTENCES[schedule.outcome],
      detail: schedule.detail,
      code: schedule.outcome,
    },
    answeredBy: "upstream",
  };
}

export class WorkspaceUpdateTracker
  implements WorkspaceUpdateRows, WorkspaceReadings
{
  private message: UiWorkspaceUpdateFactsMessage = EMPTY_FACTS_MESSAGE;
  private readonly tracked = new Map<string, Tracked>();
  private readonly listeners = new Set<() => void>();
  private cancelTick: (() => void) | null = null;
  /** How many open settings pages watch each workspace. */
  private readonly watchers = new Map<string, number>();
  private cancelCloseRead: (() => void) | null = null;
  private readonly now: () => Date;
  private readonly schedule: (
    tick: () => void,
    milliseconds: number,
  ) => () => void;
  private readonly isVisible: () => boolean;

  /** How the platform's client gets current, which the refusal of a
   * workspace that is too new for it names. */
  readonly gettingCurrent: GettingCurrent;

  constructor(private readonly deps: UpdateTrackerDeps) {
    this.gettingCurrent = deps.routes.gettingCurrent;
    this.now = deps.now ?? (() => new Date());
    this.schedule =
      deps.schedule ??
      ((tick, milliseconds) => {
        const handle = setTimeout(tick, milliseconds);
        return () => clearTimeout(handle);
      });
    this.isVisible =
      deps.isVisible ??
      (() =>
        typeof document === "undefined" ||
        document.visibilityState !== "hidden");
  }

  /** Whether this workspace's update state is read here, so that its update
   * actions are the shared ones. */
  tracks(workspaceId: string): boolean {
    return this.tracked.has(workspaceId);
  }

  setFacts(message: UiWorkspaceUpdateFactsMessage): void {
    const previous = this.message;
    this.message = message;
    for (const [workspaceId, facts] of Object.entries(message.facts)) {
      const wasHandedOver =
        previous.facts[workspaceId]?.row_state !== undefined &&
        previous.facts[workspaceId]?.row_state !== null;
      // The account's settings moved, whoever changed them: the workspace
      // is given what it should now hold, and read again for what it then
      // holds. A workspace whose row is handed over may still serve the
      // route of its profile, and the write decides that part by part.
      const fingerprint = facts.held_settings_fingerprint ?? "";
      const lastFingerprint =
        previous.facts[workspaceId]?.held_settings_fingerprint ?? "";
      if (
        fingerprint !== "" &&
        lastFingerprint !== "" &&
        fingerprint !== lastFingerprint
      )
        void this.deps.heldSettings.write(workspaceId).then((written) => {
          if (written.updateSettings.outcome === "WRITTEN")
            this.sweepSoon(workspaceId);
        });
      if (facts.row_state !== null) {
        // Its status may name less than it did: the next call asks it afresh.
        if (this.tracked.delete(workspaceId))
          this.deps.routes.forgetStatus(workspaceId);
        continue;
      }
      let entry = this.tracked.get(workspaceId);
      if (entry === undefined) {
        if (wasHandedOver) this.deps.routes.forgetStatus(workspaceId);
        entry = {
          state: null,
          stateTakenAt: 0,
          currentVersion: null,
          isTooNew: false,
          hasBeenAsked: false,
          isLastReadAnswered: false,
          nextSweepAt: 0,
          lastSweptAt: 0,
          backups: null,
          isBackupReadAnswered: false,
          storageSupplyFailure: null,
          nextStorageSupplyAt: 0,
          hasSettled: false,
          isSweeping: false,
          isSweepOwed: false,
          isPolling: false,
          pendingStartTarget: null,
          failure: null,
          applyingSince: null,
          isMachineRecreationRequired: false,
          toldRun: "",
          machine: null,
          isMachineReadOut: false,
        };
        this.tracked.set(workspaceId, entry);
      }
      // The platform's own source hears of a machine that came up before
      // the next read of it is due.
      const lastFacts = previous.facts[workspaceId];
      if (
        !entry.isLastReadAnswered &&
        lastFacts !== undefined &&
        JSON.stringify(lastFacts) !== JSON.stringify(facts)
      )
        entry.nextSweepAt = 0;
      this.noteApplying(entry, facts.is_applying === true);
      entry.isMachineRecreationRequired =
        facts.is_machine_recreation_required ?? false;
    }
    for (const workspaceId of [...this.tracked.keys()])
      if (!(workspaceId in message.facts)) this.tracked.delete(workspaceId);
    this.keepTicking();
    this.keepReadingClosely();
    // A workspace seen for the first time is read at once, not at the next tick.
    if (this.listeners.size > 0) this.readDue(false);
  }

  /** An apply takes a workspace's services down, so the workspace cannot be
   * asked about it: the platform's own source says when one begins and ends.
   * Its word is taken as it changes, and the workspace's own account in
   * between: the row reads as applying from the moment that source says so
   * until the workspace has answered since (`isApplyUnseen`), and the
   * workspace is read as soon as the source stops saying so, for what the
   * apply left. */
  private noteApplying(entry: Tracked, isApplying: boolean): void {
    if (isApplying === (entry.applyingSince !== null)) return;
    if (isApplying) {
      entry.applyingSince = this.now().getTime();
      return;
    }
    entry.applyingSince = null;
    entry.nextSweepAt = 0;
  }

  /** Whether the platform's own source says an apply is under way, and the
   * workspace has given no account of its updates since it began saying so. */
  private isApplyUnseen(entry: Tracked): boolean {
    return (
      entry.applyingSince !== null && entry.stateTakenAt < entry.applyingSince
    );
  }

  current(): UiWorkspaceUpdatesMessage {
    const updates: Record<string, UiWorkspaceUpdate> = {};
    for (const [workspaceId, facts] of Object.entries(this.message.facts)) {
      const row = this.rowOf(workspaceId, facts);
      if (row !== null) updates[workspaceId] = row;
    }
    return {
      updates,
      update_window: this.message.update_window,
      update_window_start_hour: this.message.update_window_start_hour,
      update_window_end_hour: this.message.update_window_end_hour,
      is_auto_update_enabled: this.message.is_auto_update_enabled,
    };
  }

  /** One workspace's row, or null for a workspace no read of has ended:
   * silence is not a reading. */
  private rowOf(
    workspaceId: string,
    facts: UiWorkspaceUpdateFacts,
  ): UiWorkspaceUpdate | null {
    const handedOver = facts.row_state;
    if (handedOver !== null) {
      // CLEANUP: drop this branch, and `row_state` with it, once the
      // backend's sweep is gone: every workspace then holds its own update
      // settings and is read here.
      const state = parseUpdateState(handedOver.state);
      const failure = handedOver.dispatch_failure;
      // The hours of a window the workspace does not hold are not handed
      // over, only its text, which replaces what the hours would format to.
      const row = updateRowOf(
        {
          state,
          detection: {
            availability: handedOver.availability,
            unknown_reason: handedOver.unknown_reason,
            current_version: state?.installed_version ?? "",
            supported_version: handedOver.supported_version,
          },
          isCurrent: handedOver.is_current,
          pendingStartTarget: null,
          isApplying: false,
          failure:
            failure === null
              ? null
              : {
                  message: failure.message,
                  detail: failure.detail ?? "",
                  code: failure.code ?? "",
                },
        },
        {
          kernel: facts.kernel,
          isBackupConfigured: facts.is_backup_configured ?? false,
          isAutoUpdateEnabled: facts.is_auto_update_enabled ?? false,
          updateWindow: [0, 0],
          autoUpdateOverride: null,
          releaseChannel: null,
          quietHours: null,
          machine: null,
        },
      );
      return {
        ...row,
        update_window: facts.update_window ?? "",
        auto_update_override: facts.auto_update_override ?? null,
      };
    }
    const entry = this.tracked.get(workspaceId);
    if (entry === undefined || !entry.hasBeenAsked) return null;
    return updateRowOf(this.partsOf(entry), this.extrasOf(entry, facts));
  }

  /** What a tracked workspace's row is composed from. The row of a
   * workspace this build is too old for says so, and nothing else: no update
   * state of it was read, and every action on it is refused. */
  private partsOf(entry: Tracked): UpdateRowParts {
    if (entry.isTooNew)
      return {
        state: null,
        detection: {
          availability: "UNKNOWN",
          unknown_reason: "NEWER_WORKSPACE",
          current_version: entry.currentVersion ?? "",
          supported_version: "",
        },
        isCurrent: false,
        pendingStartTarget: null,
        isApplying: false,
        failure: null,
      };
    const state = entry.state;
    const currentVersion =
      state?.installed_version || entry.currentVersion || "";
    // The newest version the workspace may take is the one its release
    // channel is on, as the workspace last read it.
    const supportedVersion = state?.channel_version?.template_ref ?? "";
    return {
      state,
      detection: {
        ...deriveUpdateDetection(
          currentVersion || null,
          supportedVersion || null,
          channelOf(state),
          // Until its update state has answered, a missing ceiling says
          // nothing of the workspace's release channel.
          state === null ? "UNREAD" : "CHANNEL",
          entry.isMachineRecreationRequired,
        ),
        current_version: currentVersion,
        supported_version: supportedVersion,
      },
      isCurrent: state !== null && entry.isLastReadAnswered,
      pendingStartTarget: entry.pendingStartTarget,
      isApplying: this.isApplyUnseen(entry),
      failure: entry.failure,
    };
  }

  private extrasOf(
    entry: Tracked,
    facts: UiWorkspaceUpdateFacts,
  ): UpdateRowExtras {
    const settings = entry.state?.settings ?? null;
    const isEnabledHere = settings?.is_auto_update_enabled_here ?? null;
    const startHere = settings?.window_start_hour_here ?? null;
    const endHere = settings?.window_end_hour_here ?? null;
    // The workspace's own hours win over the account's, and are both set or
    // both left to the account.
    const isOwnWindow = startHere !== null && endHere !== null;
    const window: readonly [number, number] = isOwnWindow
      ? [startHere, endHere]
      : [
          settings?.window_start_hour ??
            this.message.update_window_start_hour ??
            0,
          settings?.window_end_hour ?? this.message.update_window_end_hour ?? 0,
        ];
    return {
      kernel: facts.kernel,
      // Whether a workspace has backups is the workspace's own to say, once
      // it has said anything of them.
      isBackupConfigured:
        entry.backups?.is_configured ??
        entry.state?.is_backup_configured ??
        facts.is_backup_configured ??
        false,
      // The workspace's own to say too, and the platform's own source's
      // word for it until the workspace has answered.
      isAutoUpdateEnabled:
        isEnabledHere ??
        settings?.is_auto_update_enabled ??
        facts.is_auto_update_enabled ??
        false,
      updateWindow: window,
      autoUpdateOverride:
        isEnabledHere === null
          ? null
          : isEnabledHere
            ? { mode: "custom_window", window }
            : { mode: "manual", window: null },
      releaseChannel: settings?.channel ?? null,
      quietHours:
        settings === null
          ? null
          : {
              start_hour: window[0],
              end_hour: window[1],
              is_own: isOwnWindow,
            },
      machine: entry.machine,
    };
  }

  subscribe(listener: () => void): () => void {
    this.listeners.add(listener);
    this.keepTicking();
    this.keepReadingClosely();
    return () => {
      this.listeners.delete(listener);
      this.keepTicking();
      this.keepReadingClosely();
    };
  }

  backupsOf(workspaceId: string): BackupReading | null {
    const entry = this.tracked.get(workspaceId);
    if (entry === undefined || entry.backups === null) return null;
    return {
      state: entry.backups,
      isCurrent: entry.isBackupReadAnswered,
      storageSupplyFailure: entry.storageSupplyFailure,
    };
  }

  watch(workspaceId: string): () => void {
    this.watchers.set(workspaceId, (this.watchers.get(workspaceId) ?? 0) + 1);
    this.keepReadingClosely();
    let isWatching = true;
    return () => {
      if (!isWatching) return;
      isWatching = false;
      const count = (this.watchers.get(workspaceId) ?? 1) - 1;
      if (count > 0) this.watchers.set(workspaceId, count);
      else this.watchers.delete(workspaceId);
      this.keepReadingClosely();
    };
  }

  refresh(workspaceId: string): void {
    this.sweepSoon(workspaceId);
  }

  /** Keep the account of its updates a workspace answered a write of its
   * update settings with, for a write made by another way than this
   * tracker's own. */
  takeWritten(workspaceId: string, answer: JsonObject): void {
    this.takeAnswered(workspaceId, answer);
  }

  refreshAll(): void {
    if (!this.isVisible() || this.listeners.size === 0) return;
    const nowMs = this.now().getTime();
    for (const [workspaceId, entry] of this.tracked)
      if (nowMs - entry.lastSweptAt >= REFRESH_FLOOR_MS)
        this.sweepSoon(workspaceId);
  }

  /** The workspaces read every thirty seconds: one whose settings page is
   * open, one whose backups are being set up, and one that is taking a
   * backup. */
  private closelyRead(): string[] {
    return [...this.tracked]
      .filter(
        ([workspaceId, entry]) =>
          !entry.isTooNew &&
          (this.watchers.has(workspaceId) ||
            (entry.isBackupReadAnswered &&
              (entry.backups?.setup.state === "INITIALIZING" ||
                entry.backups?.runs?.state === "RUNNING"))),
      )
      .map(([workspaceId]) => workspaceId);
  }

  private keepReadingClosely(): void {
    const isNeeded = this.listeners.size > 0 && this.closelyRead().length > 0;
    if (!isNeeded) {
      this.cancelCloseRead?.();
      this.cancelCloseRead = null;
      return;
    }
    if (this.cancelCloseRead !== null) return;
    this.cancelCloseRead = this.schedule(() => {
      this.cancelCloseRead = null;
      if (this.isVisible())
        for (const workspaceId of this.closelyRead())
          void this.sweep(workspaceId);
      this.keepReadingClosely();
    }, CLOSE_READ_INTERVAL_MS);
  }

  private keepTicking(): void {
    const isNeeded = this.listeners.size > 0 && this.tracked.size > 0;
    if (!isNeeded) {
      this.cancelTick?.();
      this.cancelTick = null;
      return;
    }
    if (this.cancelTick !== null) return;
    this.cancelTick = this.schedule(() => {
      this.cancelTick = null;
      this.tick();
      this.keepTicking();
    }, UPDATE_POLL_INTERVAL_MS);
  }

  /** Read whatever is due: everything of a workspace not read for
   * `UPDATE_SWEEP_INTERVAL_MS`, and the update state of each workspace that
   * says an update is running. */
  tick(): void {
    this.readDue(true);
  }

  /** `isPolling` is false between ticks: a running update is asked about on
   * the tick's own cadence, however often facts arrive. */
  private readDue(isPolling: boolean): void {
    if (!this.isVisible()) return;
    const nowMs = this.now().getTime();
    for (const [workspaceId, entry] of this.tracked) {
      if (nowMs >= entry.nextSweepAt) void this.sweep(workspaceId);
      else if (isPolling && !entry.isTooNew) void this.poll(workspaceId);
    }
  }

  private changed(): void {
    for (const listener of [...this.listeners]) listener();
  }

  /** Keep a workspace's account of its updates, unless the one already kept
   * is newer: a read that a write overtook answers from before the write.
   * Answers whether the row moved. */
  private take(
    workspaceId: string,
    entry: Tracked,
    state: UpdateState,
  ): boolean {
    if (entry.state !== null && state.as_of < entry.state.as_of) return false;
    const isChanged = !isSameAccount(entry.state, state);
    // The answer ends the row's reading as applying, whatever it says.
    const wasApplyUnseen = this.isApplyUnseen(entry);
    entry.state = state;
    entry.stateTakenAt = this.now().getTime();
    // A run under way is the answer to whatever was asked for before it.
    if (isRunInFlight(state)) entry.failure = null;
    this.tellOfRun(workspaceId, entry, state);
    return isChanged || wasApplyUnseen;
  }

  private tellOfRun(
    workspaceId: string,
    entry: Tracked,
    state: UpdateState,
  ): void {
    const run = state.run;
    const isRunHeld =
      isRunInFlight(state) && run !== null && run.chat_agent_name !== "";
    if (!isRunHeld) return;
    // A recurrence is one run whatever start it shows: none until its lead
    // writes its record.
    const told =
      run.recurrence_id !== ""
        ? run.recurrence_id
        : `${run.chat_agent_name}@${run.started_at ?? ""}`;
    if (told === entry.toldRun) return;
    entry.toldRun = told;
    this.deps.onRunUnderWay?.(workspaceId, run);
  }

  /** Keep the account a write of the workspace's update routes answered
   * with, which is the workspace's updates as the write left them. */
  private takeAnswered(
    workspaceId: string,
    answer: JsonObject,
  ): UpdateState | null {
    const entry = this.tracked.get(workspaceId);
    const state = parseUpdateState(answer.state);
    if (entry === undefined || state === null) return state;
    if (this.take(workspaceId, entry, state)) this.changed();
    return state;
  }

  /** Read everything of one workspace: its version, its update state and
   * its backup state. */
  async sweep(workspaceId: string): Promise<void> {
    const entry = this.tracked.get(workspaceId);
    if (entry === undefined || entry.isSweeping) return;
    entry.isSweeping = true;
    entry.lastSweptAt = this.now().getTime();
    entry.nextSweepAt = entry.lastSweptAt + UPDATE_SWEEP_INTERVAL_MS;
    try {
      // Asked afresh: a status kept from before an update names the version it left.
      const status = await this.deps.routes.status(workspaceId, {
        isFresh: true,
      });
      const call = await this.deps.routes.call(workspaceId, READ_UPDATE);
      const backups = await readBackupState(this.deps.routes, workspaceId);
      if (this.tracked.get(workspaceId) !== entry || entry.isSweepOwed) return;
      const isBackupStateChanged = this.noteBackups(
        workspaceId,
        entry,
        backups.reach === "SERVED" ? backups.state : null,
        backups.reach === "NOT_SERVED",
      );
      const lastVersion = entry.currentVersion;
      entry.currentVersion = status.status?.templateRef || entry.currentVersion;
      const wasTooNew = entry.isTooNew;
      const wasAnswered = entry.isLastReadAnswered;
      entry.isTooNew = call.reach === "NEWER_WORKSPACE";
      const state = call.answer === null ? null : parseUpdateState(call.answer);
      entry.isLastReadAnswered = state !== null || entry.isTooNew;
      // A workspace read here holds its own update settings, yet what is
      // kept of its status names no route for the read. That status is one
      // asked for during this read, or an older one when the asking above
      // went unanswered: either way the next call asks the workspace again.
      if (call.reach === "NOT_SERVED")
        this.deps.routes.forgetStatus(workspaceId);
      const isStateChanged =
        state !== null && this.take(workspaceId, entry, state);
      const isChanged =
        isStateChanged ||
        lastVersion !== entry.currentVersion ||
        wasTooNew !== entry.isTooNew ||
        wasAnswered !== entry.isLastReadAnswered ||
        !entry.hasBeenAsked ||
        isBackupStateChanged;
      entry.hasBeenAsked = true;
      if (state !== null) this.settle(workspaceId, entry, state);
      if (isChanged) this.changed();
      // Not waited for: a machine that does not answer must not hold the
      // workspace's own row back.
      if (!entry.isTooNew && this.isVisible())
        void this.readMachine(workspaceId, entry);
    } finally {
      entry.isSweeping = false;
      this.keepReadingClosely();
      if (entry.isSweepOwed) {
        entry.isSweepOwed = false;
        if (this.tracked.get(workspaceId) === entry)
          await this.sweep(workspaceId);
      }
    }
  }

  /** Read what a workspace's machine says of its own software, where its
   * doorway names that read. A machine that could not be asked, or did not
   * answer, keeps what it last said. */
  private async readMachine(
    workspaceId: string,
    entry: Tracked,
  ): Promise<void> {
    const machine = this.deps.machine;
    if (machine === undefined || entry.isMachineReadOut) return;
    entry.isMachineReadOut = true;
    try {
      const status = await machine.doorway.keptStatus(workspaceId);
      if (!status.ok) return;
      let said: MachineUpdateRow | null = null;
      if (isMachineUpdateServed(status.body)) {
        const update = await machine.update.read(workspaceId);
        if (!update.ok) return;
        said = machineUpdateRowOf(update.body);
      }
      if (this.tracked.get(workspaceId) !== entry) return;
      const isChanged = JSON.stringify(said) !== JSON.stringify(entry.machine);
      entry.machine = said;
      if (isChanged) this.changed();
    } finally {
      entry.isMachineReadOut = false;
    }
  }

  /** Keep what a read of a workspace's backups answered, and supply the
   * storage of one that awaits it. A read that was not answered leaves what
   * was last read in place, as a reading that is not current; `isUnserved`
   * is a workspace that serves no such read, of which nothing is kept.
   * Answers whether the reading a page is handed changed. */
  private noteBackups(
    workspaceId: string,
    entry: Tracked,
    state: BackupState | null,
    isUnserved: boolean,
  ): boolean {
    const wasAnswered = entry.isBackupReadAnswered;
    entry.isBackupReadAnswered = state !== null;
    if (state === null) {
      if (entry.backups === null) return false;
      if (!isUnserved) return wasAnswered;
      entry.backups = null;
      entry.storageSupplyFailure = null;
      return true;
    }
    const isChanged =
      !wasAnswered ||
      JSON.stringify(entry.backups) !== JSON.stringify(state) ||
      (entry.storageSupplyFailure !== null &&
        !isAwaitingImbueCloudStorage(state));
    entry.backups = state;
    // A setup under way may still end without storage, when the store
    // refuses what was supplied: the rest after an attempt lasts until the
    // workspace holds storage that works, or backs up somewhere else.
    // An attempt under way keeps its mark whatever is read meanwhile.
    if (
      entry.nextStorageSupplyAt !== SUPPLY_UNDER_WAY &&
      (state.destination !== "IMBUE_CLOUD" || state.setup.state === "READY")
    )
      entry.nextStorageSupplyAt = 0;
    if (!isAwaitingImbueCloudStorage(state)) entry.storageSupplyFailure = null;
    else if (
      this.deps.supplyStorage !== undefined &&
      this.now().getTime() >= entry.nextStorageSupplyAt
    )
      void this.attemptSupply(workspaceId, this.deps.supplyStorage);
    return isChanged;
  }

  /** `supply` for a page that asks for a workspace's storage itself, with
   * each attempt counted as this window's own: the read that follows a
   * page's attempt then supplies nothing more. */
  countingSupplies(supply: SupplyBackupStorage): SupplyBackupStorage {
    return (workspaceId) => this.attemptSupply(workspaceId, supply);
  }

  /** `heldSettings` for whoever else gives a workspace its settings, a page
   * among them: a write that changed the workspace's update settings is
   * followed by a read of its row, as the tracker's own is. The tracker's
   * write for the same change then finds nothing left to change. */
  readingAfterWrites(
    heldSettings: WorkspaceHeldSettings,
  ): WorkspaceHeldSettings {
    return {
      write: async (workspaceId) => {
        const written = await heldSettings.write(workspaceId);
        if (written.updateSettings.outcome === "WRITTEN")
          this.sweepSoon(workspaceId);
        return written;
      },
      setOwnUpdateSettings: (workspaceId, own) =>
        heldSettings.setOwnUpdateSettings(workspaceId, own),
      setChannel: (workspaceId, channel) =>
        heldSettings.setChannel(workspaceId, channel),
    };
  }

  /** Supply the storage a workspace awaits, and keep how that ended. No
   * other attempt is begun while one is under way, which may wait out a
   * backup lease, nor for a while after one has ended: a plan with no room
   * stays without room. */
  private async attemptSupply(
    workspaceId: string,
    supply: SupplyBackupStorage,
  ): Promise<BackupStorageSupply> {
    const entry = this.tracked.get(workspaceId);
    if (entry === undefined) return supply(workspaceId);
    entry.nextStorageSupplyAt = SUPPLY_UNDER_WAY;
    let supplied: BackupStorageSupply;
    try {
      supplied = await supply(workspaceId);
    } finally {
      entry.nextStorageSupplyAt =
        this.now().getTime() + STORAGE_SUPPLY_RETRY_AFTER_MS;
    }
    if (this.tracked.get(workspaceId) !== entry) return supplied;
    if (
      supplied.outcome === "SUPPLIED" ||
      supplied.outcome === "NOT_AWAITING"
    ) {
      entry.storageSupplyFailure = null;
      // A read on its way may have been answered before the workspace took
      // the storage, and must not put that older reading back.
      if (entry.isSweeping) entry.isSweepOwed = true;
      this.noteBackups(workspaceId, entry, supplied.state, false);
      this.keepReadingClosely();
    } else {
      entry.storageSupplyFailure = supplied;
      // The read that tries again is the first one the rest allows: the
      // sweep due five minutes after the last would come just before the
      // rest ends. A read due sooner stays, and the sweep after it comes
      // once the rest is over.
      if (entry.nextSweepAt === entry.lastSweptAt + UPDATE_SWEEP_INTERVAL_MS)
        entry.nextSweepAt = entry.nextStorageSupplyAt;
    }
    this.changed();
    return supplied;
  }

  /** A workspace that holds no update settings arms nothing: it is given
   * them as soon as it is seen without, and read again once it has had time
   * to read its channel's version. */
  private settle(
    workspaceId: string,
    entry: Tracked,
    state: UpdateState,
  ): void {
    if (state.settings !== null && state.channel_version !== null) return;
    if (state.settings === null) void this.deps.heldSettings.write(workspaceId);
    // Once: a workspace whose channel publishes no version stays without one.
    if (entry.hasSettled) return;
    entry.hasSettled = true;
    entry.nextSweepAt = this.now().getTime() + SETTLING_SWEEP_DELAY_MS;
  }

  /** Ask a workspace that says an update is running how the update stands.
   * The workspace cannot say so by itself when the run moves on. */
  async poll(workspaceId: string): Promise<void> {
    const entry = this.tracked.get(workspaceId);
    if (entry === undefined || entry.isPolling || entry.isSweeping) return;
    if (!isRunInFlight(entry.state)) return;
    entry.isPolling = true;
    try {
      const call = await this.deps.routes.call(workspaceId, READ_UPDATE);
      if (this.tracked.get(workspaceId) !== entry) return;
      // A workspace that does not answer keeps the row it last gave: an
      // apply takes its services down for as long as it lasts.
      const state = call.answer === null ? null : parseUpdateState(call.answer);
      if (state === null) return;
      if (this.take(workspaceId, entry, state)) this.changed();
      if (!isRunInFlight(entry.state)) {
        // The update may have given the workspace routes it did not have,
        // and its version has moved: both are read again at once.
        this.deps.routes.forgetStatus(workspaceId);
        entry.nextSweepAt = 0;
        entry.isPolling = false;
        await this.sweep(workspaceId);
      }
    } finally {
      entry.isPolling = false;
    }
  }

  /** Read a workspace again at once, for something that changed it by
   * another way than its update routes. A read already on its way began
   * before the change: it is owed another, which `sweep` makes when it ends. */
  private sweepSoon(workspaceId: string): void {
    const entry = this.tracked.get(workspaceId);
    if (entry === undefined) return;
    entry.nextSweepAt = 0;
    entry.isSweepOwed = entry.isSweeping;
    void this.sweep(workspaceId);
  }

  /** The account a request is judged by before it is sent: none for a
   * workspace this build is too old for, whose row shows nothing of the
   * account it gave before. */
  private shownStateOf(entry: Tracked): UpdateState | null {
    return entry.isTooNew ? null : entry.state;
  }

  /** Whether the workspace would take `action` as things stand. A workspace
   * that has said nothing yet is asked, and answers for itself. */
  private isAllowed(entry: Tracked, action: UpdateAction): boolean {
    const state = this.shownStateOf(entry);
    return state === null || state.allowed_actions.includes(action);
  }

  /** Whether a run holds the row: one the workspace says is in flight, or a
   * start this window sent that it has not answered yet. */
  private isRunHeld(entry: Tracked): boolean {
    return IN_FLIGHT_ACTIVITIES.has(shownUpdateActivity(this.partsOf(entry)));
  }

  /** The target of an update asked for now or scheduled, or the refusal to
   * send instead.
   *
   * A target the user named goes past the gate on what is available: the run
   * judges whether the ref exists. A request that names none falls back to
   * the armed schedule's target, so pressing the plain button under
   * "Scheduled to update to X" does not quietly retarget it. */
  private targetOf(
    entry: Tracked,
    targetRef: string,
    nothingToDoSentence: string,
  ): string | RequestResult {
    const state = this.shownStateOf(entry);
    // A fresh run would set aside the work the decision is about.
    if (state?.run?.verdict === "NEEDS_DECISION")
      return refusalFailure(DECISION_PENDING_SENTENCE, "DECISION_PENDING");
    const named = targetRef.trim();
    if (named !== "" && !OVERRIDE_REF_PATTERN.test(named))
      return {
        ok: false,
        status: 400,
        body: { error: INVALID_REF_SENTENCE, code: "INVALID_REF" },
        answeredBy: "upstream",
      };
    const availability = this.partsOf(entry).detection.availability;
    if (named === "" && !DISPATCHABLE_AVAILABILITIES.has(availability))
      return refusalFailure(nothingToDoSentence, "NOTHING_TO_UPDATE");
    return named || (state?.schedule?.override_ref ?? "");
  }

  /** Start an update now. `targetRef` names an exact version, branch or
   * ref; "" is the version the workspace's release channel is on.
   *
   * Whether an update is on offer is this client's to judge, and the
   * workspace's own refusal is the last word on whether one starts: nothing
   * the workspace last said of what it would take holds a start back. */
  async start(workspaceId: string, targetRef: string): Promise<RequestResult> {
    const entry = this.tracked.get(workspaceId);
    if (entry === undefined)
      return unreachedFailure(
        DISPATCH_REFUSAL_SENTENCES.UNREACHABLE,
        "UNREACHABLE",
        NOT_TRACKED_DETAIL,
      );
    const target = this.targetOf(
      entry,
      targetRef,
      "This workspace has no update to run.",
    );
    if (typeof target !== "string") return target;
    let dispatch: Dispatch;
    try {
      dispatch = await this.dispatch(workspaceId, entry, target);
    } catch (error) {
      // Answered in the words the row records: a caller of an update action
      // takes a result, and has nothing that catches.
      return unreachedFailure(
        DISPATCH_RAISED_FAILURE.message,
        DISPATCH_RAISED_FAILURE.code,
        detailOfRaised(error),
      );
    }
    return dispatchResult(dispatch, this.gettingCurrent);
  }

  /** Start a run, having claimed the row for it.
   *
   * The claim is made before anything is sent, so a second press loses in
   * place of starting a second update, and the row reads as starting until
   * the workspace answers. A start refused before the claim, for a run the
   * row holds or a kernel restart it shows, is answered to the press alone.
   * Every way out after the claim that did not start a run records why on
   * the row every surface reads: the surface that pressed may be gone by
   * the time the answer comes. A start that raised is raised again once the
   * row says so. */
  private async dispatch(
    workspaceId: string,
    entry: Tracked,
    target: string,
  ): Promise<Dispatch> {
    const isKernelFixInFlight =
      (this.message.facts[workspaceId]?.kernel?.activity ?? "IDLE") !== "IDLE";
    if (isKernelFixInFlight)
      return { outcome: "KERNEL_RESTART_IN_FLIGHT", detail: "" };
    if (this.isRunHeld(entry))
      return { outcome: "ALREADY_RUNNING", detail: "" };
    entry.pendingStartTarget = target;
    entry.failure = null;
    this.changed();
    let dispatch: Dispatch | null = null;
    let detail = "";
    try {
      dispatch = await this.startClaimedRun(workspaceId, target);
      return dispatch;
    } catch (error) {
      detail = detailOfRaised(error);
      throw error;
    } finally {
      entry.pendingStartTarget = null;
      // A run the workspace says is under way is the answer to the press,
      // whatever else the workspace said of the start.
      entry.failure = isRunInFlight(entry.state)
        ? null
        : this.failureOf(dispatch, detail);
      if (this.tracked.get(workspaceId) === entry) this.changed();
    }
  }

  /** What a dispatch that started nothing leaves on the row; null for one
   * that started a run. A null `dispatch` is a start that raised, and
   * `raisedDetail` what it raised with. */
  private failureOf(
    dispatch: Dispatch | null,
    raisedDetail: string,
  ): UpdateDispatchFailure | null {
    if (dispatch === null)
      return { ...DISPATCH_RAISED_FAILURE, detail: raisedDetail };
    if (dispatch.outcome === "DISPATCHED") return null;
    // The row's sign-in state is the answer; a failure line beside it would say it twice.
    if (dispatch.outcome === "NEEDS_SIGN_IN") return null;
    // The window's own trouble, which says nothing of the workspace.
    if (dispatch.outcome === LOGIN_LAPSED) return null;
    return {
      message:
        dispatch.outcome === TOO_NEW
          ? newerWorkspaceSentence(this.gettingCurrent)
          : DISPATCH_REFUSAL_SENTENCES[dispatch.outcome],
      detail: dispatch.detail,
      code: dispatch.outcome,
    };
  }

  private sendStart(
    workspaceId: string,
    target: string,
  ): Promise<WorkspaceRouteCall<JsonObject>> {
    // The newest version it may take, and whether it has backups to fall
    // back on, are the workspace's own to know.
    return this.deps.routes.call(workspaceId, {
      operation: "update.start",
      method: "POST",
      path: `${UPDATE_PATH}/start`,
      body: { override_ref: target },
    });
  }

  /** The start is tried against the workspace as it stands, and its machine
   * is started only when the start could not reach it. A start that this
   * window's lapsed login kept from the workspace starts no machine: the
   * workspace may be running, and no start of it would let the window in.
   *
   * The workspace answers as soon as it has accepted the start, with its
   * updates as that left them. How creating the run's chat then goes is
   * the workspace's to say, in what it answers next. */
  private async startClaimedRun(
    workspaceId: string,
    target: string,
  ): Promise<Dispatch> {
    let call = await this.sendStart(workspaceId, target);
    if (call.reach === "NOT_REACHED" && !call.isLoginLapsed) {
      const started = await this.deps.startWorkspace(workspaceId);
      if (!started.isStarted)
        return {
          outcome: "START_FAILED",
          detail: boundedDetail(started.failureDetail),
        };
      this.deps.routes.forgetStatus(workspaceId);
      call = await this.sendStart(workspaceId, target);
    }
    if (call.isLoginLapsed) return { outcome: LOGIN_LAPSED, detail: "" };
    if (call.reach === "NEWER_WORKSPACE")
      return { outcome: TOO_NEW, detail: "" };
    if (call.reach === "NOT_REACHED")
      return { outcome: "UNREACHABLE", detail: callDetail(call) };
    if (call.answer === null)
      return { outcome: "SPAWN_FAILED", detail: callDetail(call) };
    this.takeAnswered(workspaceId, call.answer);
    const detail = boundedDetail(textField(call.answer, "detail"));
    switch (textField(call.answer, "outcome")) {
      case "STARTING":
        return { outcome: "DISPATCHED", detail: "" };
      case "ALREADY_RUNNING":
        return { outcome: "ALREADY_RUNNING", detail };
      case "NEEDS_SIGN_IN":
        return { outcome: "NEEDS_SIGN_IN", detail: "" };
      case "TOO_OLD_TO_UPDATE":
        return { outcome: "UNSUPPORTED", detail: "" };
      case "NO_CHANNEL_VERSION":
        return { outcome: "NO_CHANNEL_VERSION", detail };
      case "NO_UPDATE_SETTINGS":
        void this.deps.heldSettings.write(workspaceId);
        return { outcome: "NO_UPDATE_SETTINGS", detail };
      default:
        return { outcome: "SPAWN_FAILED", detail };
    }
  }

  /** Arm an update for the next quiet hours; `targetRef` as for `start`.
   * A stopped workspace is never started for it: the dispatcher that starts
   * the run lives in the workspace, which has to be running through quiet
   * hours anyway. */
  async scheduleUpdate(
    workspaceId: string,
    targetRef: string,
  ): Promise<RequestResult> {
    const entry = this.tracked.get(workspaceId);
    if (entry === undefined)
      return scheduleResult(
        { outcome: "NOT_RUNNING", detail: NOT_TRACKED_DETAIL },
        this.gettingCurrent,
      );
    const target = this.targetOf(
      entry,
      targetRef,
      "This workspace has no update to schedule.",
    );
    if (typeof target !== "string") return target;
    // A schedule armed during a run outlives it: if the run ends waiting on
    // a decision, the window would start a fresh run that sets the kept work aside.
    if (this.isRunHeld(entry))
      return dispatchResult(
        { outcome: "ALREADY_RUNNING", detail: "" },
        this.gettingCurrent,
      );
    // What is left is a workspace with nothing to run a schedule by.
    if (!this.isAllowed(entry, "SCHEDULE"))
      return scheduleResult(
        { outcome: "NO_CRON", detail: "" },
        this.gettingCurrent,
      );
    return scheduleResult(
      await this.arm(workspaceId, target),
      this.gettingCurrent,
    );
  }

  private async arm(workspaceId: string, target: string): Promise<Schedule> {
    const call = await this.deps.routes.call(workspaceId, {
      operation: "update.schedule.write",
      method: "PUT",
      path: `${UPDATE_PATH}/schedule`,
      body: { override_ref: target, is_auto_armed: false },
    });
    if (call.isLoginLapsed) return { outcome: LOGIN_LAPSED, detail: "" };
    if (call.reach === "NEWER_WORKSPACE")
      return { outcome: TOO_NEW, detail: "" };
    if (call.reach === "NOT_REACHED")
      return { outcome: "NOT_RUNNING", detail: callDetail(call) };
    if (call.answer === null)
      return { outcome: "FAILED", detail: callDetail(call) };
    this.takeAnswered(workspaceId, call.answer);
    const detail = boundedDetail(textField(call.answer, "detail"));
    switch (textField(call.answer, "outcome")) {
      case "ARMED": {
        const entry = this.tracked.get(workspaceId);
        if (entry !== undefined && entry.failure !== null) {
          entry.failure = null;
          this.changed();
        }
        return { outcome: "ARMED", detail: "" };
      }
      case "NEEDS_SIGN_IN":
        return { outcome: "NEEDS_SIGN_IN", detail };
      case "NO_CRON":
        return { outcome: "NO_CRON", detail };
      case "TOO_OLD_TO_UPDATE":
        return { outcome: "UNSUPPORTED", detail };
      case "NO_CHANNEL_VERSION":
        return { outcome: "NO_CHANNEL_VERSION", detail };
      case "NO_UPDATE_SETTINGS":
        void this.deps.heldSettings.write(workspaceId);
        return { outcome: "NO_UPDATE_SETTINGS", detail };
      default:
        return { outcome: "FAILED", detail };
    }
  }

  async cancelSchedule(workspaceId: string): Promise<RequestResult> {
    const call = await this.deps.routes.call(workspaceId, CANCEL_SCHEDULE);
    if (call.isLoginLapsed) return loginLapsedFailure();
    if (call.reach === "NEWER_WORKSPACE")
      return newerWorkspaceFailure(this.gettingCurrent);
    if (call.answer === null)
      return unreachedFailure(
        CANCEL_FAILURE_SENTENCE,
        "CANCEL_UNREACHED",
        callDetail(call),
      );
    this.takeAnswered(workspaceId, call.answer);
    return OK;
  }

  /** Skip the version the workspace's release channel is on: it cancels any
   * schedule, and a decision its last run is waiting on is put away with it,
   * since the user chose not to take this version. */
  async skip(workspaceId: string): Promise<RequestResult> {
    const entry = this.tracked.get(workspaceId);
    if (entry === undefined)
      return unreachedFailure(
        SKIP_FAILURE_SENTENCE,
        "SKIP_UNREACHED",
        NOT_TRACKED_DETAIL,
      );
    // Nothing was read of such a workspace, its channel's version included.
    if (entry.isTooNew) return newerWorkspaceFailure(this.gettingCurrent);
    const targetRef = entry.state?.channel_version?.template_ref ?? "";
    if (targetRef === "")
      return refusalFailure(NOTHING_TO_SKIP_SENTENCE, "NO_CHANNEL_VERSION");
    const call = await this.deps.routes.call(workspaceId, {
      operation: "update.skip",
      method: "POST",
      path: `${UPDATE_PATH}/skip`,
      body: { target_ref: targetRef, skipped_at: this.now().getTime() / 1000 },
    });
    if (call.isLoginLapsed) return loginLapsedFailure();
    if (call.reach === "NEWER_WORKSPACE")
      return newerWorkspaceFailure(this.gettingCurrent);
    if (call.answer === null)
      return unreachedFailure(
        SKIP_FAILURE_SENTENCE,
        "SKIP_UNREACHED",
        callDetail(call),
      );
    const state = this.takeAnswered(workspaceId, call.answer);
    if (state?.run?.verdict === "NEEDS_DECISION")
      await this.dismissOutcome(workspaceId);
    return OK;
  }

  /** Put away how the last run ended, or why the last one asked for never
   * went out. The workspace records which run or which start it was, so
   * that every client stops showing it; what only this window held is put
   * away here alone. */
  async dismissOutcome(workspaceId: string): Promise<RequestResult> {
    const entry = this.tracked.get(workspaceId);
    if (entry === undefined) return OK;
    const state = entry.state;
    if (state !== null && this.isAllowed(entry, "DISMISS_OUTCOME")) {
      const run = state.run;
      const isRunOutcomeShowing =
        run !== null && (run.verdict !== null || state.activity === "STALLED");
      const dismissed = await this.dismiss(workspaceId, {
        ...(state.start_failure === null
          ? {}
          : { start_failure_attempt_id: state.start_failure.attempt_id }),
        ...(isRunOutcomeShowing && run.started_at !== null
          ? { outcome_run_started_at: run.started_at }
          : {}),
      });
      if (dismissed !== null) return dismissed;
    }
    if (this.tracked.get(workspaceId) === entry && entry.failure !== null) {
      entry.failure = null;
      this.changed();
    }
    return OK;
  }

  /** Put away the note that the workspace was updated. */
  async dismissNote(workspaceId: string): Promise<RequestResult> {
    const entry = this.tracked.get(workspaceId);
    const run = entry?.state?.run ?? null;
    if (entry === undefined || run === null || run.started_at === null)
      return OK;
    if (!this.isAllowed(entry, "DISMISS_NOTE")) return OK;
    return (
      (await this.dismiss(workspaceId, {
        note_run_started_at: run.started_at,
      })) ?? OK
    );
  }

  /** Record a dismissal in the workspace, which names a run by its start
   * exactly as the workspace gave it. Answers the refusal when the workspace
   * did not take it, and null when it did, or there was nothing to name. */
  private async dismiss(
    workspaceId: string,
    body: JsonObject,
  ): Promise<RequestResult | null> {
    if (Object.keys(body).length === 0) return null;
    const call = await this.deps.routes.call(workspaceId, {
      operation: "update.dismiss",
      method: "POST",
      path: `${UPDATE_PATH}/dismissals`,
      body,
    });
    if (call.isLoginLapsed) return loginLapsedFailure();
    if (call.reach === "NEWER_WORKSPACE")
      return newerWorkspaceFailure(this.gettingCurrent);
    if (call.answer === null)
      return unreachedFailure(
        DISMISS_FAILURE_SENTENCE,
        "DISMISS_UNREACHED",
        callDetail(call),
      );
    this.takeAnswered(workspaceId, call.answer);
    return null;
  }

  /** The workspaces of `workspaceIds` a bulk action may act on: confirmed
   * behind, with no run under way and no decision waiting. Checked here
   * because the list a page sends can be a moment stale. A workspace this
   * build is too old for is none of them, whatever was read of it before. */
  private eligibleOf(workspaceIds: readonly string[]): string[] {
    return workspaceIds.filter((workspaceId) => {
      const entry = this.tracked.get(workspaceId);
      if (entry === undefined || entry.isTooNew) return false;
      return (
        OFFERED_AVAILABILITIES.has(
          this.partsOf(entry).detection.availability,
        ) &&
        !this.isRunHeld(entry) &&
        entry.state?.run?.verdict !== "NEEDS_DECISION"
      );
    });
  }

  /** The answer to an action on every listed workspace that this window's
   * lapsed login would keep from each of them, or null when it would not.
   * Such an action leaves nothing on any row, and nobody waits on it, so it
   * is refused whole before it begins, with the answer a start of one
   * workspace gets. One status, asked afresh of the first workspace the
   * action would act on, tells: what carries the request refuses the
   * window's login before any workspace is asked. */
  async loginLapsedRefusal(
    workspaceIds: readonly string[],
  ): Promise<RequestResult | null> {
    const [workspaceId] = this.eligibleOf(workspaceIds);
    if (workspaceId === undefined) return null;
    const read = await this.deps.routes.status(workspaceId, { isFresh: true });
    return read.isLoginLapsed ? loginLapsedFailure() : null;
  }

  /** Start an update of each listed workspace, one at a time and with
   * nobody waiting: each row reports its own outcome. */
  async startEvery(workspaceIds: readonly string[]): Promise<void> {
    for (const workspaceId of this.eligibleOf(workspaceIds)) {
      const entry = this.tracked.get(workspaceId);
      if (entry === undefined) continue;
      try {
        await this.dispatch(workspaceId, entry, "");
      } catch (error) {
        // A start that raised must not cost the workspaces after it theirs.
        // Its own row already says that it never went out, and with what.
        console.warn(`Starting the update of ${workspaceId} raised:`, error);
      }
    }
  }

  /** Arm an update of each listed workspace, recording a refusal on its row. */
  async scheduleEvery(workspaceIds: readonly string[]): Promise<void> {
    for (const workspaceId of this.eligibleOf(workspaceIds)) {
      const entry = this.tracked.get(workspaceId);
      if (entry === undefined) continue;
      // Re-arming rewrites the schedule, so a workspace already pointed at a
      // named version keeps it.
      const schedule = await this.arm(
        workspaceId,
        entry.state?.schedule?.override_ref ?? "",
      );
      // A sign-in refusal is the row's own state, and a lapsed login is the
      // window's trouble and none of the workspace's.
      if (
        schedule.outcome === "ARMED" ||
        schedule.outcome === "NEEDS_SIGN_IN" ||
        schedule.outcome === LOGIN_LAPSED
      )
        continue;
      // A workspace that left the facts and came back meanwhile is another
      // row now, which the refusal of the one that left is not put on. A run
      // that began meanwhile is the answer to the request.
      if (this.tracked.get(workspaceId) !== entry || this.isRunHeld(entry))
        continue;
      entry.failure = {
        message:
          schedule.outcome === TOO_NEW
            ? newerWorkspaceSentence(this.gettingCurrent)
            : SCHEDULE_REFUSAL_SENTENCES[schedule.outcome],
        detail: schedule.detail,
        code: schedule.outcome,
      };
      this.changed();
    }
  }
}
