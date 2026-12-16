// Model for a workspace's Permissions in Settings: what the workspace's
// machine holds, drawn as the pane's toggle tree, plus the single writes that
// change it.
//
// The pane is drawn from the machine's snapshot and catalog, joined with what
// this computer knows (`src/machine/permissionsView.ts`). A write is one of
// the owner's operations: it answers the snapshot it left, which is adopted,
// so the pane renders what was actually stored rather than an optimistic
// guess, and reads nothing again. A write that goes by the desktop's own path
// may answer no snapshot, and the snapshot is then read again.
//
// The grants for this computer's own features and for the Studio API are this
// computer's to keep for a machine that leaves them to each computer
// (`computer.deviceGrants`): Local files, Other workspaces and This computer
// are then drawn from this computer's list, and a write of one answers that
// list. For any other machine they are part of its snapshot.
//
// Every operation reaches the workspace's own machine before it answers, so
// both the read and a write are as slow as the network to it. Nothing here is
// optimistic: `isWriting` locks the whole pane for the duration, so what is
// on screen is always something the machine has confirmed.
//
// Loading is separate from WorkspaceOptionsModel's: an unreachable machine
// must not take Sharing or the workspace's own settings down with it.
//
// Add connection has two writes, because a service has two ways of being
// connected: a browser sign-in on this computer, and this pane's own
// credential form. The form is the only way for the services latchkey cannot
// sign in to and on a client that has no browser to sign in with, and the
// other way, behind the arrow beside the row's button, for a service that
// signs in and takes a token as well. Both end the same way, on the
// connection they produced. GitHub has a second sign-in behind that arrow,
// through the Imbue Studio GitHub app: the sign-in's write, asked to
// authorize the app.
//
// A change that takes access away (a permission turned off, a revocation, an
// account signed out) may end with the machine not reached on a path the
// workspace's own container carries, and can drop. The access is then in
// doubt, so the pane offers what does not depend on the container: stopping
// the workspace.

import m from "mithril";
import type { ErrorRemedy, UiFolderSyncCensus } from "../generated/ui";
import { WILDCARD_PERMISSION_NAME } from "../machine/catalogReading";
import { GITHUB_APP_SIGN_IN_METHOD, GITHUB_SERVICE_NAME } from "../machine/githubApp";
import {
  connectActionFor,
  hasCredentialAlternative,
  isCredentialFormComplete,
  typedCredentialValues,
} from "../machine/credentialsForm";
import {
  buildPermissionsView,
  sharedPathsOf,
  withComputerGrants,
} from "../machine/permissionsView";
import { NO_COMPUTER, folderSyncRowsOf } from "../machine/thisComputer";
import type { ThisComputer } from "../machine/thisComputer";
import { permissionsLeftWithout } from "../machine/wildcardPermission";
import type {
  FileSharingAccess,
  FolderSyncConflict,
  FolderSyncRow,
  FolderSyncState,
  PathSync,
  PermissionConnection,
  SharedPath,
  WorkspacePermissionsView,
} from "../machine/views";
import {
  CANCEL_SIGN_IN,
  LOAD_PERMISSIONS,
  SAVE_CHANGE,
  SET_OWN_PERMISSION,
  SHARE_PATH,
  STOP_SHARING_PATH,
  STOP_WORKSPACE_FAILED,
  WITHDRAW_ROUTE_AGREEMENT,
  accountNameMissingSentence,
  disconnectAction,
  gatewayNotRunningNotice,
  isChangeUnconfirmedCode,
  latchkeyDetailOf,
  machineFailure,
  revokeAllAction,
  signInAction,
  storeCredentialsAction,
  takingAwayAction,
} from "../machine/wording";
import type {
  FailedAction,
  MachineFailure,
  MachineNotice,
} from "../machine/wording";
import { askComputer } from "../platform/adapter";
import type { PlatformAdapter } from "../platform/adapter";
import type { ComputerDeviceGrants } from "../platform/computer/deviceGrants";
import type { ComputerFolderSyncs } from "../platform/computer/folderSyncs";
import { getPlatform } from "../platform/current";
import { operationEnd } from "../platform/lifecycle/operation";
import type { MachineClient } from "../platform/machine/client";
import { AGENT_LISTENER_NOT_SERVING } from "../platform/machine/doorway";
import type { DoorwayStatus } from "../platform/machine/doorway";
import type {
  DeviceGrantsAnswer,
  DeviceGrantsWriteAnswer,
  MachineCatalog,
  MachineSnapshot,
  MaybeSnapshotAnswer,
  OperationName,
  PermissionRequest,
  PolicyRouteBody,
  SignInMethod,
  SnapshotAnswer,
  SnapshotOwnPermission,
} from "../platform/machine/operations";
import { refusalCodeOf } from "../platform/machine/sender";
import type { ClientResult } from "../platform/result";
import type {
  RequestOutcome,
  RequestResult,
  ResponseBody,
  UserFacingError,
} from "./errors";
import {
  errorFromSentenceResponse,
  reasonFromBody,
  refusalDetailFromBody,
  remedyFromBody,
  responseDetails,
} from "./errors";
import type { ErrorDialogQueue } from "./errorDialog";
import { errorDialogs } from "./errorDialog";
import { AccountConnectorsModel } from "./accountConnectors";
import { ClientPermissionsModel } from "./clientPermissions";
import {
  readComputerGrants,
  readFolderSyncs,
  readMachineState,
  readMachineStateAfresh,
  readThisComputer,
  withCatalog,
} from "./machineState";
import type { MachineState } from "./machineState";
import { forgetWarmedRequestDetails } from "./requestDetailPrefetch";
import {
  forgetWarmedPermissionsOverview,
  readWarmedPermissionsOverview,
} from "./permissionsPrefetch";

export { connectActionFor, hasCredentialAlternative, isCredentialFormComplete };
export type { ConnectAction } from "../machine/credentialsForm";

export type PermissionsLoadStatus =
  "idle" | "loading" | "load_failed" | "ready";

/** A background re-read that failed: the pane on screen is the last one that
 * loaded, and may no longer be what the workspace holds. */
const STALE_REFRESH_SENTENCE =
  "These permissions may be out of date -- Imbue Studio couldn't refresh them.";

export interface PermissionsModelOptions {
  platform?: PlatformAdapter;
  redraw?: () => void;
  /** Where a failed connection attempt's dialog is raised. */
  errorDialogs?: Pick<ErrorDialogQueue, "show">;
  /** The display name of one of the user's workspaces, which a grant that
   * names another workspace is shown by; null for one the app does not know. */
  workspaceNameOf?: (workspaceId: string) => string | null;
  /** What computes the pane's view from what was read; `buildPermissionsView`
   * unless a test of the pane hands the view it wants drawn. */
  present?: PermissionsPresenter;
  /** Asks the user to go ahead; `window.confirm` unless a test answers. */
  confirm?: (message: string) => boolean;
  /** The window's account, whose documents keep the workspace's client
   * permissions where the platform keeps them in the account. */
  accountId?: () => string;
}

export function folderSyncMirrorWarning(
  access: FileSharingAccess,
  isLocalDeletionBlocked = false,
): string {
  if (access !== "WRITE" || isLocalDeletionBlocked) {
    return "This is a mirror, not a backup: a file deleted on your computer is deleted from the workspace's copy too.";
  }
  return "This is a mirror, not a backup: a file deleted on either side is deleted on both.";
}

export type PermissionsPresenter = typeof buildPermissionsView;

export const WAITING_SECTION = "waiting";
export const ADD_CONNECTION_SECTION = "add-connection";
export const LOCAL_FILES_SECTION = "local-files";
export const OTHER_MACHINES_SECTION = "other-machines";
export const THIS_COMPUTER_SECTION = "this-computer";
export const CLIENT_PERMISSIONS_SECTION = "client-permissions";
export const ACCOUNT_CONNECTORS_SECTION = "account-connectors";

const FIXED_SECTIONS: readonly string[] = [
  WAITING_SECTION,
  ADD_CONNECTION_SECTION,
  LOCAL_FILES_SECTION,
  OTHER_MACHINES_SECTION,
  THIS_COMPUTER_SECTION,
  CLIENT_PERMISSIONS_SECTION,
  ACCOUNT_CONNECTORS_SECTION,
];

/** Left-nav key for a connection. Keyed by (service, account) rather than by
 * position so a ?section deep link survives a connection being added or
 * revoked out from under it. */
export function connectionSectionId(connection: PermissionConnection): string {
  return `conn:${connection.service_name}:${connection.account}`;
}

/** The section to render: the requested one when it still exists, else the
 * first connection (or Add connection when there are none). */
