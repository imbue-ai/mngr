// Shared fixtures for the Permissions model and view suites: the view shapes
// the pane draws, and a backend that answers what the pane reads.
// Deliberately NOT named *.test.ts so vitest does not collect it, the same
// rule src/testing.ts follows.

import type {
  AvailableConnection,
  DesktopEgressSetting,
  FolderSyncRow,
  PathSync,
  PermissionConnection,
  ServiceSignIn,
  SharedPath,
  WorkspaceDesktop,
  WorkspacePermissionsView,
} from "../machine/views";
import { machineCatalog, machineSnapshot } from "../platform/machine/fixtures.testing";
import type {
  MachineCatalog,
  MachineSnapshot,
  PermissionRequest,
  SnapshotOwnPermission,
} from "../platform/machine/operations";
import { desktopEgressMode, thisComputerDeviceId } from "./desktopEgressRoute";
import type { RequestResult } from "./errors";
import type { PermissionsPresenter } from "./workspacePermissions";

/** A two-way sync, up and running. */
export function pathSync(overrides: Partial<PathSync> = {}): PathSync {
  return {
    activity: "ACTIVE",
    state: "SYNCED",
    message: "",
    direction: "BOTH",
    conflict: "NEWER",
    workspace_path: "~/synced_folders/home/me/notes",
    bytes_done: 0,
    bytes_total: 0,
    ...overrides,
  };
}

/** One shared-path row: ~/notes, readable, not synced. */
export function sharedPath(overrides: Partial<SharedPath> = {}): SharedPath {
  return {
    path: "/home/me/notes",
    path_label: "~/notes",
    access: "READ",
    sync: null,
    ...overrides,
  };
}

export const BROWSER_SIGN_IN: ServiceSignIn = {
  is_browser_supported: true,
  credential_parameters: [],
  is_account_name_required: false,
  is_browser_sign_in_missing: false,
};

/** A browser sign-in that takes a pasted token as well. */
export function tokenSignIn(overrides: Partial<ServiceSignIn> = {}): ServiceSignIn {
  return { ...BROWSER_SIGN_IN, credential_parameters: [{ name: "token", label: "Token" }], ...overrides };
}

export function credentialsSignIn(overrides: Partial<ServiceSignIn> = {}): ServiceSignIn {
  return {
    is_browser_supported: false,
    credential_parameters: [
      { name: "access-key-id", label: "Access key id" },
      { name: "secret-access-key", label: "Secret access key" },
    ],
    is_account_name_required: false,
    is_browser_sign_in_missing: false,
    ...overrides,
  };
}

/** The setting of a workspace that runs on this computer: not offered at all. */
export const DESKTOP_EGRESS_UNSUPPORTED: DesktopEgressSetting = {
  is_supported: false,
  mode: "OFF",
  route: ["self"],
};

/** The desktops a route can name: this computer, then two others some route
 * of the workspace already names. */
export const DESKTOPS: WorkspaceDesktop[] = [
  { device_id: "host-here", is_this_computer: true },
  { device_id: "host-office", is_this_computer: false },
  { device_id: "host-studio", is_this_computer: false },
];

/** The setting of a remote workspace: offered, and on the given route (off
 * unless one is given). The mode follows the route as seen from this
 * computer, as the server's does. */
export function desktopEgress(route: string[] = ["self"]): DesktopEgressSetting {
  return { is_supported: true, mode: desktopEgressMode(route, thisComputerDeviceId(DESKTOPS)), route };
}

export function slackConnection(overrides: Partial<PermissionConnection> = {}): PermissionConnection {
  return {
    sign_in: BROWSER_SIGN_IN,
    desktop_egress: DESKTOP_EGRESS_UNSUPPORTED,
    is_experimental: false,
    service_name: "slack",
    display_name: "Slack",
    account: "",
    account_label: "Default account",
    is_connected: true,
    show_account_label: false,
    granted_count: 1,
    scopes: [
      {
        scope: "slack-api",
        heading: "Slack",
        groups: [
          {
            heading: "Chat",
            toggles: [
              {
                permission: "slack-chat-read",
                label: "Read chat",
                description: "Read messages",
                is_granted: false,
                is_covered_by_wildcard: false,
                limited_uses_left: 0,
              },
              {
                permission: "slack-chat-write",
                label: "Post messages",
                description: "",
                is_granted: true,
                is_covered_by_wildcard: false,
                limited_uses_left: 0,
              },
            ],
          },
        ],
        implicit_note: "",
      },
    ],
    ...overrides,
  };
}

