// How the web derives the home page's rows: from the account's records, the
// connector's list of its machines, and what each workspace's share address
// answers. A record and a machine are matched by the workspace's id, and the
// rows are read in this order:
//
// | What the web finds                                   | What the row shows |
// |------------------------------------------------------|--------------------|
// | A workspace this tab is creating                     | A create under way |
// | A machine whose claim the connector says is running  | Being created, with nothing offered on it |
// | A machine whose record is bare, as a lease writes it | No row: a desktop's create |
// | A record, a running machine, its owner answered      | Running            |
// | A record, a running machine, and no answer           | Not answering      |
// | A record and a machine stopping, stopped or starting | That state         |
// | A record of a workspace with no web access           | Managed from the desktop app |
// | A desktop's own workspace before it has been asked   | Being checked      |
// | A destroyed record, or Imbue Cloud's with no machine | No row             |
// | A record, no machine, its owner answered             | Running, with nothing offered on its machine |
// | A record, no machine, and no answer                  | Not answering, with nothing offered on its machine |
// | A workspace someone else shared with the account     | Shared             |
//
// A record that is not bare is a workspace like any other once its claim has
// ended, whoever created it: nothing is left for the window that lists it to
// finish.
//
// A row has no `apps` while the workspace's apps are still to be read, which
// is how the home page tells a workspace it is waiting on from one with no
// apps: a workspace that was read, or that nothing will be read of as it
// stands, has the apps last read of it, which may be none.

import type { UiWorkspaceApp } from "../../../generated/ui";
import type { RecoveryKind } from "../../../models/health";
import {
  MACHINE_RUNNING,
  MACHINE_STARTING,
  MACHINE_STOPPED,
  MACHINE_STOPPING,
} from "../../connector/machines";
import type { Machine } from "../../connector/machines";
import { OTHER_DEVICE_REMOTE_KIND } from "../../feed/messages";
import type {
  UiWorkspaceEntry,
  UiWorkspacesMessage,
} from "../../feed/messages";
import {
  hostingDeviceLabelOf,
  isBareRecord,
  isImbueCloudRecord,
  ownCloudLabelOf,
} from "../account/workspaceRecords";
import type { WorkspaceRecord } from "../account/workspaceRecords";
import { DEFAULT_WORKSPACE_COLOR } from "../lifecycle/createColor";
import type { WorkspaceReachProbe } from "../workspace/reach";

const ACTIVE_STATE = "active";
const IMBUE_CLOUD_LABEL = "Imbue Cloud";
/** Where a row says a workspace the web cannot act on is managed. */
export const MANAGED_FROM_DESKTOP_LOCATION = "Managed from the desktop app";
/** What a row says before its workspace has been asked where it is. */
const CHECKING_LOCATION = "Checking…";

const LIVENESS_BY_MACHINE_STATUS: Readonly<Record<string, string>> = {
  [MACHINE_RUNNING]: "RUNNING",
  [MACHINE_STOPPING]: "STOPPING",
  [MACHINE_STOPPED]: "STOPPED",
  [MACHINE_STARTING]: "STARTING",
};

export interface WorkspaceReading {
  readonly account: { readonly userId: string; readonly email: string };
  /** Every record of the account, the destroyed ones included. */
  readonly records: readonly WorkspaceRecord[];
  /** Every machine the account holds. */
  readonly machines: readonly Machine[];
  /** What each workspace that was asked answered, by its id. */
  readonly probes: ReadonlyMap<string, WorkspaceReachProbe>;
  /** The rows of what others shared with the account. */
  readonly shared: readonly UiWorkspaceEntry[];
  /** Whether what others shared with the account has been read at all. */
  readonly isSharedListingRead: boolean;
  /** Whether this tab is running the create of a workspace now. */
  readonly isCreating: (workspaceId: string) => boolean;
  /** Whether this tab is destroying a workspace now. */
  readonly isDestroying: (workspaceId: string) => boolean;
  /** Whether the workspace's row was last drawn as one the web cannot act
   * on. A poll in which the connector could not say where a workspace is
   * leaves it drawn so. */
  readonly wasRemote: (workspaceId: string) => boolean;
  /** Whether a workspace is applying an update, which takes its services
   * down: it does not answer then, and nothing is wrong with it. */
  readonly isUpdating: (workspaceId: string) => boolean;
  /** Which of a start and a restart this tab is running on the workspace's
   * machine now, or null: its workspace does not answer until it has
   * booted, and is being brought back, not unwell. */
  readonly bringingUp: (workspaceId: string) => RecoveryKind | null;
  /** The workspace's own apps as last read; none for one never read. */
  readonly appsOf: (workspaceId: string) => readonly UiWorkspaceApp[];
  /** Whether the workspace has said what its apps are since the tab opened. */
  readonly hasReadApps: (workspaceId: string) => boolean;
  /** Whether a read of the workspace's apps has gone unanswered. */
  readonly hasUnansweredAppsRead: (workspaceId: string) => boolean;
  /** Whether a sign-in handoff this tab ran at the workspace left this
   * browser without the owner's session there. */
  readonly hasFailedHandoff: (workspaceId: string) => boolean;
  /** The version of the workspace's wallpaper as last read; "" for none. */
  readonly wallpaperVersionOf: (workspaceId: string) => string;
}