export function resolvePermissionsSection(
  data: WorkspacePermissionsView | null,
  requested: string | null,
): string {
  const hasWaiting = (data?.waiting_requests ?? []).length > 0;
  // Waiting on you is only a place while something is waiting: answering the
  // last one has to leave, not sit on an empty list.
  if (requested === WAITING_SECTION && hasWaiting) return requested;
  if (
    requested !== null &&
    requested !== WAITING_SECTION &&
    FIXED_SECTIONS.includes(requested)
  ) {
    return requested;
  }
  const connectionIds = (data?.connections ?? []).map(connectionSectionId);
  if (requested !== null && connectionIds.includes(requested)) return requested;
  // Nothing asked for in particular: lead with what is asking for an answer.
  // Everything else in this pane is what past answers built, and none of it is
  // waiting on the reader the way a pending request is.
  if (hasWaiting) return WAITING_SECTION;
  return connectionIds[0] ?? ADD_CONNECTION_SECTION;
}

/** Busy-set identity of one control: at most one write per row is in flight.
 * NUL joins the parts so no combination of names can alias another key. */
export function connectorToggleRowKey(
  scope: string,
  account: string,
  permission: string,
): string {
  return ["connector", scope, account, permission].join("\u0000");
}

export function selfToggleRowKey(permission: string): string {
  return ["self", permission].join("\u0000");
}

/** Keyed by service alone: the route is one value per service, drawn in every
 * account panel of it. */
export function desktopEgressRowKey(serviceName: string): string {
  return ["desktop-egress", serviceName].join("\u0000");
}

export function revokeAllRowKey(serviceName: string, account: string): string {
  return ["revoke-all", serviceName, account].join("\u0000");
}

/** Distinct from revokeAllRowKey on purpose: a revoke-all in flight must not
 * gray out Disconnect, since the two are different actions on different scopes. */
export function disconnectRowKey(serviceName: string, account: string): string {
  return ["disconnect", serviceName, account].join("\u0000");
}

export function connectServiceRowKey(serviceName: string): string {
  return ["connect", serviceName].join("\u0000");
}

/** Distinct from connectServiceRowKey: a service that takes both shows its
 * sign-in beside its credential form, and only the one that is running says
 * so. */
export function connectCredentialsRowKey(serviceName: string): string {
  return ["connect-credentials", serviceName].join("\u0000");
}

/** Busy keys for the controls on one shared path's row. Distinct from each
 * other so a write on one never grays out the others. */
export function folderSyncToggleRowKey(path: string): string {
  return ["folder-sync-toggle", path].join("\u0000");
}

export function pathAccessRowKey(path: string): string {
  return ["path-access", path].join("\u0000");
}

export function pathRemoveRowKey(path: string): string {
  return ["path-remove", path].join("\u0000");
}

export function folderSyncDiscardCopyRowKey(path: string): string {
  return ["folder-sync-discard-copy", path].join("\u0000");
}

export function folderSyncRetryRowKey(path: string): string {
  return ["folder-sync-retry", path].join("\u0000");
}

/** Busy key for adding a path. Not keyed by path, unlike every other write
 * here: there is no row yet to show the spinner on, so the buttons at the foot
 * of the list wear it. */
export const ADD_SHARED_PATH_ROW_KEY = "add-shared-path";

const BYTE_UNITS = ["B", "KB", "MB", "GB", "TB"] as const;

/** A byte count for a person to read, in the units unison measured it in.
 *
 * Powers of 1024 under decimal names, matching what a file manager shows and
 * what `mngr pair` reports; one decimal place above bytes, because a transfer
 * that reads "1.4 GB" is more use than one that reads "1 GB". */
export function formatByteSize(byteCount: number): string {
  let size = byteCount;
  for (const unit of BYTE_UNITS) {
    if (Math.abs(size) < 1024 || unit === BYTE_UNITS[BYTE_UNITS.length - 1]) {
      return unit === "B"
        ? `${Math.round(size)} ${unit}`
        : `${size.toFixed(1)} ${unit}`;
    }
    size /= 1024;
  }
  return `${byteCount} B`;
}

/** How far through the transfer running now, when unison said. Empty when it
 * said nothing, which is every state except a transfer in flight. */
export function syncProgressLabel(sync: PathSync | null | undefined): string {
  if (!sync || sync.state !== "SYNCING" || !sync.bytes_total) return "";
  return `${formatByteSize(sync.bytes_done ?? 0)} of ${formatByteSize(sync.bytes_total)}`;
}

/** Whether the machine is still holding a copy of a folder whose sync is off.
 * The one state that offers to delete it -- a running sync's files are in use,
 * and a discarded copy is already gone. */
export function hasInactiveCopy(row: SharedPath): boolean {
  return row.sync?.activity === "INACTIVE";
}

/** Whether the machine is holding a copy of this folder at all, kept up to
 * date or not. What decides whether removing the shared path takes files with
 * it or only revokes a grant, which is a difference the button has to name. */
export function hasCopyOnMachine(row: SharedPath): boolean {
  const activity = row.sync?.activity;
  return activity === "ACTIVE" || activity === "INACTIVE";
}

/** What the agent may do with a shared path. WRITE is a superset of READ, so
 * there are two states, not three -- latchkey has no write-without-read. */
const FILE_SHARING_ACCESS_LABELS: Record<FileSharingAccess, string> = {
  READ: "Read only",
  WRITE: "Read and write",
};

export function fileSharingAccessLabel(access: FileSharingAccess): string {
  return FILE_SHARING_ACCESS_LABELS[access];
}

export const FILE_SHARING_ACCESSES = Object.keys(
  FILE_SHARING_ACCESS_LABELS,
) as FileSharingAccess[];

const FOLDER_SYNC_CONFLICT_LABELS: Record<FolderSyncConflict, string> = {
  NEWER: "Whichever was changed more recently",
  THIS_COMPUTER: "The change from your computer",
  WORKSPACE: "The change from this workspace",
};

const FOLDER_SYNC_STATE_LABELS: Record<FolderSyncState, string> = {
  STARTING: "Starting",
  RESTARTING: "Restarting",
  SYNCING: "Syncing",
  SYNCED: "Synced",
  RECONNECTING: "Reconnecting",
  DEACTIVATING: "Stopping",
  DISCARDING: "Removing",
  STOPPED: "Stopped",
  UNKNOWN: "Not running",
  FAILED: "Failed",
};

export function folderSyncConflictLabel(conflict: FolderSyncConflict): string {
  return FOLDER_SYNC_CONFLICT_LABELS[conflict];
}

export function folderSyncStateLabel(state: FolderSyncState): string {
  return FOLDER_SYNC_STATE_LABELS[state];
}

/** Every direction and conflict value, in the order the controls offer them.
 * Derived from the label maps so a value added to the wire contract cannot be
 * silently left out of the controls. */
export const FOLDER_SYNC_CONFLICTS = Object.keys(
  FOLDER_SYNC_CONFLICT_LABELS,
) as FolderSyncConflict[];

/** Whether a refused retry says the app holds no sync for the folder any more. */
function isSyncRecordMissing(body: ResponseBody): boolean {
  return reasonFromBody(body) === "NO_SYNC_RECORD";
}

/** Whether a row's switch reads as on.
 *
 * The destination the user chose, not how far the app has got towards it: a
 * click flips this at once and the status beside it says the rest (Starting,
 * Deactivating, ...). A sync that failed on its own is the exception -- the
 * user still wants it, so the switch stays on and the reason sits beside it. */
export function isPathSyncOn(row: SharedPath): boolean {
  return row.sync?.activity === "ACTIVE";
}

/** Whether a row is still going to change on its own, so the pane must keep
 * re-reading it. Liveness, not intent: a sync the user still wants but that
 * failed on its own has nothing left to report, and polling it forever would
 * cost a request every couple of seconds for no news. */
export function isPathSyncLive(row: SharedPath): boolean {
  const state = row.sync?.state;
  return (
    state === "STARTING" ||
    state === "RESTARTING" ||
    state === "SYNCING" ||
    state === "SYNCED" ||
    state === "RECONNECTING" ||
    state === "DEACTIVATING" ||
    state === "DISCARDING"
  );
}

/** The code of a browser sign-in the user ended. */
const SIGN_IN_CANCELLED_CODE = "SIGN_IN_CANCELLED";
/** The code of typed credentials that were stored and then did not work. */
const CREDENTIALS_UNUSABLE_CODE = "CREDENTIALS_UNUSABLE";

/** The view of a pane whose machine could not be read: nothing but the
 * notice saying why, so an empty tree never reads as "nothing is granted". */
