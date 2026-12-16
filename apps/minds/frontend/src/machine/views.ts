// The shapes the permission pages and the request dialogs draw. The functions
// of this directory compute them from a machine's snapshot, its catalog and
// what the user's computer knows; the views draw them as they are.

import type { ErrorRemedy } from "../generated/ui";

export type FileSharingAccess = "READ" | "WRITE";

export type FolderSyncConflict = "NEWER" | "THIS_COMPUTER" | "WORKSPACE";
export type FolderSyncDirection = "BOTH" | "TO_WORKSPACE";
export type FolderSyncActivity = "ACTIVE" | "INACTIVE" | "DISCARDED";
export type FolderSyncState =
  | "STARTING"
  | "RESTARTING"
  | "SYNCING"
  | "SYNCED"
  | "RECONNECTING"
  | "DEACTIVATING"
  | "DISCARDING"
  | "STOPPED"
  | "UNKNOWN"
  | "FAILED";

/** What this computer knows about syncing one shared path. `state` describes
 * the running process and only means something while `activity` is ACTIVE. */
export interface PathSync {
  activity?: FolderSyncActivity;
  bytes_done?: number;
  bytes_total?: number;
  conflict: FolderSyncConflict;
  direction: FolderSyncDirection;
  is_local_deletion_blocked?: boolean;
  message: string;
  /** The last large change the sync carried, or empty. */
  notice?: string;
  state: FolderSyncState;
  workspace_path: string;
}

/** One shared path's sync, as this computer reports it. */
export interface FolderSyncRow {
  path: string;
  sync?: PathSync | null;
  overlap_warning?: string;
  /** Why the folder cannot be synced; absent or empty when it can. */
  sync_unavailable_reason?: string;
}

/** One value a service's credentials form asks for. */
export interface CredentialParameter {
  name: string;
  label: string;
}

/** How the next account of a service is connected. */
export interface ServiceSignIn {
  is_browser_supported: boolean;
  /** One labelled input for each value to type. Beside a browser sign-in they
   * are the other way to connect the service. Empty when the service takes
   * no typed value, and when nothing can be asked for at all. */
  credential_parameters: CredentialParameter[];
  /** Whether typed credentials also need a name for the account they create. */
  is_account_name_required: boolean;
  /** Whether the service is signed in to through a browser, and the client
   * the page is drawn in has none to sign in with. Such a service is
   * connected by typing its credentials in where it takes any, and not at
   * all otherwise. */
  is_browser_sign_in_missing: boolean;
}

export type DesktopEgressMode = "OFF" | "ON" | "CUSTOM";

/** Where one service's requests from the workspace leave from. */
export interface DesktopEgressSetting {
  is_supported: boolean;
  mode: DesktopEgressMode;
  route: string[];
}

/** One of the user's desktops a route can name. */
export interface WorkspaceDesktop {
  device_id: string;
  is_this_computer: boolean;
}

export interface PermissionToggle {
  permission: string;
  label: string;
  description: string;
  /** Whether its switch is on: held itself, or covered by the scope's wildcard. */
  is_granted: boolean;
  /** Whether the scope's wildcard is held over it. Turning it off then grants
   * every other permission of the scope in the wildcard's place. */
  is_covered_by_wildcard: boolean;
  /** How many more requests "Allow once" answers let through for a
   * permission that is off; 0 where there is none, and for one that is on,
   * which needs none. */
  limited_uses_left: number;
}

export interface PermissionToggleGroup {
  heading: string;
  toggles: PermissionToggle[];
}

export interface PermissionScopePanel {
  scope: string;
  heading: string;
  groups: PermissionToggleGroup[];
  /** What every grant under the scope carries without a toggle of its own;
   * "" when the scope has nothing implicit. */
  implicit_note: string;
}

/** One connection: a (service, account) pair with its toggle panels. */
export interface PermissionConnection {
  service_name: string;
  display_name: string;
  account: string;
  account_label: string;
  /** False for an account that only appears in the machine's grants. */
  is_connected: boolean;
  show_account_label: boolean;
  granted_count: number;
  scopes: PermissionScopePanel[];
  sign_in: ServiceSignIn;
  desktop_egress: DesktopEgressSetting;
  is_experimental: boolean;
}

/** A service with no account yet, offered by Add connection. */
export interface AvailableConnection {
  service_name: string;
  display_name: string;
  sign_in: ServiceSignIn;
  is_experimental: boolean;
}

/** One grant for a computer's own feature or for the Studio API, as a row. */
export interface SelfPermissionToggle {
  permission: string;
  label: string;
  detail: string;
  description: string;
  is_granted: boolean;
  /** Whether it can be turned back on: the policy still defines it. */
  can_enable: boolean;
}

