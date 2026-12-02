// A workspace's backups as a client asks for them, through the workspace's
// own routes and the connector.
//
// The workspace sets its backups up itself: it makes the repository's
// password, initialises the repository, installs the credentials, and tries
// again when any of that fails. A client names where the backups go, supplies
// the storage that destination needs, and reads how the setup stands. It
// keeps nothing about a setup between its requests.

import { isBackupRoomRefusal } from "../connector/backupRepositories";
import type { ConnectorBackupRepositories } from "../connector/backupRepositories";
import {
  connectorFailureOf,
  connectorReadFailureKindOf,
} from "../connector/failure";
import { browserSchedule } from "../lifecycle/operation";
import type { Schedule } from "../lifecycle/operation";
import type { ClientResult, JsonObject, RequestOutcome } from "../result";
import type { BackupChangeEnd, BackupStorageChoice } from "./backupService";
import { parseResticEnv } from "./resticEnv";
import {
  loginLapsedFailure,
  newerWorkspaceFailure,
  refusalFailure,
  unreachedFailure,
} from "./refusals";
import type { WorkspaceRouteCall, WorkspaceRoutes } from "./routes";

export type BackupDestinationKind = "NONE" | "IMBUE_CLOUD" | "OWN_STORAGE";

/** How the setup of a workspace's backups stands.
 *
 * - NONE: no destination is chosen.
 * - AWAITING_STORAGE: a destination is chosen, and the workspace holds no
 *   storage credentials that work for it.
 * - INITIALIZING: an attempt at the setup is running.
 * - READY: the credentials are in place for the destination.
 * - FAILED: the last attempt failed, and the workspace tries again. */
export type BackupSetupState =
  "NONE" | "AWAITING_STORAGE" | "INITIALIZING" | "READY" | "FAILED";

export interface BackupSetup {
  readonly state: BackupSetupState;
  /** What failed, or why storage is awaited; "" otherwise. */
  readonly detail: string;
  /** Seconds since the epoch; null when there was no attempt. */
  readonly started_at: number | null;
  readonly finished_at: number | null;
  /** When the workspace tries a failed setup again; null otherwise. */
  readonly retry_at: number | null;
}

/** Who holds the backup lease, which keeps two backup operations apart:
 * `setup` for the workspace's own setup, or the name of a program of the
 * desktop's (`restore`, `backup-service-update`, `store-migration`). */
export interface BackupLease {
  readonly holder: string;
  readonly taken_at: number;
  readonly expires_at: number;
}

/** How the workspace's backup runs stand.
 *
 * - RUNNING: a backup is being taken.
 * - OUT_OF_STORAGE: the newest one was not taken, or was refused, because the
 *   account is over its backup storage.
 * - FAILING: the newest one failed.
 * - NONE_YET: backups were set up a little while ago, and none has ended.
 * - UP_TO_DATE: the last success is recent.
 * - STALE: none has succeeded for longer than backups are apart. */
export type BackupRunsState =
  | "RUNNING"
  | "OUT_OF_STORAGE"
  | "FAILING"
  | "NONE_YET"
  | "UP_TO_DATE"
  | "STALE";

export interface BackupRuns {
  readonly state: BackupRunsState;
  /** Seconds since the epoch; null when no backup has succeeded. */
  readonly last_success_at: number | null;
  /** Seconds since the epoch; null when none has failed. */
  readonly last_failure_at: number | null;
  /** What the newest failure said; "" unless backups are failing or out of
   * storage. */
  readonly failure_detail: string;
}

/** The settings of a workspace's backups that a client reads and writes. */
export interface BackupSettings {
  /** How long after one backup the workspace starts the next. */
  readonly interval_seconds: number;
}

/** Everything a client reads about a workspace's backups, as the workspace
 * answers it. */
export interface BackupState {
  readonly destination: BackupDestinationKind;
  readonly setup: BackupSetup;
  /** Whether the credentials are in place, which is what the workspace's
   * backup service runs on. */
  readonly is_configured: boolean;
  readonly is_verification_enabled: boolean;
  /** The repository's address with any credential taken out; "" when there
   * is none. */
  readonly repository: string;
  /** The SHA-256, in hex, of the credentials in use; "" when there are none. */
  readonly credentials_digest: string;
  /** Null when nobody holds the backup lease. */
  readonly lease: BackupLease | null;
  /** Null when the workspace's backups are not set up, when it cannot say
   * how its runs stand, and for a workspace on a template that says nothing
   * of them. */
  readonly runs: BackupRuns | null;
  /** Null for a workspace on a template that answers none. */
  readonly settings: BackupSettings | null;
}

/** One backup a workspace's repository holds. */
export interface BackupSnapshotEntry {
  readonly snapshot_id: string;
  /** When it was taken, as restic prints it. */
  readonly time: string;
  readonly tags: readonly string[];
  /** Null where the backup does not say. */
  readonly total_size_bytes: number | null;
}

/** A download the workspace has reserved: `path` is where it is fetched, at
 * the address the workspace's own routes are served at, and begins with a
 * `/`, so written after that address it names nothing anywhere else. */
export interface BackupExport {
  readonly export_id: string;
  readonly path: string;
  readonly total_size_bytes: number | null;
}

/** The storage Imbue Cloud issued for a workspace: what the connector's
 * create of a repository answers. */
export interface ImbueCloudStorage {
  readonly repository_url: string;
  readonly rest_username: string;
  readonly rest_password: string;
}

/** Storage of the user's own: the repository, and the variables of its
 * storage as the user typed them. The repository's password is never among
 * them. */