function unavailableView(
  error: UserFacingError,
  remedy: ErrorRemedy | null,
): WorkspacePermissionsView {
  return {
    connections: [],
    available_connections: [],
    shared_paths: [],
    workspace_toggles: [],
    remote_execution_toggles: [],
    is_remote_execution_enabled: false,
    desktops: [],
    waiting_requests: [],
    permissions_unavailable: true,
    unavailable_notice: {
      message: error.message,
      detail: error.details,
      remedy,
    },
    can_share_files: false,
    is_sync_supported: false,
    // No connection is drawn from this view, so nothing reads it; the shared
    // reading is the one that overstates what a sign-out would reach.
    is_credential_store_shared: true,
  };
}

/** The role a doorway names itself by on the user's own computer. */
const DESKTOP_DOORWAY_ROLE = "desktop";
/** What the status of a machine that runs no doorway is refused with. */
const NO_DOORWAY_CODE = "NO_DOORWAY";
/** The operation a machine names once it leaves each computer its own grants. */
const POLICY_ROUTE_OPERATION: OperationName = "policy.route";
/** What a stop is refused with for a workspace the client has no machine to stop for. */
const HTTP_NOT_FOUND = 404;

/** What a write answers that the pane adopts: the machine's snapshot, this
 * computer's own grants, or neither. */
type AdoptedAnswer = MaybeSnapshotAnswer &
  Partial<Pick<DeviceGrantsWriteAnswer, "own_permissions">>;

/** What the pane says of the gateway of the user's own computer, from the
 * status of the doorway that answers for the workspace: a notice when that
 * doorway is such a computer's and serves no agent, and nothing of any other
 * machine's. `isThisComputer` is whether the pane is drawn on that computer. */
function gatewayNoticeFrom(
  status: ClientResult<DoorwayStatus>,
  isThisComputer: boolean,
): MachineNotice | null {
  if (!status.ok || status.body.role !== DESKTOP_DOORWAY_ROLE) return null;
  const listener = status.body.agent_listener;
  return listener.state === AGENT_LISTENER_NOT_SERVING
    ? gatewayNotRunningNotice(listener.reason, isThisComputer)
    : null;
}

/** Load + write state for one workspace's permission toggles. */
export class PermissionsModel {
  readonly agentId: string;
  status: PermissionsLoadStatus = "idle";
  /** What the pane draws, computed from what was last read of the machine and
   * of this computer. */
  data: WorkspacePermissionsView | null = null;
  /** Why the pane could not be read at all; set while `status` is
   * "load_failed". */
  loadError: UserFacingError | null = null;
  /** Why the last write was refused, shown above the pane. */
  writeError: UserFacingError | null = null;
  /** The button that refusal asks for, when the app can run its fix. */
  writeErrorRemedy: ErrorRemedy | null = null;
  /** That refusal's own reason, for passing on to the agent the remedy asks;
   * "" when it gave none. */
  writeErrorReason = "";
  /** Whether the pane offers to stop the workspace: a change that takes
   * access away was not confirmed by the machine, and the path it took is one
   * the workspace's own container carries. Stopping goes around the container. */
  isStopOffered = false;
  /** Whether a stop the pane offered is under way. */
  isStopping = false;
  /** Set when a re-read the user did not ask for failed: the pane on screen is
   * the last one that loaded, and says so. */
  refreshError: UserFacingError | null = null;
  /** Set when this computer's gateway serves no agent of the workspace. The
   * pane still draws beside it: reading and changing permissions goes by the
   * doorway's owner side, which answers. */
  gatewayNotice: MachineNotice | null = null;
  /** The Client permissions section's own model. Its read never leaves this
   * computer, so it is loaded and answers on its own: the section stands when
   * the machine behind everything else here cannot be reached. */
  readonly clientPermissions: ClientPermissionsModel;
  /** The Cloud connectors section's own model. The workspace's own route answers it, not the machine, so
   * the section stands when the machine behind the connections cannot be reached. */
  readonly accountConnectors: AccountConnectorsModel;
  /** Service whose credential form is open in Add connection, or null. */
  credentialFormServiceName: string | null = null;
  /** What the user typed into that form, keyed by parameter name. */
  credentialValues: Record<string, string> = {};
  /** Name for the account those credentials will create, when one is needed. */
  credentialAccountName = "";
  /** Why the last credential submission was refused, shown inside the form. */
  credentialError: UserFacingError | null = null;
  /** The button that refusal asks for, when the app can run its fix. */
  credentialErrorRemedy: ErrorRemedy | null = null;
  /** Whether that refusal offers a bug report: not when the values themselves
   * were refused, since fixing them is the remedy. */
  isCredentialErrorReportable = true;
  /** The service a browser sign-in is running for, or null. The pane offers
   * Cancel beside it. */
  signInServiceName: string | null = null;
  /** The clash rule a row's sync will start with, until it has one: the control
   * next to an off switch is client state, because there is nothing stored to
   * hold it. Once the sync runs, its own rule is what the row shows. */
  private readonly pendingSyncByPath = new Map<string, FolderSyncConflict>();
  private readonly pendingLocalDeletionBlockByPath = new Map<string, boolean>();

  private readonly platform: PlatformAdapter;
  private readonly redrawImpl: () => void;
  private readonly errorDialogs: Pick<ErrorDialogQueue, "show">;
  private readonly workspaceNameOf: (workspaceId: string) => string | null;
  private readonly present: PermissionsPresenter;
  private readonly confirmImpl: (message: string) => boolean;
  private readonly busyRowKeys = new Set<string>();
  private writeChain: Promise<unknown> = Promise.resolve();
  /** The pending-request set the view on screen was built from, or null before
   * the first reconciliation has anything to compare against. */
  private lastPendingKey: string | null = null;

  /** What the view is computed from: the machine's own state, and what this
   * computer knows beside it. */
  private machineState: MachineState | null = null;
  /** The grants this computer keeps for the workspace itself, or null when
   * the machine's snapshot holds them. */
  private computerGrants: readonly SnapshotOwnPermission[] | null = null;
  /** Whether the last read of those grants was answered. While it was not,
   * nothing says which of the two keeps them. */
  private isComputerGrantsRead = false;
  private thisComputer: ThisComputer = NO_COMPUTER;
  private folderSyncs: FolderSyncRow[] = [];
  private requests: PermissionRequest[] = [];

  constructor(agentId: string, dependencies: PermissionsModelOptions = {}) {
    this.agentId = agentId;
    this.platform = dependencies.platform ?? getPlatform();
    this.redrawImpl = dependencies.redraw ?? m.redraw;
    this.errorDialogs = dependencies.errorDialogs ?? errorDialogs;
    this.workspaceNameOf = dependencies.workspaceNameOf ?? (() => null);
    this.present = dependencies.present ?? buildPermissionsView;
    this.confirmImpl =
      dependencies.confirm ?? ((message) => window.confirm(message));
    this.clientPermissions = new ClientPermissionsModel(agentId, dependencies);
    this.accountConnectors = new AccountConnectorsModel(agentId, dependencies);
  }

  /** Start the first read. The tab mounts on every visit, so later calls are
   * no-ops -- reopening the tab must not refetch or blank the pane. */
  ensureLoaded(): void {
    if (this.status !== "idle") return;
    void this.load();
  }

  /** Ask again whether this computer's gateway serves agents, for a pane
   * that says it does not. Called each time the tab is opened: the gateway
   * keeps trying to come up, and the pane outlives the tab. A status nobody
   * answered leaves the notice, since nothing says the gateway came up. */
  async recheckGateway(): Promise<void> {
    if (this.gatewayNotice === null) return;
    const status = await this.machine().doorway.keptStatus(this.agentId);
    if (!status.ok && refusalCodeOf(status) !== NO_DOORWAY_CODE) return;
    this.gatewayNotice = this.gatewayNoticeOf(status);
    this.redrawImpl();
  }

  /** Ask this computer again what it is and allows, for a pane that is
   * drawn. Called each time the tab is opened: whether agents may run
   * commands on this computer is changed elsewhere in Settings, and the pane
   * outlives the tab. A read nobody answered leaves what was read before. */
  async rereadThisComputer(): Promise<void> {
    if (this.status !== "ready") return;
    const thisComputer = await readThisComputer(this.platform);
    if (thisComputer === NO_COMPUTER || this.status !== "ready") return;
    this.thisComputer = thisComputer;
    this.rebuild();
    this.redrawImpl();
  }

  isRowBusy(rowKey: string): boolean {
    return this.busyRowKeys.has(rowKey);
  }

  /** Whether any write is still in flight.
   *
   * Every write goes to the workspace's own machine and does not answer until
   * it has landed there, so the pane locks while one runs: the acting control
   * spins and everything else grays out. Without that the pane would invite a
   * second click onto a state the first one is still deciding -- and, since
   * each answer is the whole of what the machine holds, the two answers would
   * fight over what is on screen. */
  isWriting(): boolean {
    return this.busyRowKeys.size > 0;
  }

