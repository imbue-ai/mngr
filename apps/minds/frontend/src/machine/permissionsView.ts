// The Permissions tab's view of one workspace: every group, label, order and
// count, computed from the machine's snapshot, its catalog, and what the
// user's computer knows.

import type {
  CatalogService,
  MachineCatalog,
  MachineSnapshot,
  PermissionRequest,
  SnapshotOwnPermission,
} from "../platform/machine/operations";
import { accountLabel, compareAccountsForDisplay, compareText } from "./accounts";
import {
  findScope,
  grantedPermissionsOf,
  isExperimentalService,
  limitedUsesLeftOf,
  routeOf,
  scopeInfosOf,
  storedAccountsOf,
} from "./catalogReading";
import type { ScopeInfo } from "./catalogReading";
import { buildServiceSignIn } from "./credentialsForm";
import {
  buildDesktopEgressSetting,
  describeWhyDesktopEgressIsUnsupported,
  listWorkspaceDesktops,
  routesByServiceName,
} from "./desktopEgress";
import {
  parseFileSharingPermission,
  parseLegacyFileSharingPermission,
  parseRemoteExecutionPermission,
  parseWorkspacePermission,
} from "./ownPermissions";
import { describeImplicitPermissions, groupPermissionsByArea } from "./permissionAreas";
import type { ThisComputer } from "./thisComputer";
import type {
  AvailableConnection,
  FileSharingAccess,
  FolderSyncRow,
  PermissionConnection,
  PermissionScopePanel,
  SelfPermissionToggle,
  SharedPath,
  WaitingPermissionRequest,
  WorkspacePermissionsView,
} from "./views";
import { isCoveredByWildcard, isPermissionSwitchedOn } from "./wildcardPermission";
import { WORKSPACE_VERBS } from "./workspaceVerbs";

const FILE_SHARING_READ_LABEL = "read";
const FILE_SHARING_WRITE_LABEL = "read and write";

const REMOTE_EXECUTION_THIS_COMPUTER_LABEL = "This computer";
const REMOTE_EXECUTION_OTHER_DEVICE_DETAIL = "another device";

/** What the tab joins with the machine's own state. */
export interface PermissionsViewContext {
  thisComputer: ThisComputer;
  /** The grants this computer keeps for the workspace itself, or null when
   * the machine's snapshot holds them. */
  computerGrants: readonly SnapshotOwnPermission[] | null;
  /** How each shared folder's sync stands, as this computer reports it. */
  folderSyncs: readonly FolderSyncRow[];
  /** The pending requests of every workspace, most recent first. */
  requests: readonly PermissionRequest[];
  workspaceId: string;
  /** The display name of one of the user's workspaces, or null for one the app does not know. */
  workspaceNameOf: (workspaceId: string) => string | null;
  /** Whether the client the pane is drawn in has a browser to sign a
   * workspace in to a service with. */
  hasBrowserSignIn: boolean;
  /** Whether the client the pane is drawn in is one of the user's
   * computers, whether or not its device id is known yet. */
  hasComputer: boolean;
}

function buildScopePanel(
  info: ScopeInfo,
  granted: ReadonlySet<string>,
  limitedUsesLeft: ReadonlyMap<string, number>,
): PermissionScopePanel {
  return {
    scope: info.scope,
    heading: info.displayName,
    groups: groupPermissionsByArea(info).map((group) => ({
      heading: group.heading,
      toggles: group.permissions.map((classified) => {
        const isSwitchedOn = isPermissionSwitchedOn(granted, classified.permission);
        return {
          permission: classified.permission,
          label: classified.label,
          description: info.descriptionByPermissionName.get(classified.permission) ?? "",
          is_granted: isSwitchedOn,
          is_covered_by_wildcard: isCoveredByWildcard(granted, classified.permission),
          limited_uses_left: isSwitchedOn ? 0 : (limitedUsesLeft.get(classified.permission) ?? 0),
        };
      }),
    })),
    implicit_note: describeImplicitPermissions(info),
  };
}