export interface OwnStorage {
  readonly repository: string;
  readonly backend_env: Readonly<Record<string, string>>;
}

/** Where a workspace's backups are to go, with the storage that destination
 * needs where the client has some. Named with no storage, the workspace uses
 * what it kept for the destination, and awaits storage when it kept none. */
export type BackupDestination =
  | { readonly kind: "NONE" }
  | { readonly kind: "IMBUE_CLOUD"; readonly storage?: ImbueCloudStorage }
  | { readonly kind: "OWN_STORAGE"; readonly storage?: OwnStorage };

/** Why a call sent the workspace nothing it took, in the route caller's own
 * terms, with REFUSED for a refusal of the route's own, and LOGIN_LAPSED for
 * a call that this client's lapsed login with what carries it kept from the
 * workspace (`WorkspaceRouteCall.isLoginLapsed`). */
export type BackupCallReach =
  | "NOT_SERVED"
  | "NEWER_WORKSPACE"
  | "NOT_REACHED"
  | "LOGIN_LAPSED"
  | "FAILED"
  | "REFUSED";

export type BackupStateRead =
  | { readonly reach: "SERVED"; readonly state: BackupState }
  | { readonly reach: BackupCallReach; readonly detail: string };

/** What naming a destination came to.
 *
 * - TAKEN: the workspace recorded it. `isSetupBegun` is false when the
 *   request left the workspace's setup nothing to do.
 * - LEASE_HELD: another backup operation is running in the workspace. */
export type BackupDestinationWrite =
  | {
      readonly outcome: "TAKEN";
      readonly state: BackupState;
      readonly isSetupBegun: boolean;
    }
  | {
      readonly outcome: "LEASE_HELD";
      readonly lease: BackupLease | null;
      readonly detail: string;
    }
  | {
      readonly outcome: BackupCallReach;
      /** The route's code for a refusal of its own; "" otherwise. */
      readonly code: string;
      readonly detail: string;
    };

export const BACKUPS_PATH = "/api/workspace/backups";
const DESTINATION_PATH = `${BACKUPS_PATH}/destination`;
const CREDENTIALS_PATH = `${BACKUPS_PATH}/credentials`;
const VERIFICATION_PATH = `${BACKUPS_PATH}/verification`;
const RUNS_PATH = `${BACKUPS_PATH}/runs`;
const SETTINGS_PATH = `${BACKUPS_PATH}/settings`;
const SNAPSHOTS_PATH = `${BACKUPS_PATH}/snapshots`;
const EXPORT_PATH = `${BACKUPS_PATH}/export`;

/** The code of the destination route's refusal while the lease is held. */
export const BACKUP_OPERATION_RUNNING_CODE = "BACKUP_OPERATION_RUNNING";
/** The reason a change failed because the account's plan has no room. */
export const STORAGE_QUOTA_EXCEEDED_REASON = "STORAGE_QUOTA_EXCEEDED";
/** The code of the destination route's refusal of what it was sent. */
const INVALID_DESTINATION_CODE = "INVALID_DESTINATION";
/** The code of a route's refusal for a workspace whose backups are not set up. */
export const BACKUPS_NOT_CONFIGURED_CODE = "BACKUPS_NOT_CONFIGURED";
/** The code of the export route's refusal while another download is prepared. */
export const EXPORT_RUNNING_CODE = "EXPORT_RUNNING";
/** The code of the export route's refusal for a backup the repository lacks. */
export const UNKNOWN_SNAPSHOT_CODE = "UNKNOWN_SNAPSHOT";
/** The code of the export route's refusal for a workspace with no disk to
 * prepare a download on. */
export const NO_ROOM_TO_EXPORT_CODE = "NO_ROOM_TO_EXPORT";
/** The code of a change refused because the workspace cannot use the storage
 * as the user described it. */
export const BACKUP_DESTINATION_INVALID_CODE = "BACKUP_DESTINATION_INVALID";
/** The code of a change that failed because the workspace could not be
 * reached. */
export const BACKUP_WORKSPACE_UNREACHED_CODE = "BACKUP_WORKSPACE_UNREACHED";
/** The code of a change refused because the workspace's account must sign in
 * again before Imbue Cloud issues its storage. */
export const BACKUP_STORAGE_SIGN_IN_NEEDED_CODE =
  "BACKUP_STORAGE_SIGN_IN_NEEDED";
/** The code of a change that failed because a request for the workspace's
 * Imbue Cloud storage did, in a way signing in again does not mend. */
export const BACKUP_STORAGE_REQUEST_FAILED_CODE =
  "BACKUP_STORAGE_REQUEST_FAILED";

const HTTP_ACCEPTED = 202;

const UNREADABLE_ANSWER =
  "the workspace answered with something this app cannot read";

const DESTINATION_KINDS: ReadonlySet<string> = new Set([
  "NONE",
  "IMBUE_CLOUD",
  "OWN_STORAGE",
]);
const SETUP_STATES: ReadonlySet<string> = new Set([
  "NONE",
  "AWAITING_STORAGE",
  "INITIALIZING",
  "READY",
  "FAILED",
]);
const RUNS_STATES: ReadonlySet<string> = new Set([
  "RUNNING",
  "OUT_OF_STORAGE",
  "FAILING",
  "NONE_YET",
  "UP_TO_DATE",
  "STALE",
]);