export type RowHealth = "healthy" | "stuck" | "recovering";

export interface WorkspaceRows {
  readonly message: UiWorkspacesMessage;
  /** The health of each row that has a verdict, by workspace id. */
  readonly health: ReadonlyMap<string, RowHealth>;
  /** Which recovery each row that reads as recovering is in. */
  readonly recoveryKinds: ReadonlyMap<string, RecoveryKind>;
  /** The account's own workspaces this browser is the owner at. */
  readonly ownerIds: readonly string[];
  /** The account's own workspaces the web can act on, whatever each
   * answered. */
  readonly actableIds: readonly string[];
  /** The account's own workspaces with web access where a handoff would sign
   * this browser in as the account (`WorkspaceReachProbe.isHandoffDue`). */
  readonly handoffDueIds: readonly string[];
  /** The account's own workspaces the connector could not say the address
   * of. Nothing new is known of one, so what was last said of it stands. */
  readonly unreadIds: readonly string[];
}

/** Whether the connector says a claim is still making the machine. */
function isBeingClaimed(machine: Machine | undefined): boolean {
  return machine?.is_claim_running === true;
}

/** The workspaces of `reading` that are worth asking at their share address:
 * every active record but the ones being created, the bare ones, and the
 * Imbue Cloud ones whose machine is gone. */
export function workspacesToProbe(
  reading: Pick<WorkspaceReading, "records" | "machines" | "isCreating">,
): string[] {
  const machineById = new Map(
    reading.machines.map((machine) => [machine.agent_id, machine]),
  );
  return reading.records
    .filter((record) => {
      const machine = machineById.get(record.agent_id);
      return (
        record.state === ACTIVE_STATE &&
        !reading.isCreating(record.agent_id) &&
        !isBeingClaimed(machine) &&
        !isBareRecord(record) &&
        (machine !== undefined || !isImbueCloudRecord(record))
      );
    })
    .map((record) => record.agent_id);
}

/** Whether the workspace's apps are still to be read: they have not been,
 * and the workspace is one this browser reads them from, or may yet be. */
function isAwaitingApps(
  reading: WorkspaceReading,
  workspaceId: string,
  probe: WorkspaceReachProbe | undefined,
  isRunning: boolean,
): boolean {
  if (reading.hasReadApps(workspaceId)) return false;
  // Before a workspace has been asked, a running machine is one that may
  // answer as its owner's.
  if (probe === undefined) return isRunning;
  if (probe.state === "OWNER")
    return !reading.hasUnansweredAppsRead(workspaceId);
  // The handoff may yet make this browser the owner.
  return probe.isHandoffDue && !reading.hasFailedHandoff(workspaceId);
}

/** Where the row of a workspace the web cannot act on says it is. The home
 * page shows a `cloud` row's location as it stands, and an `other_device`
 * row's after "on". */
function remoteLocationOf(
  record: WorkspaceRecord,
  machine: Machine | undefined,
  isProbed: boolean,
): Pick<UiWorkspaceEntry, "remote_kind" | "location" | "provider_label"> {
  if (machine !== undefined)
    return {
      remote_kind: "cloud",
      provider_label: IMBUE_CLOUD_LABEL,
      location: MANAGED_FROM_DESKTOP_LOCATION,
    };
  if (!isProbed) return { remote_kind: "cloud", location: CHECKING_LOCATION };
  const ownCloud = ownCloudLabelOf(record);
  if (ownCloud !== null)
    return { remote_kind: "cloud", location: `on your ${ownCloud} account` };
  return {
    remote_kind: OTHER_DEVICE_REMOTE_KIND,
    location: hostingDeviceLabelOf(record),
  };
}