/** A service's accounts for the nav: the stored ones first, then the ones
 * that only appear in its grants, each group as accounts are ordered
 * wherever they are shown. */
function sortedPanelAccounts(stored: readonly string[], granted: ReadonlySet<string>): string[] {
  const extra = [...granted].filter((account) => !stored.includes(account));
  return [...[...stored].sort(compareAccountsForDisplay), ...extra.sort(compareAccountsForDisplay)];
}

/** The accounts that hold a grant within any scope of one service. */
function grantedAccountsOf(snapshot: MachineSnapshot, infos: readonly ScopeInfo[]): Set<string> {
  const scopes = new Set(infos.map((info) => info.scope));
  return new Set(snapshot.grants.filter((grant) => scopes.has(grant.scope)).map((grant) => grant.account));
}

/** What an account was granted by choice across a service's scopes: the
 * scopes' handshakes are not counted. */
function grantedCount(snapshot: MachineSnapshot, infos: readonly ScopeInfo[], account: string): number {
  let count = 0;
  for (const info of infos) {
    const granted = grantedPermissionsOf(snapshot, info.scope, account);
    for (const implicit of info.implicitPermissionSchemas) granted.delete(implicit);
    count += granted.size;
  }
  return count;
}

interface ServiceConnections {
  connections: PermissionConnection[];
  available: AvailableConnection | null;
}

function connectionsOfService(
  service: CatalogService,
  snapshot: MachineSnapshot,
  computer: ThisComputer,
  hasBrowserSignIn: boolean,
): ServiceConnections {
  const infos = scopeInfosOf(service);
  const stored = storedAccountsOf(snapshot, service.name);
  const panelAccounts = sortedPanelAccounts(stored, grantedAccountsOf(snapshot, infos));
  const signIn = buildServiceSignIn(service, stored.length > 0, hasBrowserSignIn);
  const isExperimental = isExperimentalService(service);
  if (panelAccounts.length === 0)
    return {
      connections: [],
      available: {
        service_name: service.name,
        display_name: service.display_name,
        sign_in: signIn,
        is_experimental: isExperimental,
      },
    };
  const desktopEgress = buildDesktopEgressSetting(computer, snapshot, routeOf(snapshot, service.name));
  return {
    available: null,
    connections: panelAccounts.map((account) => ({
      service_name: service.name,
      display_name: service.display_name,
      account,
      account_label: accountLabel(account),
      is_connected: stored.includes(account),
      show_account_label: panelAccounts.length > 1,
      granted_count: grantedCount(snapshot, infos, account),
      scopes: infos.map((info) =>
        buildScopePanel(
          info,
          grantedPermissionsOf(snapshot, info.scope, account),
          limitedUsesLeftOf(snapshot, info.scope, account),
        ),
      ),
      sign_in: signIn,
      desktop_egress: desktopEgress,
      is_experimental: isExperimental,
    })),
  };
}

/** Which services are connected and which are offered. A panel exists for
 * every (service, account) pair that is stored or still holds a grant, so no
 * grant is out of sight; a service with no account at all is offered. The nav
 * reads services alphabetically, and within one its accounts as
 * `sortedPanelAccounts` orders them. */
export function buildConnections(
  snapshot: MachineSnapshot,
  catalog: MachineCatalog,
  computer: ThisComputer,
  hasBrowserSignIn: boolean,
): { connections: PermissionConnection[]; available: AvailableConnection[] } {
  const byService: { key: string; connections: PermissionConnection[] }[] = [];
  const available: AvailableConnection[] = [];
  for (const service of catalog.services) {
    if (service.scopes.length === 0) continue;
    const built = connectionsOfService(service, snapshot, computer, hasBrowserSignIn);
    if (built.available !== null) available.push(built.available);
    else byService.push({ key: service.display_name.toLowerCase(), connections: built.connections });
  }
  const byLabel = <T>(labelOf: (entry: T) => string) => (left: T, right: T) =>
    compareText(labelOf(left), labelOf(right));
  return {
    connections: byService.sort(byLabel((entry) => entry.key)).flatMap((entry) => entry.connections),
    available: available.sort(byLabel((entry) => entry.display_name.toLowerCase())),
  };
}