/** One row of Local files: a path on this computer an agent may reach. */
export interface SharedPath {
  path: string;
  path_label: string;
  access: FileSharingAccess;
  sync?: PathSync | null;
  sync_overlap_warning?: string;
  sync_unavailable_reason?: string;
}

/** A failure as a page shows it. */
export interface FailureNotice {
  message: string;
  detail: string;
  remedy: ErrorRemedy | null;
}

/** One "Waiting on you" row. */
export interface WaitingPermissionRequest {
  id: string;
  title: string;
  reason: string;
  /** The service whose mark leads the row; "" for the kinds that have none. */
  service_name: string;
}

/** Everything the Permissions tab draws for one workspace. */
export interface WorkspacePermissionsView {
  connections: PermissionConnection[];
  available_connections: AvailableConnection[];
  shared_paths: SharedPath[];
  workspace_toggles: SelfPermissionToggle[];
  remote_execution_toggles: SelfPermissionToggle[];
  /** Whether agents may run commands on this computer at all. */
  is_remote_execution_enabled: boolean;
  /** The desktops a route can name; empty where no route can be set. */
  desktops: WorkspaceDesktop[];
  waiting_requests: WaitingPermissionRequest[];
  permissions_unavailable: boolean;
  unavailable_notice?: FailureNotice | null;
  /** False on a computer with no device id, which cannot share its files. */
  can_share_files: boolean;
  is_sync_supported: boolean;
  /** Whether signing an account out here signs it out of every workspace on this computer. */
  is_credential_store_shared: boolean;
}

/** One permission a grant dialog offers. */
export interface PermissionGrantRow {
  permission: string;
  label: string;
  description: string;
  is_wildcard: boolean;
}

export interface PermissionGrantGroup {
  heading: string;
  rows: PermissionGrantRow[];
}

export interface PermissionAccountChoice {
  value: string;
  label: string;
  hint: string;
  /** Picking this account has to establish credentials before the grant applies. */
  is_credential_setup_needed: boolean;
  /** Picking this account also requires the user to name it. */
  is_account_name_needed: boolean;
  /** The machine holds the account (usable or stale). False for "Add account"
   * and for an account the agent asked for that is not connected. */
  is_stored: boolean;
}

/** The credential form shown while an account that needs credentials is
 * selected. An empty `parameters` means nothing can be asked for: the dialog
 * shows `message` as an error and offers no Approve. */
export interface ManualCredentialsPrompt {
  parameters: CredentialParameter[];
  message: string;
  /** The agent's note on where to find the credentials; its words, not ours. */
  instructions?: string | null;
}

/** What approving a request with its proxy on does to the service's route. */
export interface RequestedProxy {
  /** The route the service will then have: this computer, then its route now. */
  resulting_route: string[];
  desktops: WorkspaceDesktop[];
}

export interface PredefinedPermissionDetail {
  kind: "predefined";
  request_id: string;
  agent_id: string;
  ws_name: string;
  rationale: string;
  scope: string;
  display_name: string;
  /** The service whose mark leads the dialog. */
  service_name: string;
  is_experimental: boolean;
  permission_groups: PermissionGrantGroup[];
  implicit_note: string;
  checked_permissions: string[];
  account_choices: PermissionAccountChoice[];
  selected_account_value: string;
  new_account_value: string;
  wildcard_permission: string;
  is_browser_auth_supported: boolean;
  is_system_browser_login_supported: boolean;
  /** Whether adding an account to a connected service opens the user's own
   * browser too: only where that sign-in asks which account to use. */
  is_system_browser_add_account_supported: boolean;
  manual_credentials: ManualCredentialsPrompt | null;
  proxy: RequestedProxy | null;
}

export type DomainWarning =
  "unreachable" | "local_name" | "ip_address" | "lookalike";

export interface CustomServicePermissionDetail {
  kind: "custom_service";
  request_id: string;
  agent_id: string;
  ws_name: string;
  domain: string;
  /** Whether the machine already has the service. Approving then connects
   * the workspace to it as it is. */
  is_already_registered: boolean;
  domain_warning: DomainWarning | null;
  /** The origin the connection covers, scheme included. */
  base_api_url: string;
  login_url: string | null;
  is_system_browser_login_supported: boolean;
  /** Whether the sign-in captures what the service's own website ends up holding. */
  is_capture_login: boolean;
  /** The header line a pasted token is sent as; null when no token is typed in. */
  credential_header: string | null;
  /** Why the client the dialog is drawn in cannot connect the service at
   * all, or null when it can. The dialog then offers no Approve. */
  unconnectable_reason: string | null;
  rationale: string;
  proxy: RequestedProxy | null;
}

export interface UnknownScopeDetail {
  kind: "unknown_scope";
  request_id: string;
  scope: string;
}
