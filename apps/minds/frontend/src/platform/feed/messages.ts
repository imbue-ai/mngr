// Curated view over the generated wire types (src/generated/ui.ts).
//
// json-schema-to-typescript emits structurally-duplicated `Foo1` interfaces
// where a model is referenced from several parents; this module re-exports
// the canonical names once and defines the discriminated server-message
// union the channel dispatches on and the frame it sends. The generated file
// remains the source of truth for shapes. Three things are added here that
// no backend composes: what a workspace's machine says of its own software in
// the workspace's update row, which this front end reads from the machine,
// the quiet hours in force for a workspace in that row, which it reads from
// the workspace, and a workspace row's word that its card offers no restart.

import type {
  NotificationDestination,
  UiAccountEntry,
  UiAccountsMessage,
  UiBootstrap,
  UiBringAppToFrontMessage,
  UiClientStateMessage,
  UiDeviceResourcesMessage,
  UiDiscoveryHealthMessage,
  UiEnvironmentMessage,
  UiHealthMessage,
  UiHelloMessage,
  UiNotificationEntry,
  UiNotificationsMessage,
  UiOpenHelpMessage,
  UiProvidersMessage,
  UiReloadMessage,
  UiRequestsMessage,
  UiRouteAccountResponse,
  UiSnapshot,
  UiSwitchAccountRequest,
  UiSwitchAccountResponse,
  UiWorkspaceEntry as BackendWorkspaceEntry,
  UiWorkspaceRefreshMessage,
  UiWorkspaceStoppedMessage,
  UiWorkspaceAutoUpdateOverride,
  UiWorkspaceUpdate as BackendWorkspaceUpdate,
  UiWorkspaceUpdateFacts,
  UiWorkspaceUpdateFactsMessage,
  UiWorkspaceUpdatesMessage as BackendWorkspaceUpdatesMessage,
  UiWorkspacesMessage as BackendWorkspacesMessage,
  UpdateActivity,
  UpdateAvailability,
  UpdateUnknownReason,
  UpdateVerdict,
  WorkspaceAutoUpdateMode,
} from "../../generated/ui";
import type { MachineUpdateRow } from "../workspace/machineUpdateRow";
import type { QuietHoursRow } from "../workspace/ownQuietHours";

/** One row of the workspace list. `supports_restart` is false on the row of
 * a workspace whose machine this client cannot restart, so that its card
 * offers no restart; a row that leaves it out says nothing of it. */
type UiWorkspaceEntry = BackendWorkspaceEntry & {
  supports_restart?: boolean;
};

type UiWorkspacesMessage = Omit<BackendWorkspacesMessage, "workspaces"> & {
  workspaces: UiWorkspaceEntry[];
};

/** One workspace's update row. `machine` is what the workspace's machine
 * said of its own software, beside `kernel`: null or absent for a machine
 * that was not read. `quiet_hours` are the hours in force for the
 * workspace, as its own update settings hold them: null or absent for a
 * workspace that holds none. */
type UiWorkspaceUpdate = BackendWorkspaceUpdate & {
  machine?: MachineUpdateRow | null;
  quiet_hours?: QuietHoursRow | null;
};

type UiWorkspaceUpdatesMessage = Omit<
  BackendWorkspaceUpdatesMessage,
  "updates"
> & { updates: { [workspaceId: string]: UiWorkspaceUpdate } };

export type {
  NotificationDestination,
  UiAccountEntry,
  UiAccountsMessage,
  UiBootstrap,
  UiBringAppToFrontMessage,
  UiDeviceResourcesMessage,
  UiDiscoveryHealthMessage,
  UiEnvironmentMessage,
  UiHealthMessage,
  UiHelloMessage,
  UiNotificationEntry,
  UiNotificationsMessage,
  UiOpenHelpMessage,
  UiProvidersMessage,
  UiReloadMessage,
  UiRequestsMessage,
  UiRouteAccountResponse,
  UiSnapshot,
  UiSwitchAccountRequest,
  UiSwitchAccountResponse,
  UiWorkspaceEntry,
  UiWorkspaceRefreshMessage,
  UiWorkspaceStoppedMessage,
  UiWorkspaceAutoUpdateOverride,
  UiWorkspaceUpdate,
  UiWorkspaceUpdateFacts,
  UiWorkspaceUpdateFactsMessage,
  UiWorkspaceUpdatesMessage,
  UiWorkspacesMessage,
  UpdateActivity,
  UpdateAvailability,
  UpdateUnknownReason,
  UpdateVerdict,
  WorkspaceAutoUpdateMode,
};

// pydantic emits literal-defaulted `type` fields as optional in JSON Schema,
// so the generated interfaces have `type?`. The wire always carries the
// field; require it here so the union discriminates properly.
type Framed<M, T extends string> = Omit<M, "type"> & { type: T };

export type UiServerMessage =
  | Framed<UiHelloMessage, "hello">
  | Framed<UiWorkspacesMessage, "workspaces">
  | Framed<UiAccountsMessage, "accounts">
  | Framed<UiProvidersMessage, "providers">
  | Framed<UiRequestsMessage, "requests">
  | Framed<UiNotificationsMessage, "notifications">
  | Framed<UiHealthMessage, "health">
  | Framed<UiDiscoveryHealthMessage, "discovery_health">
  | Framed<UiWorkspaceUpdateFactsMessage, "workspace_update_facts">
  | Framed<UiEnvironmentMessage, "environment">
  | Framed<UiDeviceResourcesMessage, "device_resources">
  | Framed<UiWorkspaceStoppedMessage, "workspace_stopped">
  | Framed<UiOpenHelpMessage, "open_help">
  | Framed<UiWorkspaceRefreshMessage, "workspace_refresh">
  | Framed<UiReloadMessage, "reload_ui">
  | Framed<UiBringAppToFrontMessage, "bring_app_to_front">;

// pydantic emits defaulted fields as optional, but the client always sends
// every field of this frame; requiring them makes dropping one a compile error.
export type UiClientMessage = Required<UiClientStateMessage>;

/** Parse one channel frame; null for frames that are not a known server message. */
export function parseServerMessage(raw: string): UiServerMessage | null {
  let data: unknown;
  try {
    data = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof data !== "object" || data === null) return null;
  const type = (data as { type?: unknown }).type;
  if (typeof type !== "string") return null;
  switch (type) {
    case "hello":
    case "workspaces":
    case "accounts":
    case "providers":
    case "requests":
    case "notifications":
    case "health":
    case "discovery_health":
    case "workspace_update_facts":
    case "environment":
    case "device_resources":
    case "workspace_stopped":
    case "open_help":
    case "workspace_refresh":
    case "reload_ui":
    case "bring_app_to_front":
      return data as UiServerMessage;
    default:
      // Tolerant policy: unknown types are ignored, mirroring the embed
      // contract's stance (forward compatibility for additive changes).
      return null;
  }
}

/** A row's `remote_kind` for a workspace that runs on another install of the
 * user's: that install alone starts, stops, restarts, resizes and removes it. */
export const OTHER_DEVICE_REMOTE_KIND = "other_device";