function fileSharingAccessLabel(access: FileSharingAccess): string {
  return access === "WRITE" ? FILE_SHARING_WRITE_LABEL : FILE_SHARING_READ_LABEL;
}

/** The Local files grants as rows: this computer's granted paths, and the
 * ones turned off that the policy still defines. A machine's policy also
 * holds what the user's other computers shared with it, which this one
 * neither serves nor can sync, so only this computer's are rows. A grant from
 * before grants named a desktop is a row while it is granted, because this
 * computer serves the path it names; it cannot be turned back on. */
export function buildFileSharingToggles(snapshot: MachineSnapshot, deviceId: string): SelfPermissionToggle[] {
  const rows: { path: string; access: FileSharingAccess; toggle: SelfPermissionToggle }[] = [];
  for (const own of snapshot.own_permissions) {
    const grant = parseFileSharingPermission(own.name);
    if (grant !== null && grant.deviceId === deviceId) {
      rows.push({
        path: grant.path,
        access: grant.access,
        toggle: {
          permission: own.name,
          label: grant.path,
          detail: fileSharingAccessLabel(grant.access),
          description: "",
          is_granted: own.is_granted,
          can_enable: own.is_defined,
        },
      });
      continue;
    }
    // CLEANUP: drop this branch once no policy carries a device-less file-sharing grant.
    const legacy = grant === null && own.is_granted ? parseLegacyFileSharingPermission(own.name) : null;
    if (legacy === null) continue;
    rows.push({
      path: legacy.path,
      access: legacy.access,
      toggle: {
        permission: own.name,
        label: legacy.path,
        detail: fileSharingAccessLabel(legacy.access),
        description: "",
        is_granted: true,
        can_enable: false,
      },
    });
  }
  return rows
    .sort((left, right) => compareText(left.path, right.path) || compareText(left.access, right.access))
    .map((row) => row.toggle);
}

/** A path with the home directory written as `~`, the way the user typed it. */
export function collapseHome(path: string, homeDirectory: string): string {
  if (homeDirectory !== "" && (path === homeDirectory || path.startsWith(`${homeDirectory}/`)))
    return `~${path.slice(homeDirectory.length)}`;
  return path;
}

/** The access each shared path is held at. A path can be held at both modes
 * at once, and write already implies read, so the wider wins. */
function widestAccessBySharedPath(grantedNames: readonly string[]): Map<string, FileSharingAccess> {
  const accessByPath = new Map<string, FileSharingAccess>();
  for (const name of grantedNames) {
    const grant = parseFileSharingPermission(name) ?? parseLegacyFileSharingPermission(name);
    if (grant === null) continue;
    if (grant.access === "WRITE" || !accessByPath.has(grant.path)) accessByPath.set(grant.path, grant.access);
  }
  return accessByPath;
}

/** The paths of this computer the machine's policy shares, in the order the
 * pane lists them. */
export function sharedPathsOf(snapshot: MachineSnapshot, deviceId: string): string[] {
  const granted = buildFileSharingToggles(snapshot, deviceId)
    .filter((toggle) => toggle.is_granted)
    .map((toggle) => toggle.permission);
  return [...widestAccessBySharedPath(granted).keys()].sort(compareText);
}

/** One row for each path this computer shares, whatever modes it is held at.
 * A path that was turned off is not a row: what the list shows is what is
 * shared. */