/** A Slack connection whose account holds the wildcard: every switch of the
 * scope is on, the ones named after it covered by it. */
export function slackConnectionUnderWildcard(
  coveredPermissions: readonly string[] = ["slack-chat-read", "slack-chat-write"],
  overrides: Partial<PermissionConnection> = {},
): PermissionConnection {
  const toggle = (permission: string, label: string, isCoveredByWildcard: boolean) => ({
    permission,
    label,
    description: "",
    is_granted: true,
    is_covered_by_wildcard: isCoveredByWildcard,
    limited_uses_left: 0,
  });
  return slackConnection({
    scopes: [
      {
        scope: "slack-api",
        heading: "Slack",
        groups: [
          { heading: "Full access", toggles: [toggle("any", "Everything (unrestricted)", false)] },
          { heading: "Chat", toggles: coveredPermissions.map((permission) => toggle(permission, permission, true)) },
        ],
        implicit_note: "",
      },
    ],
    ...overrides,
  });
}

export function awsConnection(overrides: Partial<PermissionConnection> = {}): PermissionConnection {
  return slackConnection({
    service_name: "aws",
    display_name: "AWS",
    sign_in: credentialsSignIn({ is_account_name_required: true }),
    ...overrides,
  });
}

export function awsAvailable(overrides: Partial<ServiceSignIn> = {}): AvailableConnection {
  return { service_name: "aws", display_name: "AWS", sign_in: credentialsSignIn(overrides), is_experimental: false };
}

/** A catalog service with no account yet, connected through the browser. */
export function browserAvailable(serviceName: string, displayName: string): AvailableConnection {
  return { service_name: serviceName, display_name: displayName, sign_in: BROWSER_SIGN_IN, is_experimental: false };
}

/** GitHub with no account yet: signed in to through the browser, or connected with a token. */
export function githubAvailable(overrides: Partial<ServiceSignIn> = {}): AvailableConnection {
  return { service_name: "github", display_name: "GitHub", sign_in: tokenSignIn(overrides), is_experimental: false };
}

/** A connected GitHub account: its service signs in through the browser, or takes a token. */
export function githubConnection(overrides: Partial<PermissionConnection> = {}): PermissionConnection {
  return slackConnection({ service_name: "github", display_name: "GitHub", sign_in: tokenSignIn(), ...overrides });
}

/** An experimental connector's service with no account yet: Strava. */
export function stravaAvailable(): AvailableConnection {
  return { ...browserAvailable("strava", "Strava"), is_experimental: true };
}

export function permissionsView(overrides: Partial<WorkspacePermissionsView> = {}): WorkspacePermissionsView {
  return {
    connections: [slackConnection()],
    available_connections: [browserAvailable("notion", "Notion")],
    shared_paths: [],
    workspace_toggles: [],
    remote_execution_toggles: [],
    is_remote_execution_enabled: false,
    desktops: [],
    waiting_requests: [],
    permissions_unavailable: false,
    can_share_files: true,
    is_sync_supported: true,
    is_credential_store_shared: true,
    ...overrides,
  };
}

/** The member a test's snapshot carries the view it wants drawn under. */
const SHOWN_VIEW_MEMBER = "shown_view";

/** A snapshot that stands for a machine the pane is to draw `view` for.
 *
 * A suite about the pane's own behaviour (its writes, its sections, its
 * markup) says what the pane shows as a view, and has no use for the
 * snapshot that would compute it. Such a suite hands the model
 * `presentShownView`, and answers each read and write of the machine with
 * the snapshot that shows the view it wants next. What computes a view from a
 * real snapshot is tested where it lives (`src/machine/permissionsView.ts`). */