  /** Drop the last write's error. The left nav calls this on a section switch:
   * an error about a row that is no longer on screen is noise. */
  clearWriteError(): void {
    if (this.writeError === null) return;
    this.setWriteError(null);
    this.redrawImpl();
  }

  async load(): Promise<void> {
    this.status = "loading";
    this.loadError = null;
    this.setWriteError(null);
    this.refreshError = null;
    this.redrawImpl();
    // Started when the key was pointed at, so the first open usually spends a
    // read that has already happened rather than watching one. Spent on use:
    // what this shows changes as grants are made and requests arrive, so every
    // later read is its own.
    const warmed = readWarmedPermissionsOverview(this.agentId);
    forgetWarmedPermissionsOverview();
    const [state, thisComputer, computerGrants, requests, doorwayStatus] =
      await Promise.all([
        warmed ?? readMachineState(this.machine(), this.agentId),
        readThisComputer(this.platform),
        readComputerGrants(this.platform, this.agentId),
        this.machine().requests.list(),
        this.machine().doorway.keptStatus(this.agentId),
      ]);
    this.gatewayNotice = this.gatewayNoticeOf(doorwayStatus);
    // The computer's own facts and the pending requests are drawn beside the
    // machine's state, and a pane that could read the machine stands without them.
    this.thisComputer = thisComputer;
    this.folderSyncs = [];
    this.requests = requests.ok ? [...requests.body.requests] : [];
    this.adoptComputerGrantsRead(computerGrants);
    if (!state.ok) {
      const failure = this.failureOf(LOAD_PERMISSIONS, state);
      this.machineState = null;
      if (state.status === 0) {
        this.data = null;
        this.status = "load_failed";
        this.loadError = failure.error;
      } else {
        this.data = unavailableView(failure.error, failure.remedy);
        this.status = "ready";
      }
      this.redrawImpl();
      return;
    }
    this.machineState = state.body;
    // What this computer grants could not be read, so the sections drawn from
    // it may show less than is granted, and the pane says so.
    if (!computerGrants.ok)
      this.refreshError = {
        message: STALE_REFRESH_SENTENCE,
        details: responseDetails(computerGrants),
      };
    // Which folders are shared is read first, so their syncs are read once it has been.
    await this.readFolderSyncs();
    this.rebuild();
    this.status = "ready";
    this.redrawImpl();
  }

  /** Read how the syncs of the folders the machine shares stand. A read
   * that was not answered leaves the syncs as they were: a badge that is
   * stale for a moment is not worth an error over a view nobody asked to
   * refresh. */
  private async readFolderSyncs(): Promise<void> {
    if (this.machineState === null) return;
    const rows = await readFolderSyncs(
      this.platform,
      this.agentId,
      this.sharedPaths(),
    );
    if (rows !== null) this.folderSyncs = rows;
  }

  /** The paths the pane shows as shared. This computer answers a sync row for
   * each, synced or not, to the read of the syncs and to every write of one. */
  private sharedPaths(): readonly string[] {
    const state = this.machineState;
    if (state === null) return [];
    return sharedPathsOf(
      withComputerGrants(state.snapshot, this.computerGrants),
      this.thisComputer.deviceId,
    );
  }

  /** Keep what a read of this computer's grants answered. One that was not
   * answered leaves the grants as they were held. */
  private adoptComputerGrantsRead(
    read: ClientResult<DeviceGrantsAnswer>,
  ): void {
    this.isComputerGrantsRead = read.ok;
    if (read.ok) this.computerGrants = read.body.own_permissions;
  }

  private rebuild(): void {
    const state = this.machineState;
    if (state === null) return;
    this.data = this.present(state.snapshot, state.catalog, {
      thisComputer: this.thisComputer,
      computerGrants: this.computerGrants,
      folderSyncs: this.folderSyncs,
      requests: this.requests,
      workspaceId: this.agentId,
      workspaceNameOf: this.workspaceNameOf,
      hasBrowserSignIn: this.platform.capabilities.hasServiceSignIn,
      hasComputer: this.platform.capabilities.hasComputer,
    });
  }

  /** How a failed operation reads in the client this pane is drawn in. */
  private failureOf(
    action: FailedAction,
    outcome: RequestOutcome,
  ): MachineFailure {
    return machineFailure(
      action,
      outcome,
      this.platform.workspace.routes.gettingCurrent,
    );
  }

  private gatewayNoticeOf(
    status: ClientResult<DoorwayStatus>,
  ): MachineNotice | null {
    return gatewayNoticeFrom(status, this.platform.capabilities.hasComputer);
  }

  /** Drop a request from the pane the moment it is answered.
   *
   * What is pending is the backend's to say, and it says so on the next read --
   * but the answer was given HERE, and a row that sits there after it reads as
   * an answer that did not take. So it goes at once, and the refresh that the
   * resolution triggers anyway is what reconciles: if it is still pending, it
   * comes back.
   */
  forgetWaitingRequest(requestId: string): void {
    const remaining = this.requests.filter(
      (request) => request.request_id !== requestId,
    );
    if (remaining.length === this.requests.length) return;
    this.requests = remaining;
    this.rebuild();
    this.redrawImpl();
  }

  /** Whether anything is still waiting on this machine's reader. Read by the
   * request page on the way out, to decide whether there is a list to go back
   * to; a pane that has not loaded yet has nothing to offer either way. */
  hasWaitingRequests(): boolean {
    return (this.data?.waiting_requests.length ?? 0) > 0;
  }

  /** Read the pane again for an answer that was not recorded after all: the
   * row `forgetWaitingRequest` dropped is still pending, and the pending set
   * never changed to say so. A pane that has not loaded has no row to bring back. */
  reloadWaitingRequests(): void {
    if (this.data === null) return;
    void this.retryRefresh();
  }

  /** Re-read the pane when the set of pending requests changes.
   *
   * Resolving a request changes both halves of what this pane shows: the
   * "Waiting on you" strip loses a row, and the permission it granted turns
   * on. Nothing else re-reads -- the panel deliberately stays mounted under
   * the request popup, so the tab is never re-created on the way back -- which
   * left the strip offering rows that answer "no longer available" and toggles
   * showing the state from before the grant.
   *
   * The first call finds the view just built, so it only records what is on
   * screen, unless the set names a request the pane did not read: one that
   * came to be pending while the pane was being read. Later changes go
   * through the write chain, so a refresh cannot land out of order with a
   * flip the user made meanwhile.
   */
  async refreshIfPendingChanged(requestIds: readonly string[]): Promise<void> {
    const key = requestIds.join(",");
    if (key === this.lastPendingKey) return;
    const isFirstCall = this.lastPendingKey === null;
    this.lastPendingKey = key;
    const readIds = new Set(this.requests.map((request) => request.request_id));
    if (isFirstCall && requestIds.every((id) => readIds.has(id))) return;
    await this.enqueue(() => this.reloadInPlace());
  }

  /** Re-read without blanking the pane, for a refresh the user did not ask for.
   * `load()`'s spinner belongs to an empty pane; here there is a good view on
   * screen and it stays up until the new one arrives. */
  private async reloadInPlace(): Promise<void> {
    const [state, computerGrants, requests] = await Promise.all([
      readMachineStateAfresh(this.machine(), this.agentId),
      readComputerGrants(this.platform, this.agentId),
      this.machine().requests.list(),
    ]);
    if (requests.ok) this.requests = [...requests.body.requests];
    this.adoptComputerGrantsRead(computerGrants);
    const unread = !state.ok
      ? state
      : !computerGrants.ok
        ? computerGrants
        : null;
    if (state.ok) this.machineState = state.body;
    if (unread !== null) {
      // Inline rather than silent: the pane is now knowingly out of date. One
      // that holds no machine state shows no permissions, and says why already.
      if (this.machineState !== null)
        this.refreshError = {
          message: STALE_REFRESH_SENTENCE,
          details: responseDetails(unread),
        };
      if (state.ok) await this.readFolderSyncs();
      this.rebuild();
      this.redrawImpl();
      return;
    }
    this.refreshError = null;
    // A request answered elsewhere may have shared a folder.
    await this.readFolderSyncs();
    this.rebuild();
    this.status = "ready";
    this.redrawImpl();
  }

  /** The stale-pane notice's Try again: the same re-read, in the write queue
   * like every other. */
  async retryRefresh(): Promise<void> {
    await this.enqueue(() => this.reloadInPlace());
  }