export function deriveWorkspaceRows(reading: WorkspaceReading): WorkspaceRows {
  const { account } = reading;
  const machineById = new Map(
    reading.machines.map((machine) => [machine.agent_id, machine]),
  );

  const rows: UiWorkspaceEntry[] = [];
  const health = new Map<string, RowHealth>();
  const recoveryKinds = new Map<string, RecoveryKind>();
  const ownerIds: string[] = [];
  const handoffDueIds: string[] = [];
  const unreadIds: string[] = [];
  const remoteStates: Record<string, { state: string }> = {};
  const destroyingIds: string[] = [];

  const owned = (
    id: string,
    name: string,
    record: WorkspaceRecord | undefined,
  ): UiWorkspaceEntry => ({
    id,
    name,
    accent: record?.color || DEFAULT_WORKSPACE_COLOR,
    host_id: record?.host_id ?? machineById.get(id)?.host_id ?? "",
    account: account.email,
    account_user_id: account.userId,
    is_owned: true,
  });

  for (const record of reading.records) {
    const id = record.agent_id;
    if (record.state !== ACTIVE_STATE) continue;
    const machine = machineById.get(id);
    if (reading.isCreating(id)) {
      rows.push({
        ...owned(id, record.display_name, record),
        provider_label: IMBUE_CLOUD_LABEL,
        create_attempt_state: "creating",
      });
      continue;
    }
    if (isBeingClaimed(machine)) {
      // Another tab or another browser is creating it: the row says so
      // under the record's name and colour, and is one this tab cannot
      // enter, as a workspace it knows only from its record is.
      rows.push({
        ...owned(id, record.display_name || machine?.host_name || "", record),
        provider_label: IMBUE_CLOUD_LABEL,
        create_attempt_state: "creating",
        is_remote: true,
      });
      continue;
    }
    if (isBareRecord(record)) continue;
    if (machine === undefined && isImbueCloudRecord(record)) continue;
    const probe = reading.probes.get(id);
    const apps = reading.appsOf(id);
    const wallpaperVersion = reading.wallpaperVersionOf(id);
    const base: UiWorkspaceEntry = {
      ...owned(id, record.display_name, record),
      ...(wallpaperVersion === ""
        ? {}
        : { wallpaper_version: wallpaperVersion }),
    };

    const isUnread = probe?.state === "UNKNOWN";
    if (
      probe?.state === "NO_WEB_ACCESS" ||
      (machine === undefined && probe === undefined) ||
      (isUnread && reading.wasRemote(id))
    ) {
      if (isUnread) unreadIds.push(id);
      remoteStates[id] = { state: "" };
      rows.push({
        ...base,
        apps: [...apps],
        is_remote: true,
        ...remoteLocationOf(record, machine, probe !== undefined),
      });
      continue;
    }

    const isRunning =
      machine === undefined || machine.status === MACHINE_RUNNING;
    if (reading.isDestroying(id)) destroyingIds.push(id);
    rows.push({
      ...base,
      ...(isAwaitingApps(reading, id, probe, isRunning)
        ? {}
        : { apps: [...apps] }),
      // A workspace with no machine here is started, stopped, restarted,
      // resized and removed from the desktop app. The row names the computer
      // that runs it; one on a cloud account of the user's own is on none.
      ...(machine === undefined
        ? {
            provider_label: "",
            supports_restart: false,
            ...(ownCloudLabelOf(record) === null
              ? {
                  remote_kind: OTHER_DEVICE_REMOTE_KIND,
                  location: hostingDeviceLabelOf(record),
                }
              : {}),
          }
        : { provider_label: IMBUE_CLOUD_LABEL }),
      supports_shutdown: machine !== undefined,
      liveness:
        machine === undefined
          ? ""
          : (LIVENESS_BY_MACHINE_STATUS[machine.status] ?? "UNKNOWN"),
      stop_kind: machine?.stop_kind ?? "",
    });
    if (probe === undefined) continue;
    // What a workspace that should answer and does not comes to. An update
    // takes it down while it is applied, and a start or a restart of this
    // tab's has not brought it up yet.
    const silent = (): RowHealth => {
      if (reading.isUpdating(id)) return "healthy";
      const kind = reading.bringingUp(id);
      if (kind === null) return "stuck";
      recoveryKinds.set(id, kind);
      return "recovering";
    };
    switch (probe.state) {
      case "OWNER":
        ownerIds.push(id);
        // The shell can be down behind a gateway that still answers.
        health.set(id, probe.isShellReady === false ? silent() : "healthy");
        break;
      case "NOT_ANSWERING":
        health.set(id, isRunning ? silent() : "healthy");
        break;
      case "NO_SESSION":
      case "NOT_OWNER":
      case "BROWSER_UNSUPPORTED":
        if (probe.isHandoffDue) handoffDueIds.push(id);
        health.set(id, "healthy");
        break;
      case "UNKNOWN":
        unreadIds.push(id);
        break;
    }
  }

  const liveRows = rows.filter(
    (row) => !(row.is_remote ?? false) && !row.create_attempt_state,
  );
  return {
    message: {
      type: "workspaces",
      account_id: account.userId,
      workspaces: [...rows, ...reading.shared],
      destroying_agent_ids: destroyingIds,
      restorable_workspace_ids: liveRows.flatMap((row) =>
        row.host_id ? [row.id, row.host_id] : [row.id],
      ),
      remote_workspace_states: remoteStates,
      workspace_count_by_account_id: { [account.userId]: rows.length },
      is_shared_listing_read: reading.isSharedListingRead,
    },
    health,
    recoveryKinds,
    ownerIds,
    actableIds: liveRows.map((row) => row.id),
    handoffDueIds,
    unreadIds,
  };
}