function isObject(value: unknown): value is JsonObject {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isNumberOrNull(value: unknown): value is number | null {
  return value === null || typeof value === "number";
}

function leaseOf(value: unknown): BackupLease | null | undefined {
  if (value === null) return null;
  if (!isObject(value)) return undefined;
  const { holder, taken_at, expires_at } = value;
  if (
    typeof holder !== "string" ||
    typeof taken_at !== "number" ||
    typeof expires_at !== "number"
  )
    return undefined;
  return { holder, taken_at, expires_at };
}

/** How the backup runs stand, out of a backup state's member; null for one
 * that is absent or that this build cannot read, a state it does not know
 * among them: a state with no run status is still a state. */
function runsOf(value: unknown): BackupRuns | null {
  if (!isObject(value)) return null;
  const { state, last_success_at, last_failure_at, failure_detail } = value;
  if (
    typeof state !== "string" ||
    !RUNS_STATES.has(state) ||
    !isNumberOrNull(last_success_at) ||
    !isNumberOrNull(last_failure_at) ||
    typeof failure_detail !== "string"
  )
    return null;
  return {
    state: state as BackupRunsState,
    last_success_at,
    last_failure_at,
    failure_detail,
  };
}

function settingsOf(value: unknown): BackupSettings | null {
  if (!isObject(value)) return null;
  const { interval_seconds } = value;
  if (typeof interval_seconds !== "number" || !(interval_seconds > 0))
    return null;
  return { interval_seconds };
}

/** A backup state out of a route's answer; null for anything that is not
 * one. `destination` and `setup.state` are read strictly; `runs` and
 * `settings` are not, so a template may say more of them than this build
 * knows. */
export function parseBackupState(answer: unknown): BackupState | null {
  if (!isObject(answer)) return null;
  const {
    destination,
    setup,
    is_configured,
    is_verification_enabled,
    repository,
    credentials_digest,
  } = answer;
  const lease = leaseOf(answer.lease);
  if (
    typeof destination !== "string" ||
    !DESTINATION_KINDS.has(destination) ||
    !isObject(setup) ||
    typeof is_configured !== "boolean" ||
    typeof is_verification_enabled !== "boolean" ||
    typeof repository !== "string" ||
    typeof credentials_digest !== "string" ||
    lease === undefined
  )
    return null;
  const { state, detail, started_at, finished_at, retry_at } = setup;
  if (
    typeof state !== "string" ||
    !SETUP_STATES.has(state) ||
    typeof detail !== "string" ||
    !isNumberOrNull(started_at) ||
    !isNumberOrNull(finished_at) ||
    !isNumberOrNull(retry_at)
  )
    return null;
  return {
    destination: destination as BackupDestinationKind,
    setup: {
      state: state as BackupSetupState,
      detail,
      started_at,
      finished_at,
      retry_at,
    },
    is_configured,
    is_verification_enabled,
    repository,
    credentials_digest,
    lease,
    runs: runsOf(answer.runs),
    settings: settingsOf(answer.settings),
  };
}

/** Whether a workspace is one a client supplies storage to: its backups go
 * to Imbue Cloud, and it holds no storage credentials that work. */
export function isAwaitingImbueCloudStorage(state: BackupState): boolean {
  return (
    state.destination === "IMBUE_CLOUD" &&
    state.setup.state === "AWAITING_STORAGE"
  );
}

/** Why a call that is not the route's 2xx did not succeed. */
function unservedOf(call: WorkspaceRouteCall<object>): {
  readonly reach: BackupCallReach;
  readonly code: string;
  readonly detail: string;
} {
  if (call.isLoginLapsed)
    return { reach: "LOGIN_LAPSED", code: "", detail: call.failureDetail };
  if (call.reach === "SERVED")
    return call.refusal !== null
      ? {
          reach: "REFUSED",
          code: call.refusal.code,
          detail: call.refusal.detail,
        }
      : { reach: "FAILED", code: "", detail: UNREADABLE_ANSWER };
  return {
    reach: call.reach,
    code: "",
    detail:
      call.reach === "NOT_SERVED"
        ? "the workspace has no such route"
        : call.failureDetail,
  };
}

/** Read everything a client reads about the workspace's backups. */
export async function readBackupState(
  routes: WorkspaceRoutes,
  workspaceId: string,
): Promise<BackupStateRead> {
  const call = await routes.call(workspaceId, {
    operation: "backups.read",
    method: "GET",
    path: BACKUPS_PATH,
  });
  const state = parseBackupState(call.answer);
  if (call.reach === "SERVED" && state !== null)
    return { reach: "SERVED", state };
  const { reach, detail } = unservedOf(call);
  return { reach, detail };
}

function destinationBody(destination: BackupDestination): JsonObject {
  if (destination.kind === "IMBUE_CLOUD")
    return {
      destination: "IMBUE_CLOUD",
      ...(destination.storage === undefined
        ? {}
        : { imbue_cloud_storage: { ...destination.storage } }),
    };
  if (destination.kind === "OWN_STORAGE")
    return {
      destination: "OWN_STORAGE",
      ...(destination.storage === undefined
        ? {}
        : {
            own_storage: {
              repository: destination.storage.repository,
              backend_env: { ...destination.storage.backend_env },
            },
          }),
    };
  return { destination: "NONE" };
}

/** Name where the workspace's backups go. A repeat of the same request is
 * the same request: the workspace answers its state and changes nothing. */
export async function writeBackupDestination(
  routes: WorkspaceRoutes,
  workspaceId: string,
  destination: BackupDestination,
): Promise<BackupDestinationWrite> {
  const call = await routes.call(workspaceId, {
    operation: "backups.destination.write",
    method: "PUT",
    path: DESTINATION_PATH,
    body: destinationBody(destination),
  });
  const state = parseBackupState(call.answer);
  if (call.reach === "SERVED" && state !== null)
    return {
      outcome: "TAKEN",
      state,
      isSetupBegun: call.status === HTTP_ACCEPTED,
    };
  if (call.refusal?.code === BACKUP_OPERATION_RUNNING_CODE)
    return {
      outcome: "LEASE_HELD",
      lease: leaseOf(call.refusal.body.lease) ?? null,
      detail: call.refusal.detail,
    };
  const { reach, code, detail } = unservedOf(call);
  return { outcome: reach, code, detail };
}

export interface BackupStorageDeps {
  readonly routes: WorkspaceRoutes;
  /** The repositories of the workspace's account; null for a workspace
   * under no account, which has no Imbue Cloud backups. */
  readonly repositories: ConnectorBackupRepositories | null;
  /** The workspaces whose backup this platform is reading out of its
   * repository, which freeing room for another must leave alone. Absent on a
   * platform that reads none. */
  readonly backupsBeingRead?: () => Promise<ClientResult<readonly string[]>>;
  /** How the method waits while the backup lease is held. */
  readonly schedule?: Schedule;
}

/** What supplying storage came to.
 *
 * - SUPPLIED: the workspace took the storage, and sets itself up from here.
 * - NOT_AWAITING: the workspace holds storage that works, or its backups go
 *   elsewhere. The connector was asked for nothing, unless the backups were
 *   sent elsewhere while the supply ran.
 * - NO_ACCOUNT: the workspace is under no account this client is signed in to.
 * - NO_ROOM: the account's plan has no room, and no destroyed workspace's
 *   backup is left to delete.
 * - REQUEST_FAILED: a request the supply needed failed in another way: the
 *   connector's, the deletion of an older backup, or the client's own read
 *   of which account the workspace is under or of which backups are being
 *   read.
 * - LEASE_HELD: another backup operation outlasted the wait for it.
 * - WORKSPACE_FAILED: the workspace could not be read, or did not take the
 *   storage. */
export type BackupStorageSupply =
  | { readonly outcome: "SUPPLIED"; readonly state: BackupState }
  | { readonly outcome: "NOT_AWAITING"; readonly state: BackupState }
  | { readonly outcome: "NO_ACCOUNT" }
  | { readonly outcome: "NO_ROOM"; readonly detail: string }
  | {
      readonly outcome: "REQUEST_FAILED";
      readonly failure: Extract<ClientResult<never>, { ok: false }>;
    }
  | {
      readonly outcome: "LEASE_HELD";
      readonly lease: BackupLease | null;
      readonly detail: string;
    }
  | {
      readonly outcome: "WORKSPACE_FAILED";
      readonly reach: BackupCallReach;
      readonly detail: string;
    };

/** Supply storage to one workspace, as a platform carries it out under the
 * account the workspace is in. */
export type SupplyBackupStorage = (
  workspaceId: string,
) => Promise<BackupStorageSupply>;

/** `supply`, with a call made while one is under way for the same workspace
 * handed that one's answer: two at once would each end the other's token. */
export function oneSupplyAtATime(
  supply: SupplyBackupStorage,
): SupplyBackupStorage {
  const underWay = new Map<string, Promise<BackupStorageSupply>>();
  return (workspaceId) => {
    const running = underWay.get(workspaceId);
    if (running !== undefined) return running;
    const started = supply(workspaceId).finally(() =>
      underWay.delete(workspaceId),
    );
    underWay.set(workspaceId, started);
    return started;
  };
}

/** A backstop far above any plan's count of repositories, so that freeing
 * room and asking again always ends. */
const MAX_ROOM_FREEINGS = 100;

/** How often a held backup lease is looked at again. */
export const BACKUP_LEASE_POLL_INTERVAL_MS = 5_000;
/** How long a held backup lease is waited out. A lease lasts ten minutes from
 * its last renewal, so one whose holder died is free within this. */
export const BACKUP_LEASE_WAIT_MAX_MS = 660_000;

const NO_ROOM_DETAIL =
  "The account's plan has no room for this workspace's backups, and no destroyed workspace's backup is left to delete.";

const NO_BACKUPS_BEING_READ: ClientResult<readonly string[]> = {
  ok: true,
  status: 200,
  body: [],
};

/** The storage the connector issued, and whether room was freed for it,
 * which takes long enough for the workspace to have been told something
 * else meanwhile. */
interface IssuedStorage {
  readonly storage: ImbueCloudStorage;
  readonly isRoomFreed: boolean;
}

async function issueImbueCloudStorage(
  repositories: ConnectorBackupRepositories,
  backupsBeingRead: BackupStorageDeps["backupsBeingRead"],
  workspaceId: string,
): Promise<IssuedStorage | BackupStorageSupply> {
  for (let freeings = 0; freeings <= MAX_ROOM_FREEINGS; freeings += 1) {
    const created = await repositories.create(workspaceId);
    if (created.ok)
      return {
        storage: {
          repository_url: created.body.repository_url,
          rest_username: created.body.rest_username,
          rest_password: created.body.rest_password,
        },
        isRoomFreed: freeings > 0,
      };
    if (!isBackupRoomRefusal(created))
      return { outcome: "REQUEST_FAILED", failure: created };
    if (freeings === MAX_ROOM_FREEINGS) break;
    // Asked before each freeing, since a read can begin between two. A
    // platform that cannot say which backups are being read frees nothing:
    // a deletion would end a read it could not see.
    const beingRead = await (backupsBeingRead?.() ?? NO_BACKUPS_BEING_READ);
    if (!beingRead.ok) return { outcome: "REQUEST_FAILED", failure: beingRead };
    const freed = await repositories.freeRoom(new Set(beingRead.body));
    // A deletion that failed must not be tried over and over.
    if (!freed.ok) return { outcome: "REQUEST_FAILED", failure: freed };
    if (!freed.body.is_freed)
      return { outcome: "NO_ROOM", detail: NO_ROOM_DETAIL };
  }
  return {
    outcome: "NO_ROOM",
    detail: `The account's plan still had no room for this workspace's backups after ${MAX_ROOM_FREEINGS} older backups were deleted.`,
  };
}

/** Wait until nobody holds the workspace's backup lease, or the wait has
 * lasted as long as a lease whose holder died. A read that is not answered
 * is waited through: a restore stops the workspace's shell. Answers the
 * state the workspace last answered during the wait, or null when it
 * answered none. */
async function leaseWaitedOut(
  deps: BackupStorageDeps,
  workspaceId: string,
): Promise<BackupState | null> {
  const schedule = deps.schedule ?? browserSchedule;
  let lastAnswered: BackupState | null = null;
  for (
    let waited = 0;
    waited < BACKUP_LEASE_WAIT_MAX_MS;
    waited += BACKUP_LEASE_POLL_INTERVAL_MS
  ) {
    await new Promise<void>((resolve) =>
      schedule(resolve, BACKUP_LEASE_POLL_INTERVAL_MS),
    );
    const read = await readBackupState(deps.routes, workspaceId);
    if (read.reach !== "SERVED") continue;
    lastAnswered = read.state;
    if (read.state.lease === null) break;
  }
  return lastAnswered;
}

/** Whether the workspace's backups were sent somewhere other than Imbue
 * Cloud, or turned off, since the supply read them as awaiting its storage.
 * The supply's own write names Imbue Cloud, and would undo that choice. */
function isSentElsewhere(state: BackupState | null): state is BackupState {
  return state !== null && state.destination !== "IMBUE_CLOUD";
}

/** Supply Imbue Cloud storage to a workspace that awaits it.
 *
 * A repository has one token, and asking the connector for credentials again
 * ends the one the workspace holds. So the workspace's state is read first,
 * and the connector is asked only for a workspace that still awaits storage.
 * The workspace itself takes offered storage only when the store refuses
 * what it holds, which settles two clients that supply at the same moment.
 *
 * Freeing room and waiting out a lease each take minutes, in which the
 * workspace's backups may be sent elsewhere or turned off. The workspace is
 * looked at again after either, and is handed nothing then. */
export async function supplyBackupStorage(
  deps: BackupStorageDeps,
  workspaceId: string,
): Promise<BackupStorageSupply> {
  const read = await readBackupState(deps.routes, workspaceId);
  if (read.reach !== "SERVED")
    return {
      outcome: "WORKSPACE_FAILED",
      reach: read.reach,
      detail: read.detail,
    };
  if (!isAwaitingImbueCloudStorage(read.state))
    return { outcome: "NOT_AWAITING", state: read.state };
  if (deps.repositories === null) return { outcome: "NO_ACCOUNT" };
  const issued = await issueImbueCloudStorage(
    deps.repositories,
    deps.backupsBeingRead,
    workspaceId,
  );
  if ("outcome" in issued) return issued;
  if (issued.isRoomFreed) {
    const sinceFreed = await readBackupState(deps.routes, workspaceId);
    const state = sinceFreed.reach === "SERVED" ? sinceFreed.state : null;
    if (isSentElsewhere(state)) return { outcome: "NOT_AWAITING", state };
  }
  const destination: BackupDestination = {
    kind: "IMBUE_CLOUD",
    storage: issued.storage,
  };
  let written = await writeBackupDestination(
    deps.routes,
    workspaceId,
    destination,
  );
  if (written.outcome === "LEASE_HELD") {
    const state = await leaseWaitedOut(deps, workspaceId);
    if (isSentElsewhere(state)) return { outcome: "NOT_AWAITING", state };
    written = await writeBackupDestination(
      deps.routes,
      workspaceId,
      destination,
    );
  }
  if (written.outcome === "TAKEN")
    return { outcome: "SUPPLIED", state: written.state };
  if (written.outcome === "LEASE_HELD") return written;
  return {
    outcome: "WORKSPACE_FAILED",
    reach: written.outcome,
    detail: written.detail,
  };
}

const DONE: ClientResult<BackupChangeEnd> = {
  ok: true,
  status: 200,
  body: { outcome: "done" },
};

function failed(
  error: string,
  reason: string | null = null,
): ClientResult<BackupChangeEnd> {
  return { ok: true, status: 200, body: { outcome: "failed", error, reason } };
}

/** What each holder of the backup lease is doing, for a sentence. */
const LEASE_HOLDER_ACTIVITIES: Readonly<Record<string, string>> = {
  setup: "This workspace is setting up its backups.",
  restore: "A restore is running in this workspace.",
  "backup-service-update": "This workspace's backup software is being updated.",
  "store-migration":
    "This workspace's backups are being moved to new storage.",
};

/** What the holder of the backup lease is doing, in a sentence. */
export function backupLeaseSentence(lease: BackupLease | null): string {
  return (
    LEASE_HOLDER_ACTIVITIES[lease?.holder ?? ""] ??
    "Another backup task is running in this workspace."
  );
}

/** The refusal of a change made while another backup operation runs. */
function leaseHeldFailure<T>(
  lease: BackupLease | null,
  detail: string,
): ClientResult<T> {
  return refusalFailure(
    `${backupLeaseSentence(lease)} Wait for it to finish, then try again.`,
    BACKUP_OPERATION_RUNNING_CODE,
    detail,
  );
}

/** The failure of a change to the backups of a workspace that could not be
 * reached, for which nothing is queued. */
export function unreachedBackupChange<T>(detail: string): ClientResult<T> {
  return unreachedFailure(
    "Could not reach this workspace to change its backups.",
    BACKUP_WORKSPACE_UNREACHED_CODE,
    detail,
  );
}

/** Whether a request of the storage supply failed because the workspace's
 * account must sign in again before Imbue Cloud issues its storage: the
 * account holds no session here, or Imbue Cloud rejected the one it holds. */
export function isBackupStorageSignInNeeded(failure: RequestOutcome): boolean {
  const kind = connectorReadFailureKindOf(failure);
  return kind === "NOT_SIGNED_IN" || kind === "SESSION_REJECTED";
}

/** A failed request of the storage supply as the failure of the change that
 * needed the storage, named by what the user can do about it. A request
 * nothing answered, and a refusal of the window's own login, stay as they
 * are: a page already words both. */
function storageRequestFailure<T>(
  failure: Extract<ClientResult<never>, { ok: false }>,
): ClientResult<T> {
  const isWindowLoginRefused =
    failure.answeredBy !== "upstream" && failure.status === 401;
  if (failure.status === 0 || isWindowLoginRefused) return failure;
  const said = connectorFailureOf(failure).message;
  const detail =
    said === ""
      ? `HTTP ${failure.status}`
      : `HTTP ${failure.status}: ${said}`;
  return isBackupStorageSignInNeeded(failure)
    ? refusalFailure(
        "Backups to Imbue Cloud need the workspace's account to sign in again.",
        BACKUP_STORAGE_SIGN_IN_NEEDED_CODE,
        detail,
      )
    : unreachedFailure(
        "Could not get this workspace's backup storage from Imbue Cloud.",
        BACKUP_STORAGE_REQUEST_FAILED_CODE,
        detail,
      );
}

/** How a destination the workspace did not take ends a change. */
function untakenChange(
  routes: WorkspaceRoutes,
  written: Exclude<BackupDestinationWrite, { outcome: "TAKEN" }>,
  failureReason: string | null,
): ClientResult<BackupChangeEnd> {
  if (written.outcome === "LEASE_HELD")
    return leaseHeldFailure(written.lease, written.detail);
  if (written.outcome === "NEWER_WORKSPACE")
    return newerWorkspaceFailure(routes.gettingCurrent);
  if (written.outcome === "NOT_REACHED")
    return unreachedBackupChange(written.detail);
  if (written.outcome === "LOGIN_LAPSED") return loginLapsedFailure();
  if (written.outcome === "REFUSED")
    return failed(
      `The workspace refused the change to its backups: ${written.detail}`,
      failureReason,
    );
  return failed(
    `The workspace failed the change to its backups: ${written.detail}`,
    failureReason,
  );
}

/** Turn the workspace's backups on, at Imbue Cloud. The destination is named
 * with no storage, so a workspace that kept credentials for it uses them and
 * nobody asks the connector; one that kept none is supplied. One that nobody
 * can supply, being under no account, is named the destination it had again:
 * it would otherwise go on backing up there while it reads as awaiting. */
export async function turnBackupsOn(
  routes: WorkspaceRoutes,
  supply: SupplyBackupStorage,
  workspaceId: string,
): Promise<ClientResult<BackupChangeEnd>> {
  const before = await readBackupState(routes, workspaceId);
  if (before.reach === "LOGIN_LAPSED") return loginLapsedFailure();
  const written = await writeBackupDestination(routes, workspaceId, {
    kind: "IMBUE_CLOUD",
  });
  if (written.outcome !== "TAKEN") return untakenChange(routes, written, null);
  if (!isAwaitingImbueCloudStorage(written.state)) return DONE;
  const supplied = await supply(workspaceId);
  switch (supplied.outcome) {
    case "SUPPLIED":
    case "NOT_AWAITING":
      return DONE;
    case "NO_ACCOUNT":
      if (
        before.reach === "SERVED" &&
        before.state.destination !== "IMBUE_CLOUD"
      )
        await writeBackupDestination(routes, workspaceId, {
          kind: before.state.destination,
        });
      return refusalFailure(
        "Backups to Imbue Cloud need a signed-in account.",
        "BACKUP_ACCOUNT_MISSING",
      );
    case "NO_ROOM":
      return failed(supplied.detail, STORAGE_QUOTA_EXCEEDED_REASON);
    case "REQUEST_FAILED":
      return storageRequestFailure(supplied.failure);
    case "LEASE_HELD":
      return leaseHeldFailure(supplied.lease, supplied.detail);
    case "WORKSPACE_FAILED":
      if (supplied.reach === "NEWER_WORKSPACE")
        return newerWorkspaceFailure(routes.gettingCurrent);
      if (supplied.reach === "NOT_REACHED")
        return unreachedBackupChange(supplied.detail);
      if (supplied.reach === "LOGIN_LAPSED") return loginLapsedFailure();
      return failed(
        `Could not hand this workspace its backup storage: ${supplied.detail}`,
      );
  }
}

/** Turn the workspace's backups off. The workspace moves its credentials
 * aside and keeps them, for the day backups go there again. */
export async function turnBackupsOff(
  routes: WorkspaceRoutes,
  workspaceId: string,
): Promise<ClientResult<BackupChangeEnd>> {
  const written = await writeBackupDestination(routes, workspaceId, {
    kind: "NONE",
  });
  return written.outcome === "TAKEN"
    ? DONE
    : untakenChange(routes, written, "DISABLE_FAILED");
}

/** Turn the workspace's backups on, or move where they go, as a storage form
 * names it: Imbue Cloud's storage, or storage of the user's own. */
export function changeBackupStorage(
  routes: WorkspaceRoutes,
  supplyStorage: SupplyBackupStorage,
  workspaceId: string,
  choice: BackupStorageChoice,
): Promise<ClientResult<BackupChangeEnd>> {
  if (choice.backup_provider === "IMBUE_CLOUD")
    return turnBackupsOn(routes, supplyStorage, workspaceId);
  if (choice.backup_provider === "API_KEY")
    return useOwnBackupStorage(routes, workspaceId, choice.api_key_env);
  return Promise.resolve({
    ok: false,
    status: 400,
    body: {
      error: "Pick a real backup provider (imbue_cloud or api_key)",
      code: "BACKUP_CHOICE_INVALID",
    },
  });
}

/** Send the workspace's backups to storage of the user's own, named by the
 * `KEY=value` block they typed: the repository and what its storage needs,
 * and no password, which the workspace makes itself. The workspace keeps
 * backing up where it did until the new destination is installed. */
export async function useOwnBackupStorage(
  routes: WorkspaceRoutes,
  workspaceId: string,
  typedEnvText: string,
): Promise<ClientResult<BackupChangeEnd>> {
  const typed = parseResticEnv(typedEnvText);
  if (typed.has("RESTIC_PASSWORD"))
    return refusalFailure(
      "Leave the password out -- Imbue Studio gives each workspace its own. " +
        "Provide only the backup location and the keys it needs.",
      "RESTIC_PASSWORD_SET",
    );
  const repository = typed.get("RESTIC_REPOSITORY") ?? "";
  if (repository === "")
    return refusalFailure(
      "Storage of your own needs RESTIC_REPOSITORY among its settings.",
      "BACKUP_CHOICE_INVALID",
    );
  typed.delete("RESTIC_REPOSITORY");
  const written = await writeBackupDestination(routes, workspaceId, {
    kind: "OWN_STORAGE",
    storage: { repository, backend_env: Object.fromEntries(typed) },
  });
  if (written.outcome === "TAKEN") return DONE;
  // What the workspace refuses here is what the user typed, which only they
  // can correct. Its refusal quotes no value of the storage.
  if (
    written.outcome === "REFUSED" &&
    written.code === INVALID_DESTINATION_CODE
  )
    return refusalFailure(
      "The workspace cannot use this storage as it is described.",
      BACKUP_DESTINATION_INVALID_CODE,
      written.detail,
    );
  return untakenChange(routes, written, null);
}

export interface BackupVerification {
  readonly is_enabled: boolean;
}

/** The status a route's unreadable answer is reported with. */
const UNREADABLE_ANSWER_STATUS = 502;

/** Turn the checking of the workspace's backups on or off, and answer the
 * value the workspace now holds. A workspace that could not take it is a
 * failure with the route's status and what it said. */
export async function writeBackupVerification(
  routes: WorkspaceRoutes,
  workspaceId: string,
  isEnabled: boolean,
): Promise<ClientResult<BackupVerification>> {
  const call = await routes.call<{ is_enabled?: unknown }>(workspaceId, {
    operation: "backups.verification.write",
    method: "PUT",
    path: VERIFICATION_PATH,
    body: { is_enabled: isEnabled },
  });
  if (call.reach === "SERVED" && typeof call.answer?.is_enabled === "boolean")
    return {
      ok: true,
      status: 200,
      body: { is_enabled: call.answer.is_enabled },
    };
  if (call.reach === "NEWER_WORKSPACE")
    return newerWorkspaceFailure(routes.gettingCurrent);
  if (call.isLoginLapsed) return loginLapsedFailure();
  // An answer of the route's own that says nothing a client can read is the
  // workspace failing what it was asked: its 2xx must not read as done.
  const status =
    call.status !== null && call.status < 400
      ? UNREADABLE_ANSWER_STATUS
      : (call.status ?? 0);
  return {
    ok: false,
    status,
    body: {
      error: "The workspace could not take the verification setting.",
      detail: unservedOf(call).detail,
    },
    answeredBy: call.status === null ? "nobody" : "upstream",
  };
}

/** A call the workspace did not answer with what was asked for, as the
 * failure a page reads: the workspace's own refusal under its code, and
 * `sentence` for a workspace that could not be asked or answered something
 * unreadable. */
function unansweredCall<T>(
  routes: WorkspaceRoutes,
  call: WorkspaceRouteCall<object>,
  sentence: string,
): ClientResult<T> {
  if (call.reach === "NEWER_WORKSPACE")
    return newerWorkspaceFailure(routes.gettingCurrent);
  const { reach, code, detail } = unservedOf(call);
  if (reach === "LOGIN_LAPSED") return loginLapsedFailure();
  if (reach === "REFUSED") return refusalFailure(sentence, code, detail);
  return unreachedFailure(sentence, BACKUP_WORKSPACE_UNREACHED_CODE, detail);
}

/** Ask the workspace for a backup now, and answer its state. The workspace
 * does not wait for the backup: how it ended is read from `runs` later. */
export async function startBackupRun(
  routes: WorkspaceRoutes,
  workspaceId: string,
): Promise<ClientResult<BackupState>> {
  const call = await routes.call(workspaceId, {
    operation: "backups.run.start",
    method: "POST",
    path: RUNS_PATH,
  });
  const state = parseBackupState(call.answer);
  if (call.reach === "SERVED" && state !== null)
    return { ok: true, status: 202, body: state };
  return unansweredCall(
    routes,
    call,
    "Could not start a backup of this workspace.",
  );
}

/** Set how often the workspace takes a backup, and answer its state. */
export async function writeBackupSettings(
  routes: WorkspaceRoutes,
  workspaceId: string,
  settings: BackupSettings,
): Promise<ClientResult<BackupState>> {
  const call = await routes.call(workspaceId, {
    operation: "backups.settings.write",
    method: "PUT",
    path: SETTINGS_PATH,
    body: { interval_seconds: settings.interval_seconds },
  });
  const state = parseBackupState(call.answer);
  if (call.reach === "SERVED" && state !== null)
    return { ok: true, status: 200, body: state };
  return unansweredCall(
    routes,
    call,
    "Could not change how often this workspace backs up.",
  );
}

function snapshotEntryOf(value: unknown): BackupSnapshotEntry | null {
  if (!isObject(value)) return null;
  const { snapshot_id, time, tags, total_size_bytes } = value;
  if (typeof snapshot_id !== "string" || typeof time !== "string") return null;
  return {
    snapshot_id,
    time,
    tags: Array.isArray(tags)
      ? tags.filter((tag): tag is string => typeof tag === "string")
      : [],
    total_size_bytes:
      typeof total_size_bytes === "number" ? total_size_bytes : null,
  };
}

/** The backups at the destination the workspace uses, newest first. */
export async function readBackupSnapshots(
  routes: WorkspaceRoutes,
  workspaceId: string,
): Promise<ClientResult<readonly BackupSnapshotEntry[]>> {
  const call = await routes.call<{ snapshots?: unknown }>(workspaceId, {
    operation: "backups.snapshots.read",
    method: "GET",
    path: SNAPSHOTS_PATH,
  });
  const listed = call.answer?.snapshots;
  if (call.reach === "SERVED" && Array.isArray(listed))
    return {
      ok: true,
      status: 200,
      body: listed.flatMap((entry) => {
        const snapshot = snapshotEntryOf(entry);
        return snapshot === null ? [] : [snapshot];
      }),
    };
  return unansweredCall(
    routes,
    call,
    "Could not list this workspace's backups.",
  );
}

/** Have the workspace reserve a download of one backup. What it answers
 * names where the download is fetched, which is a navigation and not a
 * request of this method's. */
export async function startBackupExport(
  routes: WorkspaceRoutes,
  workspaceId: string,
  snapshotId: string,
): Promise<ClientResult<BackupExport>> {
  const call = await routes.call<{
    export_id?: unknown;
    path?: unknown;
    total_size_bytes?: unknown;
  }>(workspaceId, {
    operation: "backups.export.start",
    method: "POST",
    path: EXPORT_PATH,
    body: { snapshot_id: snapshotId },
  });
  const answer = call.answer;
  if (
    call.reach === "SERVED" &&
    answer !== null &&
    typeof answer.export_id === "string" &&
    typeof answer.path === "string" &&
    answer.path.startsWith("/")
  )
    return {
      ok: true,
      status: 201,
      body: {
        export_id: answer.export_id,
        path: answer.path,
        total_size_bytes:
          typeof answer.total_size_bytes === "number"
            ? answer.total_size_bytes
            : null,
      },
    };
  return unansweredCall(
    routes,
    call,
    "Could not prepare a download of this backup.",
  );
}

/** What brings a workspace's record up to date with the backup credentials
 * the workspace uses, as an action on the record's encrypted part; null
 * when nothing is to be written. */
export type BackupCredentialsMirror =
  | {
      readonly action: "SET_BACKUP_CREDENTIALS";
      /** The whole text of the workspace's `restic.env`. */
      readonly restic_env: string;
    }
  | { readonly action: "ARCHIVE_BACKUP_CREDENTIALS" }
  | null;

/** The digest a workspace's backup state answers of the credentials it
 * uses, taken of `envText`: its SHA-256, in hex. "" for no credentials. */
export async function backupCredentialsDigest(
  envText: string | null,
): Promise<string> {
  if (envText === null || envText === "") return "";
  const digest = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(envText),
  );
  return [...new Uint8Array(digest)]
    .map((byte) => byte.toString(16).padStart(2, "0"))
    .join("");
}