  async toggleConnector(
    scope: string,
    account: string,
    permission: string,
    enabled: boolean,
  ): Promise<void> {
    const policy = this.machine().policy;
    const turn = (name: string): Promise<ClientResult<SnapshotAnswer>> =>
      policy.toggle(this.agentId, {
        scope,
        account,
        permission: name,
        is_enabled: enabled,
      });
    await this.writeFlip(
      connectorToggleRowKey(scope, account, permission),
      async () => {
        // Worked out as the write is sent, from the view every re-read queued
        // ahead of it has left: a grant names the whole set, so one worked
        // out earlier could grant what the account has since lost.
        const left = enabled
          ? null
          : this.permissionsLeftUnderWildcard(scope, account, permission);
        if (left === null) return turn(permission);
        if (left.length > 0)
          return policy.grant(this.agentId, {
            scope,
            account,
            permissions: left,
          });
        // A grant names at least one permission, so a scope whose only other
        // permission this is gives up the wildcard and then the permission,
        // which the policy may hold beside it.
        const withoutWildcard = await this.adopting(
          turn(WILDCARD_PERMISSION_NAME),
        );
        return withoutWildcard.ok ? turn(permission) : withoutWildcard;
      },
      enabled ? SAVE_CHANGE : takingAwayAction(SAVE_CHANGE),
    );
  }

  /** What one account is to hold for a scope in the wildcard's place once a
   * permission the wildcard covers is turned off, or null for a permission
   * it does not cover, which is turned off alone. */
  private permissionsLeftUnderWildcard(
    scope: string,
    account: string,
    permission: string,
  ): string[] | null {
    for (const connection of this.data?.connections ?? []) {
      if (connection.account !== account) continue;
      const toggles = connection.scopes
        .find((panel) => panel.scope === scope)
        ?.groups.flatMap((group) => group.toggles);
      if (toggles === undefined) continue;
      const isCovered = toggles.some(
        (toggle) =>
          toggle.permission === permission && toggle.is_covered_by_wildcard,
      );
      return isCovered
        ? permissionsLeftWithout(
            toggles.map((toggle) => toggle.permission),
            permission,
          )
        : null;
    }
    return null;
  }

  /** Set where one service's requests leave from. Resolves to whether the
   * machine took the route, so an editor knows whether to keep its draft. */
  async setDesktopEgressRoute(
    serviceName: string,
    route: readonly string[],
  ): Promise<boolean> {
    const change = { service: serviceName, route };
    const agreementLeft: { outcome: RequestOutcome | null } = { outcome: null };
    const isRouteSet = await this.writeRow(
      desktopEgressRowKey(serviceName),
      () =>
        this.routeWithAgreement(change, (outcome) => {
          agreementLeft.outcome = outcome;
        }),
      (outcome) => {
        this.showMachineFailure(SAVE_CHANGE, outcome);
        // A conflict means the pane is out of date (this workspace can no
        // longer route through this computer, or its machine is not located
        // right now), so the re-read shows what holds instead of the switch.
        if (
          outcome.status === 409 ||
          refusalCodeOf({ ok: false, ...outcome }) === "INVALID_ROUTE"
        )
          void this.retryRefresh();
      },
    );
    if (isRouteSet && agreementLeft.outcome !== null) {
      this.showMachineFailure(WITHDRAW_ROUTE_AGREEMENT, agreementLeft.outcome);
      this.redrawImpl();
    }
    return isRouteSet;
  }

  /** Set a route, with this computer's side of it where that is this
   * computer's own to keep.
   *
   * A machine that leaves each computer its own grants sets the route alone,
   * and sends a service's requests only to a computer that agreed to send
   * them out. So a route that names this computer is set once this computer
   * has agreed, and one that does not has the agreement taken back once it
   * is set: at no moment does the route name a computer that refuses. Either
   * is sent with every route, since each leaves things as they were when
   * there was nothing to change, which also mends an agreement an earlier
   * failure left behind.
   *
   * `onAgreementLeft` is called when the route was set and the agreement
   * could not be taken back. */
  private async routeWithAgreement(
    change: PolicyRouteBody,
    onAgreementLeft: (outcome: RequestOutcome) => void,
  ): Promise<RequestResult> {
    const deviceId = this.thisComputer.deviceId;
    const setRoute = (): Promise<RequestResult> =>
      this.adopting(this.machine().policy.route(this.agentId, change));
    if (!this.isComputerGrantsRead) {
      // A route set without knowing whether this computer has to agree to it
      // could name a computer that refuses, so that is read first.
      const read = await readComputerGrants(this.platform, this.agentId);
      this.adoptComputerGrantsRead(read);
      if (!read.ok) return read;
    }
    // CLEANUP: drop `this.computerGrants === null` in phase 14 of specs/web-desktop-consolidation/spec.md,
    // once every machine leaves each computer its own grants and the backend's device-grants route
    // no longer answers that the machine's policy holds them.
    if (this.computerGrants === null || deviceId === "") return setRoute();
    const setAgreement = (isAgreed: boolean): Promise<RequestResult> =>
      this.adopting(
        this.askDeviceGrants((grants) =>
          grants.setRouteAgreement(this.agentId, {
            service: change.service,
            is_agreed: isAgreed,
          }),
        ),
      );
    if (change.route.includes(deviceId)) {
      const agreed = await setAgreement(true);
      return agreed.ok ? setRoute() : agreed;
    }
    const routed = await setRoute();
    if (!routed.ok) return routed;
    const withdrawn = await setAgreement(false);
    if (!withdrawn.ok) onAgreementLeft(withdrawn);
    return routed;
  }

  async toggleSelf(permission: string, enabled: boolean): Promise<void> {
    const change = { permission, is_enabled: enabled };
    await this.writeFlip(
      selfToggleRowKey(permission),
      () =>
        this.askDeviceGrants((grants) =>
          grants.setOwnPermission(this.agentId, change),
        ),
      SET_OWN_PERMISSION,
    );
  }

  async revokeAll(
    serviceName: string,
    account: string,
    serviceLabel: string,
  ): Promise<void> {
    const revoked = { service: serviceName, account };
    await this.writeFlip(
      revokeAllRowKey(serviceName, account),
      () => this.machine().policy.revoke(this.agentId, revoked),
      takingAwayAction(revokeAllAction(serviceLabel)),
    );
  }

  /** Sign this account out of the machine, then land the pane somewhere that
   * still exists.
   *
   * Unlike Revoke all, this clears the stored credential itself -- the one held
   * by the store this machine reads, which is its own when it has one and this
   * computer's (shared by every local machine) when it does not -- and the
   * machine drops this workspace's now-inert grants. The connection therefore
   * leaves the snapshot entirely, and the section it occupied has to be given
   * up.
   *
   * Resolves to the section to show next, or null when the write was refused
   * and the pane must stay where it is. */
  async disconnect(connection: PermissionConnection): Promise<string | null> {
    const sectionId = connectionSectionId(connection);
    const disconnected = {
      service: connection.service_name,
      account: connection.account,
    };
    const isDisconnected = await this.writeFlip(
      disconnectRowKey(connection.service_name, connection.account),
      () => this.machine().credentials.clear(this.agentId, disconnected),
      takingAwayAction(
        disconnectAction(connection.account_label, connection.display_name),
      ),
    );
    if (!isDisconnected) return null;
    return resolvePermissionsSection(this.data, sectionId);
  }

  /** What the pane calls a service: its label where the pane lists it, else its name. */
  private serviceLabelOf(serviceName: string): string {
    const listed =
      this.data?.connections.find(
        (connection) => connection.service_name === serviceName,
      ) ??
      this.data?.available_connections.find(
        (service) => service.service_name === serviceName,
      );
    return listed?.display_name ?? serviceName;
  }

  private connectionSectionIds(): Set<string> {
    return new Set((this.data?.connections ?? []).map(connectionSectionId));
  }

  /** The section of the connection a connect just added to `serviceName`, or
   * null when it added none: a service may already own other accounts, so
   * the added one is the one that was not there before. */
  private addedConnectionSection(
    serviceName: string,
    sectionIdsBefore: ReadonlySet<string>,
  ): string | null {
    const added = (this.data?.connections ?? []).find(
      (connection) =>
        connection.service_name === serviceName &&
        !sectionIdsBefore.has(connectionSectionId(connection)),
    );
    return added === undefined ? null : connectionSectionId(added);
  }

  /** Run the blocking browser sign-in for a service, and adopt the machine as
   * it then stands, so the new connection arrives with its toggles.
   *
   * Resolves to the section id of the connection this sign-in added, so the
   * caller can show it; null when it added none. `retry` is what the failure
   * dialog's Try again runs: a caller that acts on the answer passes the call
   * that does, so a retried sign-in ends the same way. */
  async connectService(
    serviceName: string,
    retry: () => void = () => void this.connectService(serviceName),
  ): Promise<string | null> {
    return this.signInToService(serviceName, null, retry);
  }

  /** Sign in to GitHub by authorizing the Imbue Studio GitHub app, in place of
   * the token `connectService` has created for it. It ends as that one does. */
  async connectGithubApp(
    retry: () => void = () => void this.connectGithubApp(),
  ): Promise<string | null> {
    return this.signInToService(GITHUB_SERVICE_NAME, GITHUB_APP_SIGN_IN_METHOD, retry);
  }