export function snapshotShowing(view: WorkspacePermissionsView): MachineSnapshot {
  return { ...machineSnapshot(), [SHOWN_VIEW_MEMBER]: view } as MachineSnapshot;
}

/** The presenter of a suite that says what the pane shows as views: the view
 * the snapshot was made to show (`snapshotShowing`). */
export const presentShownView: PermissionsPresenter = (snapshot) => {
  const view = (snapshot as unknown as Record<string, unknown>)[SHOWN_VIEW_MEMBER];
  if (view === undefined) throw new Error("This snapshot was not made with snapshotShowing.");
  return view as WorkspacePermissionsView;
};

/** Who this computer says it is. */
export interface ThisComputerAnswer {
  device_id: string;
  hostname: string;
  home_dir: string;
  is_command_execution_enabled: boolean;
  is_folder_sync_supported: boolean;
}

/** A computer with no device id, on which agents may run no commands. */
export function thisComputerAnswer(overrides: Partial<ThisComputerAnswer> = {}): ThisComputerAnswer {
  return {
    device_id: "",
    hostname: "this-computer",
    home_dir: "/home/me",
    is_command_execution_enabled: false,
    is_folder_sync_supported: true,
    ...overrides,
  };
}

/** What the pane reads besides the machine's snapshot. */
export interface PaneReads {
  catalog?: MachineCatalog;
  thisComputer?: ThisComputerAnswer;
  /** How this computer's folder syncs stand. */
  folderSyncs?: { rows?: FolderSyncRow[] };
  /** The pending requests of every workspace, most recent first. */
  requests?: PermissionRequest[];
  /** The grants this computer keeps for the workspace itself; none, as for a
   * machine whose policy holds them, when left out. */
  computerGrants?: SnapshotOwnPermission[] | null;
}

/** The routes the pane of workspace `agentId` reads and writes through, on a
 * backend whose machines run no doorway (`platformOverJson`). */
export function paneRoutes(agentId: string) {
  const machine = `/ui/api/workspaces/${agentId}/machine`;
  return {
    snapshot: `${machine}/snapshot`,
    catalog: `${machine}/catalog`,
    folderSyncs: `/ui/api/workspaces/${agentId}/folder-syncs`,
    thisComputer: "/ui/api/this-computer",
    requests: "/ui/api/requests",
    toggle: `${machine}/policy/toggle`,
    grant: `${machine}/policy/grant`,
    revoke: `${machine}/policy/revoke`,
    route: `${machine}/policy/route`,
    addCredentials: `${machine}/credentials/add`,
    clearCredentials: `${machine}/credentials/clear`,
    checkCredentials: `${machine}/credentials/check`,
    signIn: `${machine}/credentials/sign-in`,
    cancelSignIn: `${machine}/credentials/sign-in/cancel`,
    registerService: `${machine}/services/register`,
    removeService: `${machine}/services/remove`,
    sharePath: `${machine}/device-grants/share-path`,
    stopSharingPath: `${machine}/device-grants/stop-sharing-path`,
    setOwnPermission: `${machine}/device-grants/set-own-permission`,
    routeAgreement: `${machine}/device-grants/route-agreement`,
    deviceGrants: `${machine}/device-grants`,
  };
}

/** Answer one of the pane's reads other than the snapshot. Null for any other
 * request, which the suite answers itself. */
export function answerPaneRead(url: string, agentId: string, reads: PaneReads = {}): RequestResult | null {
  const routes = paneRoutes(agentId);
  const ok = (body: unknown): RequestResult => ({ ok: true, status: 200, body });
  if (url === routes.catalog) return ok(reads.catalog ?? machineCatalog());
  if (url.split("?")[0] === routes.folderSyncs) return ok(reads.folderSyncs ?? { rows: [] });
  if (url === routes.thisComputer) return ok(reads.thisComputer ?? thisComputerAnswer());
  if (url === routes.requests) return ok({ requests: reads.requests ?? [] });
  if (url === routes.deviceGrants) return ok({ own_permissions: reads.computerGrants ?? null });
  return null;
}