/** What to write into a workspace's record so that it mirrors the backup
 * credentials the workspace uses. `credentialsDigest` is the digest the
 * workspace's backup state answered, and `recordDigest` the same digest of
 * the credentials the record holds ("" when it holds none).
 *
 * The credentials are read only when the two differ, and only the owner is
 * answered them. A workspace that does not answer changes nothing in its
 * record: credentials flow from the workspace to the record, never back. */
export async function backupCredentialsToMirror(
  routes: WorkspaceRoutes,
  workspaceId: string,
  credentialsDigest: string,
  recordDigest: string,
): Promise<BackupCredentialsMirror> {
  if (credentialsDigest === recordDigest) return null;
  if (credentialsDigest === "") return { action: "ARCHIVE_BACKUP_CREDENTIALS" };
  const call = await routes.call<{ env_text?: unknown }>(workspaceId, {
    operation: "backups.credentials.read",
    method: "GET",
    path: CREDENTIALS_PATH,
  });
  const envText = call.answer?.env_text;
  // Credentials that went out of use since the state was read are archived
  // at the next read of it, which answers no digest.
  if (typeof envText !== "string" || envText === "") return null;
  if ((await backupCredentialsDigest(envText)) === recordDigest) return null;
  return { action: "SET_BACKUP_CREDENTIALS", restic_env: envText };
}