  private async signInToService(
    serviceName: string,
    method: SignInMethod | null,
    retry: () => void,
  ): Promise<string | null> {
    const rowKey = connectServiceRowKey(serviceName);
    if (this.busyRowKeys.has(rowKey)) return null;
    this.busyRowKeys.add(rowKey);
    this.signInServiceName = serviceName;
    this.setWriteError(null);
    this.redrawImpl();
    const sectionIdsBefore = this.connectionSectionIds();
    // A service the machine already has an account for is signed in to where
    // the user can pick an account that is not the one already logged in.
    const isNewAccount = (this.machineState?.snapshot.accounts ?? []).some(
      (account) => account.service === serviceName,
    );
    const result = await this.enqueueWrite(() =>
      this.adopting(
        this.machine().credentials.signIn(this.agentId, {
          service: serviceName,
          account: null,
          is_new_account: isNewAccount,
          method,
        }),
      ),
    );
    this.busyRowKeys.delete(rowKey);
    this.signInServiceName = null;
    if (!result.ok) {
      // A sign-in the user ended is no failure, and a Cancel that had failed
      // has nothing left to say once it ended all the same.
      if (refusalCodeOf(result) === SIGN_IN_CANCELLED_CODE) {
        this.setWriteError(null);
      } else {
        // A dialog rather than a line above the pane: a service refusing a
        // sign-in explains something only the user can act on somewhere else
        // entirely ("ask an administrator of your Zoom account to grant you the
        // developer privilege"), at several lines' length, and a banner at the top
        // of a pane the user has scrolled down is easy to miss. Only the user
        // closes it. A load failure or a refused toggle stays inline: the first
        // explains the empty pane it sits on, the second belongs beside its row.
        this.errorDialogs.show({
          title: "Couldn't connect",
          error: this.failureOf(
            signInAction(
              this.serviceLabelOf(serviceName),
              latchkeyDetailOf(result),
            ),
            result,
          ).error,
          actions: [{ label: "Try again", onclick: retry }],
          workspaceAgentId: this.agentId,
        });
      }
      this.redrawImpl();
      return null;
    }
    // The service is connected, so the other way to connect it is put away.
    if (this.credentialFormServiceName === serviceName)
      this.resetCredentialForm();
    this.redrawImpl();
    return this.addedConnectionSection(serviceName, sectionIdsBefore);
  }

  /** End the browser sign-in that is running. The sign-in then answers that
   * it was cancelled, which is what clears its row. */
  async cancelSignIn(): Promise<void> {
    const serviceName = this.signInServiceName;
    if (serviceName === null) return;
    const cancelled = await this.machine().credentials.cancelSignIn(
      this.agentId,
    );
    // The sign-in still runs, and its row stays busy for as long as it does.
    if (cancelled.ok || this.signInServiceName !== serviceName) return;
    this.showMachineFailure(CANCEL_SIGN_IN, cancelled);
    this.redrawImpl();
  }

  /** Open (or reopen) a service's credential form, empty. */
  openCredentialForm(serviceName: string): void {
    this.resetCredentialForm();
    this.credentialFormServiceName = serviceName;
    this.setWriteError(null);
    this.redrawImpl();
  }

  closeCredentialForm(): void {
    this.resetCredentialForm();
    this.redrawImpl();
  }

  /** Store what the open credential form carries, then land on the connection
   * it created -- the same ending as a completed browser sign-in.
   *
   * A refusal is reported inside the form rather than pane-wide, and nothing
   * the user typed is cleared: a rejected credential is usually one field away
   * from being right. */
  async connectWithCredentials(serviceName: string): Promise<string | null> {
    const rowKey = connectCredentialsRowKey(serviceName);
    if (this.busyRowKeys.has(rowKey)) return null;
    const serviceLabel = this.serviceLabelOf(serviceName);
    const signIn =
      this.data?.connections.find(
        (connection) => connection.service_name === serviceName,
      )?.sign_in ??
      this.data?.available_connections.find(
        (service) => service.service_name === serviceName,
      )?.sign_in ??
      null;
    // The first account of a service is the unnamed default, which needs no name.
    const isAccountNameRequired = signIn?.is_account_name_required ?? false;
    const account = isAccountNameRequired
      ? this.credentialAccountName.trim()
      : "";
    if (isAccountNameRequired && account === "") {
      this.credentialError = {
        message: accountNameMissingSentence(serviceLabel),
        details: "",
      };
      this.credentialErrorRemedy = null;
      this.isCredentialErrorReportable = false;
      this.redrawImpl();
      return null;
    }
    this.busyRowKeys.add(rowKey);
    this.credentialError = null;
    this.credentialErrorRemedy = null;
    this.setWriteError(null);
    this.redrawImpl();
    const sectionIdsBefore = this.connectionSectionIds();
    const values = typedCredentialValues(
      signIn?.credential_parameters ?? [],
      this.credentialValues,
    );
    const result = await this.enqueueWrite(async () => {
      const added = await this.adopting(
        this.machine().credentials.add(this.agentId, {
          service: serviceName,
          account,
          values,
        }),
      );
      // Credentials the service did not accept stay stored, so the account
      // they made is read into the pane.
      if (!added.ok && refusalCodeOf(added) === CREDENTIALS_UNUSABLE_CODE)
        await this.reloadInPlace();
      return added;
    });
    this.busyRowKeys.delete(rowKey);
    if (!result.ok) {
      const failure = this.failureOf(
        storeCredentialsAction(serviceLabel),
        result,
      );
      this.credentialError = failure.error;
      this.credentialErrorRemedy = failure.remedy;
      this.isCredentialErrorReportable = failure.isReportable;
      this.redrawImpl();
      return null;
    }
    this.resetCredentialForm();
    this.redrawImpl();
    return this.addedConnectionSection(serviceName, sectionIdsBefore);
  }

  /** The clash rule this row's sync should use.
   *
   * A choice the user has made on this row wins over what the running sync
   * currently uses -- that is exactly the case where the two differ, and the
   * running one is about to be restarted onto it. With no choice made, the
   * running sync's own rule is the answer, and the default before that.
   *
   * Only the clash rule: which way changes travel follows the access, and the
   * backend derives it there rather than taking a value that could disagree. */
  syncConflictFor(row: SharedPath): FolderSyncConflict {
    const pending = this.pendingSyncByPath.get(row.path);
    if (pending !== undefined) return pending;
    return row.sync?.conflict ?? "NEWER";
  }

  async setSyncConflict(
    row: SharedPath,
    conflict: FolderSyncConflict,
  ): Promise<void> {
    this.pendingSyncByPath.set(row.path, conflict);
    this.redrawImpl();
    await this.restartSyncIfRunning(row);
  }

  /** Whether files in this folder on this computer are kept from deletion,
   * read the way the clash rule is: the user's choice on this row first, then
   * the running sync's, then off. */
  isLocalDeletionBlockedFor(row: SharedPath): boolean {
    return (
      this.pendingLocalDeletionBlockByPath.get(row.path) ??
      row.sync?.is_local_deletion_blocked ??
      false
    );
  }

  async setLocalDeletionBlocked(
    row: SharedPath,
    isBlocked: boolean,
  ): Promise<void> {
    this.pendingLocalDeletionBlockByPath.set(row.path, isBlocked);
    this.redrawImpl();
    await this.restartSyncIfRunning(row);
  }

  /** Carry a changed setting to a sync that is already running.
   *
   * One write, not an off and an on. The backend compares the settings it was
   * given with the ones the running sync has and replaces just the process;
   * turning the sync off first would rename the machine's copy out of the way
   * and straight back again -- two round trips and two renames to change a
   * flag. */
  private async restartSyncIfRunning(row: SharedPath): Promise<void> {
    if (!isPathSyncLive(row)) return;
    await this.toggleSync(row, true);
  }

  /** Turn syncing on or off for one shared path.
   *
   * Never dropped, unlike the other row writes. This one records where the
   * folder should end up rather than doing the work, and the backend coalesces:
   * clicking back and forth while a move is in flight settles on the last
   * click. Dropping one here would instead leave the folder somewhere the user
   * did not choose, with the radio showing the click that happened to win. */
  async toggleSync(row: SharedPath, enabled: boolean): Promise<void> {
    // No direction: it follows the access the agent was granted, and the
    // backend derives it there rather than taking one that could disagree.
    const body = {
      path: row.path,
      enabled,
      conflict: this.syncConflictFor(row),
      is_local_deletion_blocked: this.isLocalDeletionBlockedFor(row),
    };
    const result = await this.enqueueWrite(() =>
      this.adoptingFolderSyncs(
        this.askFolderSyncs((syncs) =>
          syncs.toggle(this.agentId, body, this.sharedPaths()),
        ),
      ),
    );
    if (result.ok) {
      this.setWriteError(null);
    } else {
      this.setWriteError(
        errorFromSentenceResponse(
          enabled
            ? "Imbue Studio couldn't start syncing that folder"
            : "Imbue Studio couldn't stop syncing that folder",
          result,
        ),
        result.body,
      );
    }
    this.redrawImpl();
  }