export function buildSharedPaths(
  snapshot: MachineSnapshot,
  computer: ThisComputer,
  folderSyncs: readonly FolderSyncRow[],
): SharedPath[] {
  const granted = buildFileSharingToggles(snapshot, computer.deviceId)
    .filter((toggle) => toggle.is_granted)
    .map((toggle) => toggle.permission);
  const accessByPath = widestAccessBySharedPath(granted);
  const syncByPath = new Map(folderSyncs.map((row) => [row.path, row]));
  return [...accessByPath.keys()].sort(compareText).map((path) => {
    const sync = syncByPath.get(path);
    return {
      path,
      path_label: collapseHome(path, computer.homeDirectory),
      access: accessByPath.get(path) ?? "READ",
      sync: sync?.sync ?? null,
      sync_overlap_warning: sync?.overlap_warning ?? "",
      sync_unavailable_reason: sync?.sync_unavailable_reason ?? "",
    };
  });
}

/** The This computer rows: one for each grant to run commands, on every
 * desktop. None can be turned back on from a page: granting goes through the
 * one dialog that carries the warning. Every desktop's grants are listed,
 * this one's first and each desktop's any-command grant ahead of its
 * programs, because any desktop may take away what the shared policy holds. */
export function buildRemoteExecutionToggles(snapshot: MachineSnapshot, deviceId: string): SelfPermissionToggle[] {
  const rows: { order: [number, string, number, string]; toggle: SelfPermissionToggle }[] = [];
  for (const own of snapshot.own_permissions) {
    if (!own.is_granted) continue;
    const grant = parseRemoteExecutionPermission(own.name);
    if (grant === null) continue;
    const isThisDevice = deviceId !== "" && grant.deviceId === deviceId;
    const deviceLabel = isThisDevice ? REMOTE_EXECUTION_THIS_COMPUTER_LABEL : grant.deviceId;
    const deviceDetail = isThisDevice ? "" : REMOTE_EXECUTION_OTHER_DEVICE_DETAIL;
    const isAnyCommand = grant.program === null;
    const programDetail = deviceDetail === "" ? deviceLabel : `${deviceLabel}, ${deviceDetail}`;
    rows.push({
      order: [isThisDevice ? 0 : 1, grant.deviceId, isAnyCommand ? 0 : 1, grant.program ?? ""],
      toggle: {
        permission: own.name,
        label: grant.program ?? deviceLabel,
        detail: isAnyCommand ? deviceDetail : programDetail,
        description: isAnyCommand
          ? "Agents in this workspace may run any command there, as you."
          : "Agents in this workspace may run this one program there, as you, with any arguments.",
        is_granted: true,
        can_enable: false,
      },
    });
  }
  return rows
    .sort(
      (left, right) =>
        left.order[0] - right.order[0] ||
        compareText(left.order[1], right.order[1]) ||
        left.order[2] - right.order[2] ||
        compareText(left.order[3], right.order[3]),
    )
    .map((row) => row.toggle);
}

/** The Other workspaces rows: the verbs granted, and the ones turned off that
 * the policy still defines. Rows follow the verbs' own order; a verb granted
 * for one workspace at a time gets a row for each, named by that workspace. */
export function buildWorkspaceToggles(
  snapshot: MachineSnapshot,
  workspaceNameOf: (workspaceId: string) => string | null,
): SelfPermissionToggle[] {
  const rows: { verbOrder: number; detailKey: string; toggle: SelfPermissionToggle }[] = [];
  for (const own of snapshot.own_permissions) {
    if (!own.is_granted && !own.is_defined) continue;
    const parsed = parseWorkspacePermission(own.name);
    if (parsed === null) continue;
    const verbOrder = WORKSPACE_VERBS.findIndex((verb) => verb.permission === parsed.verbPermission);
    const verb = WORKSPACE_VERBS[verbOrder];
    const target = parsed.targetWorkspaceId;
    const detail = target === null ? "All workspaces" : (workspaceNameOf(target) ?? target);
    rows.push({
      verbOrder,
      detailKey: detail.toLowerCase(),
      toggle: {
        permission: own.name,
        label: verb.displayName,
        detail,
        description: verb.description,
        is_granted: own.is_granted,
        can_enable: own.is_defined,
      },
    });
  }
  return rows
    .sort((left, right) => left.verbOrder - right.verbOrder || compareText(left.detailKey, right.detailKey))
    .map((row) => row.toggle);
}

