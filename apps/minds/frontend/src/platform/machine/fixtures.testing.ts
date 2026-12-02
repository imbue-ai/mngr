// A machine's snapshot and catalog as a doorway or the backend answers them,
// and what a machine holds of the update of its own software, for the suites
// that read or draw them. Deliberately NOT named *.test.ts so
// vitest does not collect it.

import type {
  CatalogPermission,
  CatalogScope,
  CatalogService,
  MachineCatalog,
  MachineRequest,
  MachineSnapshot,
  MachineUpdate,
  MachineUpdateRun,
  PermissionRequest,
} from "./operations";

export function machineSnapshot(
  overrides: Partial<MachineSnapshot> = {},
): MachineSnapshot {
  return {
    catalog_version: "catalog-1",
    is_store_shared: true,
    policy_format: "CURRENT",
    accounts: [],
    grants: [],
    own_permissions: [],
    routes: [],
    ...overrides,
  };
}

export function catalogPermission(
  name: string,
  description: string | null = null,
  isImplicit = false,
): CatalogPermission {
  return { name, description, is_implicit: isImplicit };
}

export function catalogScope(overrides: Partial<CatalogScope> = {}): CatalogScope {
  return {
    scope: "slack-api",
    display_name: "Slack",
    description: null,
    permissions: [
      { name: "slack-chat-read", description: "Read messages", is_implicit: false },
      { name: "slack-chat-write", description: null, is_implicit: false },
    ],
    ...overrides,
  };
}

export function catalogService(
  overrides: Partial<CatalogService> = {},
): CatalogService {
  return {
    name: "slack",
    display_name: "Slack",
    kind: "BUILT_IN",
    scopes: [catalogScope()],
    sign_in: {
      is_browser_supported: true,
      is_system_browser_supported: false,
      credential_fields: [],
    },
    registration: null,
    ...overrides,
  };
}

/** A service connected by typing credentials in: AWS. */
export function awsCatalogService(
  overrides: Partial<CatalogService> = {},
): CatalogService {
  return catalogService({
    name: "aws",
    display_name: "AWS",
    scopes: [
      catalogScope({
        scope: "aws-api",
        display_name: "AWS",
        permissions: [{ name: "aws-s3", description: null, is_implicit: false }],
      }),
    ],
    sign_in: {
      is_browser_supported: false,
      is_system_browser_supported: false,
      credential_fields: ["access-key-id", "secret-access-key"],
    },
    ...overrides,
  });
}

export function machineCatalog(
  services: readonly CatalogService[] = [catalogService()],
  version = "catalog-1",
): MachineCatalog {
  return { version, services };
}

/** A pending request as the machine that keeps it answers it. */
export function machineRequest(
  overrides: Partial<MachineRequest> = {},
): MachineRequest {
  return {
    request_id: "req-1",
    agent_id: "agent-chat",
    kind: "predefined",
    payload: { scope: "slack-api", permissions: ["slack-chat-read"] },
    rationale: "I need to read the channel.",
    created_at: "2026-11-25T11:00:00.000Z",
    devices: null,
    ...overrides,
  };
}

export function permissionRequest(
  overrides: Partial<PermissionRequest> = {},
): PermissionRequest {
  return {
    request_id: "req-1",
    workspace_id: "agent-" + "c".repeat(8),
    workspace_name: "alpha",
    workspace_accent: "#0b292b",
    agent_id: "agent-" + "d".repeat(8),
    kind: "predefined",
    payload: { scope: "slack-api", permissions: ["slack-chat-read"] },
    rationale: "I need to read the channel.",
    created_at: "2026-11-28T00:54:44.270Z",
    refusal_notice: null,
    is_kept_on_machine: false,
    ...overrides,
  };
}

/** What a machine on 0.2.0 that never ran an update holds of its update. */
export function machineUpdate(
  overrides: Partial<MachineUpdate> = {},
): MachineUpdate {
  return {
    installed_version: "0.2.0",
    activity: "IDLE",
    last_run: null,
    ...overrides,
  };
}

/** The run that took such a machine from 0.2.0 to 0.3.0. */
export function machineUpdateRun(
  overrides: Partial<MachineUpdateRun> = {},
): MachineUpdateRun {
  return {
    target_version: "0.3.0",
    from_version: "0.2.0",
    channel: "stable",
    started_at: "2026-12-01T10:20:00Z",
    finished_at: "2026-12-01T10:21:10Z",
    outcome: "UPDATED",
    reason: null,
    is_way_back_kept: true,
    log_tail: "Setting up the new version ...\n",
    ...overrides,
  };
}