  /** Turn syncing on once the user has seen what it will share and which
   * deletions it carries. */
  async startSyncAfterConfirming(row: SharedPath): Promise<void> {
    const rowKey = folderSyncToggleRowKey(row.path);
    if (this.busyRowKeys.has(rowKey)) return;
    this.busyRowKeys.add(rowKey);
    this.redrawImpl();
    let census: RequestResult;
    try {
      census = await this.askFolderSyncs((syncs) =>
        syncs.census(this.agentId, { path: row.path }),
      );
    } finally {
      this.busyRowKeys.delete(rowKey);
    }
    const censusBody = census.ok ? (census.body as UiFolderSyncCensus) : null;
    const summary = censusBody?.summary ?? "";
    const roomWarning = censusBody?.room_warning ?? "";
    const message = [
      folderSyncMirrorWarning(row.access, this.isLocalDeletionBlockedFor(row)),
      summary,
      roomWarning,
      "Start syncing?",
    ]
      .filter((line) => line !== "")
      .join("\n\n");
    if (!this.confirmImpl(message)) {
      this.redrawImpl();
      return;
    }
    await this.toggleSync(row, true);
  }

  /** Bring a failed sync up again.
   *
   * Its own action rather than a second meaning for the checkbox: the checkbox
   * is already on, so there is no flip to send, and flipping it off and back on
   * to retry would set the machine's copy aside and fetch it again for nothing.
   */
  async retrySync(row: SharedPath): Promise<void> {
    await this.writeFolderSync(
      folderSyncRetryRowKey(row.path),
      (syncs) =>
        syncs.retry(this.agentId, { path: row.path }, this.sharedPaths()),
      "Imbue Studio couldn't start syncing that folder again",
      (outcome) => {
        // Nothing is left to retry: drop the row's sync so it offers the
        // switch, the one control that can bring it back.
        if (isSyncRecordMissing(outcome.body)) this.forgetRowSync(row.path);
      },
    );
  }

  private forgetRowSync(path: string): void {
    this.folderSyncs = this.folderSyncs.map((row) =>
      row.path === path ? { ...row, sync: null } : row,
    );
    this.rebuild();
  }

  /** Delete the copy the machine kept when this folder's sync was turned off.
   * The only step here that cannot be undone, which is why it is its own
   * action rather than part of turning the switch off. */
  async discardCopy(row: SharedPath): Promise<void> {
    await this.writeFolderSync(
      folderSyncDiscardCopyRowKey(row.path),
      (syncs) =>
        syncs.discardCopy(this.agentId, { path: row.path }, this.sharedPaths()),
      "Imbue Studio couldn't delete that copy",
    );
  }

  /** Share a new path, or change the access on one already shared. A running
   * sync travels the way the access says, so the syncs are read again. */
  async setSharedPath(path: string, access: FileSharingAccess): Promise<void> {
    await this.writeSharedPath(
      pathAccessRowKey(path),
      () =>
        this.askDeviceGrants((grants) =>
          grants.sharePath(this.agentId, { path, access }),
        ),
      SHARE_PATH,
    );
  }

  /** Share a path that is not on the list yet.
   *
   * The same write as changing a row's access, under a different busy key: an
   * access change has a row to show it on, and this one does not until the
   * write comes back with it. A path already on the list is left as it is:
   * the same write would re-grade it to read-only, taking its write access
   * away and turning a two-way sync one-way. */
  async addSharedPath(path: string): Promise<void> {
    if ((this.data?.shared_paths ?? []).some((row) => row.path === path))
      return;
    await this.writeSharedPath(
      ADD_SHARED_PATH_ROW_KEY,
      () =>
        this.askDeviceGrants((grants) =>
          grants.sharePath(this.agentId, { path, access: "READ" }),
        ),
      SHARE_PATH,
    );
  }

  /** Stop sharing a path. Its row leaves with the snapshot, and its sync with it. */
  async removeSharedPath(path: string): Promise<void> {
    await this.writeSharedPath(
      pathRemoveRowKey(path),
      () =>
        this.askDeviceGrants((grants) =>
          grants.stopSharingPath(this.agentId, { path }),
        ),
      STOP_SHARING_PATH,
    );
  }

  /** Re-read the syncs while any is alive, so its status stays current.
   *
   * A sync's state changes in a subprocess this pane knows nothing about, and
   * it moves both ways: starting, then between syncing and synced every time
   * something is carried across. Watching only the starting edge left a row
   * frozen on "Synced" through every later transfer.
   *
   * The condition is what bounds the cost: with no live sync on screen this is
   * a no-op, and the pane is only mounted while it is being looked at. */
  async refreshLiveFolderSyncs(): Promise<void> {
    if (this.status !== "ready") return;
    const rows = this.data?.shared_paths ?? [];
    if (!rows.some((row) => isPathSyncLive(row))) return;
    await this.enqueue(() => this.reloadFolderSyncs());
  }

  /** Re-read only the syncs, from the read that answers without leaving this
   * computer.
   *
   * Deliberately not the whole pane. Everything a running sync reports is
   * already here -- its `mngr pair` subprocess tells us -- while the rest of
   * the view is the workspace machine's own state, a round trip away. Polling
   * that put a remote round trip between the user and every click, which is
   * also what makes the once-a-second tick affordable now. A failure is
   * swallowed: the badge goes stale, which is not worth an error banner over
   * a view the user did not ask to refresh. */
  private async reloadFolderSyncs(): Promise<void> {
    await this.readFolderSyncs();
    this.rebuild();
    this.redrawImpl();
  }

  private resetCredentialForm(): void {
    this.credentialFormServiceName = null;
    this.credentialValues = {};
    this.credentialAccountName = "";
    this.credentialError = null;
    this.credentialErrorRemedy = null;
  }

  /** Put the machine as a write left it on screen. A write that answered no
   * snapshot leaves the machine to be read again; one that did is as fresh
   * as a re-read of the machine, so a failed earlier re-read no longer makes
   * the pane out of date, unless this computer's own grants are still unread.
   * The catalog is read only when the snapshot names one that is not held. */
  private async adoptSnapshot(snapshot: MachineSnapshot | null): Promise<void> {
    if (snapshot === null) {
      await this.reloadInPlace();
      return;
    }
    const held: MachineCatalog | null = this.machineState?.catalog ?? null;
    if (held !== null && held.version === snapshot.catalog_version) {
      this.machineState = { snapshot, catalog: held };
    } else {
      const state = await withCatalog(this.machine(), this.agentId, snapshot);
      if (!state.ok) {
        this.refreshError = {
          message: STALE_REFRESH_SENTENCE,
          details: responseDetails(state),
        };
        return;
      }
      this.machineState = state.body;
    }
    await this.followGrantsLeftToThisComputer(snapshot);
    this.status = "ready";
    if (this.isComputerGrantsRead) this.refreshError = null;
    this.rebuild();
  }

  /** Read this computer's grants again for a machine that has come to leave
   * them to each computer since they were read as the machine's own. Its
   * snapshot then holds none of them, and a route set through this computer
   * needs this computer's agreement. A workspace on this computer keeps both
   * kinds in one policy, so nothing is read for one.
   *
   * CLEANUP: drop this in phase 14 of specs/web-desktop-consolidation/spec.md,
   * once every machine leaves each computer its own grants. */
  private async followGrantsLeftToThisComputer(
    snapshot: MachineSnapshot,
  ): Promise<void> {
    if (
      this.computerGrants !== null ||
      !this.isComputerGrantsRead ||
      snapshot.is_store_shared
    )
      return;
    const status = await this.machine().doorway.keptStatus(this.agentId);
    if (!status.ok || !status.body.operations.includes(POLICY_ROUTE_OPERATION))
      return;
    const read = await readComputerGrants(this.platform, this.agentId);
    this.adoptComputerGrantsRead(read);
    if (!read.ok)
      this.refreshError = {
        message: STALE_REFRESH_SENTENCE,
        details: responseDetails(read),
      };
  }

  /** Put what a write answered on screen. A snapshot is the machine as the
   * write left it, and a list of grants is this computer's own as it left
   * them. A write that answered neither leaves both to be read again. */
  private async adoptAnswer(answer: AdoptedAnswer): Promise<void> {
    const computerGrants = answer.own_permissions ?? null;
    if (computerGrants !== null) {
      this.computerGrants = computerGrants;
      this.isComputerGrantsRead = true;
    }
    if (answer.snapshot !== null || computerGrants === null) {
      await this.adoptSnapshot(answer.snapshot);
      return;
    }
    this.rebuild();
  }