/** What a pending request is called wherever one is listed, and the service
 * whose mark leads it. `catalog` is the catalog of the request's machine, or
 * null where none is held: a request for one of its services is then called
 * by its scope. `isClientAComputer` is whether the client that lists it is
 * one of the computers such a request can be for. */
export function requestTitleOf(
  request: Pick<PermissionRequest, "kind" | "payload">,
  catalog: MachineCatalog | null,
  isClientAComputer: boolean,
): { title: string; serviceName: string } {
  const payload = request.payload;
  switch (request.kind) {
    case "predefined": {
      const scope = typeof payload.scope === "string" ? payload.scope : "";
      const found = catalog === null ? null : findScope(catalog, scope);
      return found === null
        ? { title: scope, serviceName: "" }
        : { title: found.info.displayName, serviceName: found.service.name };
    }
    case "file-sharing":
      return { title: "Local files", serviceName: "" };
    case "workspace":
      return { title: "Other workspaces", serviceName: "" };
    case "accounts":
      return { title: "Device accounts", serviceName: "" };
    case "remote-execution":
      return { title: isClientAComputer ? "This computer" : "One of your computers", serviceName: "" };
    case "custom-service":
      // The domain, like everywhere else such a service is named. It has no
      // mark: it is a connection to a domain, not to a vendor.
      return { title: typeof payload.domain === "string" ? payload.domain : "", serviceName: "" };
    default:
      return { title: request.kind, serviceName: "" };
  }
}

/** The "Waiting on you" rows of one workspace, oldest first: the request an
 * agent has been blocked on longest leads. */
export function buildWaitingRequests(
  requests: readonly PermissionRequest[],
  workspaceId: string,
  catalog: MachineCatalog,
  isClientAComputer: boolean,
): WaitingPermissionRequest[] {
  return requests
    .filter((request) => request.workspace_id === workspaceId)
    .map((request) => {
      const { title, serviceName } = requestTitleOf(request, catalog, isClientAComputer);
      return { id: request.request_id, title, reason: request.rationale, service_name: serviceName };
    })
    .reverse();
}

/** The snapshot as the sections for a computer's own grants read it: with
 * this computer's list where it keeps one, and as the machine answered it
 * otherwise. */
export function withComputerGrants(
  snapshot: MachineSnapshot,
  computerGrants: readonly SnapshotOwnPermission[] | null,
): MachineSnapshot {
  return computerGrants === null ? snapshot : { ...snapshot, own_permissions: computerGrants };
}

export function buildPermissionsView(
  snapshot: MachineSnapshot,
  catalog: MachineCatalog,
  context: PermissionsViewContext,
): WorkspacePermissionsView {
  const computer = context.thisComputer;
  const { connections, available } = buildConnections(snapshot, catalog, computer, context.hasBrowserSignIn);
  const granting = withComputerGrants(snapshot, context.computerGrants);
  // Where each computer keeps its own grants, another computer's agreement
  // to send a service's requests out is its own to give, so a route offers
  // to add this computer alone.
  const offeredRoutes = context.computerGrants === null ? routesByServiceName(snapshot) : new Map<string, readonly string[]>();
  return {
    connections,
    available_connections: available,
    shared_paths: buildSharedPaths(granting, computer, context.folderSyncs),
    workspace_toggles: buildWorkspaceToggles(granting, context.workspaceNameOf),
    remote_execution_toggles: buildRemoteExecutionToggles(granting, computer.deviceId),
    is_remote_execution_enabled: computer.isCommandExecutionAllowed,
    desktops:
      describeWhyDesktopEgressIsUnsupported(computer, snapshot) === null
        ? listWorkspaceDesktops(computer.deviceId, offeredRoutes)
        : [],
    waiting_requests: buildWaitingRequests(context.requests, context.workspaceId, catalog, context.hasComputer),
    permissions_unavailable: false,
    can_share_files: computer.deviceId !== "",
    is_sync_supported: computer.isFolderSyncSupported,
    is_credential_store_shared: snapshot.is_store_shared,
  };
}