  /** A write, with what it answered adopted before anything queued behind it runs. */
  private async adopting<T extends AdoptedAnswer>(
    sending: Promise<ClientResult<T>>,
  ): Promise<ClientResult<T>> {
    const result = await sending;
    if (result.ok) await this.adoptAnswer(result.body);
    return result;
  }

  /** A write of this computer's syncs. One that says how they then stand is
   * adopted, and any other is followed by a read of them. */
  private async adoptingFolderSyncs(
    sending: Promise<RequestResult>,
  ): Promise<RequestResult> {
    const result = await sending;
    if (!result.ok) return result;
    const body = result.body as { rows?: unknown } | null;
    if (body !== null && typeof body === "object" && Array.isArray(body.rows)) {
      this.folderSyncs = folderSyncRowsOf(body);
      this.rebuild();
    } else {
      await this.reloadFolderSyncs();
    }
    return result;
  }

  private setWriteError(
    error: UserFacingError | null,
    refusalBody: ResponseBody = null,
  ): void {
    this.isStopOffered = false;
    this.writeError = error;
    this.writeErrorRemedy = error === null ? null : remedyFromBody(refusalBody);
    this.writeErrorReason =
      error === null ? "" : refusalDetailFromBody(refusalBody);
  }

  /** One write of a row. Resolves to whether it was taken, so a caller that
   * has to act on the result can tell a stored change from a refused or
   * dropped one. */
  private async writeRow(
    rowKey: string,
    send: () => Promise<RequestResult>,
    showFailure: (outcome: RequestOutcome) => void,
  ): Promise<boolean> {
    // A second click while this row's write runs is dropped rather than
    // queued, so the stored state never races itself.
    if (this.busyRowKeys.has(rowKey)) return false;
    this.busyRowKeys.add(rowKey);
    this.setWriteError(null);
    this.redrawImpl();
    let result: RequestResult;
    try {
      result = await this.enqueueWrite(send);
    } finally {
      this.busyRowKeys.delete(rowKey);
    }
    if (!result.ok) {
      // The last good view stays on screen.
      // Every write is a switch or button the user can press again.
      showFailure(result);
      this.redrawImpl();
      return false;
    }
    this.redrawImpl();
    return true;
  }

  /** Say above the pane why a write was refused, worded from its code. A
   * change that takes access away and that its machine did not confirm comes
   * with the offer to stop the workspace: only a path that crosses the
   * workspace's container ends in such a code. */
  private showMachineFailure(
    action: FailedAction,
    outcome: RequestOutcome,
  ): void {
    const failure = this.failureOf(action, outcome);
    this.writeError = failure.error;
    this.writeErrorRemedy = failure.remedy;
    this.writeErrorReason = latchkeyDetailOf(outcome);
    this.isStopOffered =
      action.isTakingAway === true && isChangeUnconfirmedCode(failure.code);
  }

  /** Stop the workspace, for a change that took access away and was not
   * confirmed: an agent whose workspace is stopped uses nothing. The stop
   * goes to whatever runs the workspace's machine, and not through its
   * container. */
  async stopWorkspace(): Promise<void> {
    if (this.isStopping) return;
    this.isStopping = true;
    this.redrawImpl();
    const started = await this.platform.lifecycle.workspaces.stop(this.agentId);
    const ended: RequestResult = started.ok
      ? await operationEnd(started.body)
      : started;
    this.isStopping = false;
    if (ended.ok) this.setWriteError(null);
    else {
      const stopError = errorFromSentenceResponse(STOP_WORKSPACE_FAILED, ended);
      this.writeError = stopError;
      this.writeErrorRemedy = remedyFromBody(ended.body);
      this.writeErrorReason = "";
      // A change that is still unconfirmed keeps its offer beside why the stop failed, unless this client
      // has no machine to stop for the workspace, which no later press changes. An offer taken back while
      // the stop ran, by a write the machine went on to take or by leaving the section, stays taken back.
      this.isStopOffered =
        this.isStopOffered && ended.status !== HTTP_NOT_FOUND;
    }
    this.redrawImpl();
  }

  /** A write of the machine or of this computer's own grants: what it
   * answers is adopted, and a refusal is worded from its code. */
  private writeFlip<T extends AdoptedAnswer>(
    rowKey: string,
    send: () => Promise<ClientResult<T>>,
    action: FailedAction,
    afterAdopted: (answer: T) => Promise<void> = () => Promise.resolve(),
  ): Promise<boolean> {
    return this.writeRow(
      rowKey,
      async () => {
        const result = await this.adopting(send());
        if (result.ok) await afterAdopted(result.body);
        return result;
      },
      (outcome) => this.showMachineFailure(action, outcome),
    );
  }

  /** A write of which of this computer's folders the workspace may reach.
   * Which folders have a sync to show, and which way one travels, follow
   * that, so the syncs are read again once the write's answer is on screen. */
  private writeSharedPath(
    rowKey: string,
    send: () => Promise<ClientResult<DeviceGrantsWriteAnswer>>,
    action: FailedAction,
  ): Promise<boolean> {
    return this.writeFlip(rowKey, send, action, async (answer) => {
      // An answer that said nothing was followed by a read of everything, the syncs included.
      if (answer.snapshot === null && answer.own_permissions === null) return;
      await this.readFolderSyncs();
      this.rebuild();
    });
  }

  /** A write of this computer's syncs, whose refusal the backend words itself. */
  private writeFolderSync(
    rowKey: string,
    send: (syncs: ComputerFolderSyncs) => Promise<RequestResult>,
    whatFailed: string,
    onRefused: (outcome: RequestOutcome) => void = () => undefined,
  ): Promise<boolean> {
    return this.writeRow(
      rowKey,
      () => this.adoptingFolderSyncs(this.askFolderSyncs(send)),
      (outcome) => {
        this.setWriteError(
          errorFromSentenceResponse(whatFailed, outcome),
          outcome.body,
        );
        onRefused(outcome);
      },
    );
  }

  /** Serialize writes: overlapping flips reach the machine in click order and
   * the last answer is the one left on screen.
   *
   * Every write also drops the warms, which are reads the user's own change
   * has just invalidated: the pane's own, and the request details, whose
   * dialogs and approvals run from the machine as a warm read it. Twice,
   * because both ends matter: a warm taken before the click would otherwise
   * be replayed by a reopen while the write is still running (the browser
   * sign-in blocks for as long as the sign-in takes), and one started *during*
   * the write answers from before it landed. Either would put the pre-change
   * state back on the next open, and a warm is deduplicated for as long as it
   * lives, so it would also suppress the fresh read that open would otherwise
   * make.
   */
  private enqueueWrite<T>(makeRequest: () => Promise<T>): Promise<T> {
    forgetWarmedRequestDetails();
    return this.enqueue(() => {
      const pending = makeRequest();
      void pending.then(forgetWarmedRequestDetails, forgetWarmedRequestDetails);
      return pending;
    });
  }

  /** The queue a write goes through, which a re-read joins so that it cannot
   * land out of order with one. A re-read changes nothing a request's dialog
   * is drawn from, so the warmed request details outlive it. */
  private enqueue<T>(makeRequest: () => Promise<T>): Promise<T> {
    forgetWarmedPermissionsOverview();
    const request = (): Promise<T> => {
      const pending = makeRequest();
      // Settled on a side branch rather than awaited, so dropping the warm adds
      // no hop to the chain the responses come back through.
      void pending.then(
        forgetWarmedPermissionsOverview,
        forgetWarmedPermissionsOverview,
      );
      return pending;
    };
    const result = this.writeChain.then(request, request);
    this.writeChain = result.then(
      () => undefined,
      () => undefined,
    );
    return result;
  }

  private machine(): MachineClient {
    return this.platform.machine;
  }

  /** The grants for this computer's own features are asked of this computer,
   * whichever of the two keeps them. */
  private askDeviceGrants(
    ask: (
      grants: ComputerDeviceGrants,
    ) => Promise<ClientResult<DeviceGrantsWriteAnswer>>,
  ): Promise<ClientResult<DeviceGrantsWriteAnswer>> {
    return askComputer(this.platform, "hasComputer", (computer) =>
      ask(computer.deviceGrants),
    );
  }

  /** The syncs are this computer's, not the machine's, even though one pane
   * draws both: a sync is not a permission, and none of its writes touch the
   * machine's policy. */
  private askFolderSyncs(
    ask: (syncs: ComputerFolderSyncs) => Promise<RequestResult>,
  ): Promise<RequestResult> {
    return askComputer(this.platform, "hasComputer", (computer) =>
      ask(computer.folderSyncs),
    );
  }
}
