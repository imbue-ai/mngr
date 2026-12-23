// Settings, and the requests, notifications and help the shell floats over a page.

import type { UiClientPermissions, UiMasterPasswordStatus, UiSnapshot, UpdateAvailability } from "../../../generated/ui";
import type { DeviceResourceView } from "../../../generated/ui";
import type { UpdateState } from "../../../electron-bridge";
import type {
  AccountsPermissionDetail,
  FileSharingPermissionDetail,
  RemoteExecutionPermissionDetail,
  WorkspacePermissionDetail,
} from "../../../models/inbox";
import type { AccountInfo, BackupUsage } from "../../connector/plan";
import {
  catalogScope,
  catalogService,
  machineCatalog,
  machineSnapshot,
  permissionRequest,
} from "../../machine/fixtures.testing";
import type {
  CredentialsCheckAnswer,
  MachineCatalog,
  MachineSnapshot,
  PermissionRequest,
} from "../../machine/operations";
import type {
  SharingGrantsDocument,
  ShareableApp,
  SharingReadinessResponse,
  VisitingAgentsResponse,
  WorkspaceMachineSizeData,
} from "../../../models/workspaceOptions";
import type { WorkspaceTimezoneData } from "../../../models/workspaceTimezone";
import type { components } from "../../../generated/connector";
import type { ShareStatus } from "../../connector/shareStatus";
import type { BackupState } from "../../workspace/backups";
import type { WorkspaceOperation } from "../../workspace/routes";
import type { WorkspaceSettingsOptions } from "../../workspace/settingsOptions";
import type { SuggestionSwitches } from "../../workspace/suggestionSettings";
import { handedOverRowState, updateStateDocument } from "../../workspace/updateState.testing";
import type { CannedAnswer, RouteTable } from "../fakeBackend";
import { ACCOUNT, ACCOUNT_ID, GARDEN, NEWSLETTER, RESEARCH, SECOND_ACCOUNT, notification } from "../fixtures";
import type { Scenario, Surface } from "../scenario";

const GIB = 1024 ** 3;

type ShareInvitationOutcomes = components["schemas"]["InvitationOutcomesResponse"];

function ok(body: unknown): CannedAnswer {
  return { body };
}

const ACCOUNT_INFO: AccountInfo = {
  user_id: ACCOUNT_ID,
  email: ACCOUNT.email,
  display_name: ACCOUNT.display_name ?? null,
  profile_picture_url: null,
  plan_name: "explorer",
  available_plans: ["explorer", "builder"],
  entitlements: {
    max_active_machine_units: 4,
    max_active_synced_workspaces: 3,
    max_buckets: 5,
    max_remote_workspaces: 3,
    max_services_per_tunnel: 10,
    max_shared_workspaces: 5,
    max_total_bucket_bytes: 50 * GIB,
    max_total_machine_disk_gb: 200,
    max_total_workspaces: 10,
    max_tunnels: 5,
    max_turn_relay_gb_per_month: 20,
    monthly_llm_spend_usd: 50,
  },
  usage: {
    active_machine_units: 2,
    active_synced_workspaces: 2,
    buckets: 2,
    llm_budget_resets_at: "2027-01-01T00:00:00Z",
    llm_spend_usd_this_period: 18.42,
    remote_workspaces: 2,
    shared_workspaces: 1,
    total_bucket_bytes: 12.4 * GIB,
    total_machine_disk_gb: 80,
    total_workspaces: 4,
    tunnels: 1,
  },
};

const BACKUP_USAGE: BackupUsage = {
  hard_limit_bytes: 60 * GIB,
  mode: "quota",
  quota_bytes: 50 * GIB,
  used_bytes: 12.4 * GIB,
};

const PASSWORD_NOT_SET: UiMasterPasswordStatus = { state: "NOT_SET", removal_blockers: [] };
const PASSWORD_SET: UiMasterPasswordStatus = { state: "SET", removal_blockers: [] };

const DEVICE_VIEW: DeviceResourceView = {
  settings: { disk_warning_free_gb: 10, memory_warning_percent: 90, cpu_warning_percent: 95 },
  readings: {
    cpu: { cores: 10, percent: 23, recent_percent: 31 },
    disk: { free_bytes: 212 * GIB, total_bytes: 926 * GIB, used_bytes: 714 * GIB },
    memory: { free_bytes: 9.5 * GIB, total_bytes: 32 * GIB, used_bytes: 22.5 * GIB },
  },
  alerts: [],
};

const THIS_COMPUTER = {
  device_id: "device-maya-mbp",
  hostname: "Mayas-MacBook-Pro",
  home_dir: "/Users/maya",
  is_command_execution_enabled: false,
  is_folder_sync_supported: true,
};

const CATALOG: MachineCatalog = machineCatalog([
  catalogService({
    name: "gmail",
    display_name: "Gmail",
    scopes: [
      catalogScope({
        scope: "gmail-api",
        display_name: "Gmail",
        permissions: [
          { name: "gmail-read", description: "Read messages and drafts", is_implicit: false },
          { name: "gmail-send", description: "Send messages", is_implicit: false },
        ],
      }),
    ],
  }),
  catalogService({
    name: "slack",
    display_name: "Slack",
    scopes: [
      catalogScope({
        permissions: [
          { name: "slack-chat-read", description: "Read messages", is_implicit: false },
          { name: "slack-chat-write", description: "Post messages", is_implicit: false },
        ],
      }),
    ],
  }),
  catalogService({
    name: "notion",
    display_name: "Notion",
    scopes: [
      catalogScope({
        scope: "notion-api",
        display_name: "Notion",
        permissions: [{ name: "notion-read", description: "Read pages", is_implicit: false }],
      }),
    ],
  }),
]);

const SNAPSHOT: MachineSnapshot = machineSnapshot({
  accounts: [{ service: "gmail", account: "", credential_type: "browser" }],
});

const OWNER = { user_id: ACCOUNT_ID, email: ACCOUNT.email, display_name: ACCOUNT.display_name ?? null };

function workspaceOptions(overrides: Partial<WorkspaceSettingsOptions> = {}): WorkspaceSettingsOptions {
  return {
    agent_id: RESEARCH.id,
    host_id: RESEARCH.host_id ?? "",
    name: RESEARCH.name,
    workspace_name: RESEARCH.name,
    color: RESEARCH.accent,
    palette: {
      Pine: "#2f5d50",
      Clay: "#8a5a2b",
      Indigo: "#3b4a8c",
      Wine: "#7a2e45",
      Slate: "#44505c",
    },
    is_stale: false,
    is_provider_signed_out: false,
    is_account_owned_provider: true,
    leased_owner_email: ACCOUNT.email,
    has_account: true,
    account_email: ACCOUNT.email,
    account_display_name: OWNER.display_name,
    account_profile_picture_url: null,
    current_account: OWNER,
    accounts: [OWNER],
    app_services: ["notes", "reading_list"],
    service_labels: { system_interface: "shell-r4nd", notes: "notes-r4nd", reading_list: "reading-k2p9" },
    service_display_names: { system_interface: "Research desk", notes: "Notes", reading_list: "Reading list" },
    whole_service: "system_interface",
    public_email_domains: ["gmail.com", "outlook.com"],
    grantable_email_domain: "",
    ssh_command: "ssh -p 2222 root@research.maya.studio.example",
    ...overrides,
  };
}

const CLIENT_PERMISSIONS: UiClientPermissions = {
  rows: [
    {
      permission: "microphone",
      label: "Microphone",
      description: "Lets the workspace listen when you talk to it.",
      decision: "ask",
      source: "default",
      stored: null,
    },
  ],
};

const WORKSPACE_OPERATIONS: WorkspaceOperation[] = [
  "sharing.read",
  "sharing.grants.write",
  "profile.write",
  "timezone.write",
  "backups.read",
  "backups.destination.write",
  "backups.credentials.read",
  "backups.verification.write",
  "backups.run.start",
  "backups.settings.write",
  "backups.snapshots.read",
  "backups.export.start",
  "backups.export.read",
  "update.read",
  "update.start",
  "update.settings.write",
  "update.schedule.write",
  "update.schedule.cancel",
  "update.schedule.refresh",
  "update.skip",
  "update.dismiss",
  "suggestions.read",
  "suggestions.write",
  "apps.read",
  "wallpaper.read",
];

/** The workspace's own route for `path` (beginning `/api/workspace/`), through the shell's pass-through. */
function workspaceRoute(method: string, path: string): string {
  return `${method} /ui/api/passthrough/workspace/*/system_interface${path}`;
}

const SHAREABLE_APPS: ShareableApp[] = [
  { name: "notes", label: "notes-r4nd", display_name: "Notes", is_system: false },
  { name: "reading_list", label: "reading-k2p9", display_name: "Reading list", is_system: false },
];

const NO_GRANTS: SharingGrantsDocument = { workspace: { users: [], emails: [], email_domains: [] }, services: {} };

const PEOPLE_GRANTS: SharingGrantsDocument = {
  workspace: { users: [], emails: ["sam.okafor@example.com", "priya@northwind.example"], email_domains: [] },
  services: { notes: { users: [], emails: ["dev@example.com"], email_domains: [] } },
};

function sharingState(isShared: boolean, grants: SharingGrantsDocument) {
  return {
    is_shared: isShared,
    grants,
    grants_error: "",
    shareable_apps: SHAREABLE_APPS,
    grants_revision: "rev-3",
  };
}

const SHARE: ShareStatus = {
  host_id: RESEARCH.host_id ?? "",
  workspace_id: RESEARCH.id,
  workspace_domain: "k3j9.maya.us1.shares.example",
  region: "us",
  state: "active",
  relay_endpoints: [],
  last_tunnel_login_at: "2026-12-14T08:00:00+00:00",
  last_seen_at: "2026-12-14T09:10:00+00:00",
  created_at: "2026-11-02T00:00:00+00:00",
  updated_at: "2026-12-01T00:00:00+00:00",
  share_label: null,
  relays: [],
  cert_not_after: "2027-03-01T00:00:00+00:00",
  entry_label: "shell-r4nd",
  chrome_origin: null,
  needs_reshare: false,
  media_port: null,
};

/** A share the connector holds as no longer active, which reads as "not shared" without its 404. */
const NO_SHARE: ShareStatus = { ...SHARE, state: "deleted" };

function grantsPushed(share: ShareStatus) {
  return { host_id: share.host_id, appended: 0, share, outcomes: [], identities: [] };
}

const BACKUP_STATE: BackupState = {
  destination: "IMBUE_CLOUD",
  is_configured: true,
  is_verification_enabled: true,
  repository: "rest:https://backups.studio.example/maya/research/",
  credentials_digest: "a".repeat(64),
  lease: null,
  runs: { state: "UP_TO_DATE", last_success_at: 1_797_235_200, last_failure_at: null, failure_detail: "" },
  settings: { interval_seconds: 3600 },
  setup: { state: "READY", detail: "", started_at: 1_796_000_000, finished_at: 1_796_000_060, retry_at: null },
};

const SNAPSHOTS = [
  { snapshot_id: "8f3a21c4", time: "2026-12-14T09:00:00Z", tags: [], total_size_bytes: 1.8 * GIB },
  { snapshot_id: "77b0e9d2", time: "2026-12-14T08:00:00Z", tags: [], total_size_bytes: 1.8 * GIB },
  { snapshot_id: "1c9d4e70", time: "2026-12-13T22:00:00Z", tags: [], total_size_bytes: 1.7 * GIB },
];

const MACHINE_SIZE: WorkspaceMachineSizeData = {
  is_available: true,
  cpu_count: null,
  memory_gb: 8,
  disk_gb: 50,
  is_resizable: true,
  is_disk_resizable: true,
  memory_choices_gb: [4, 8, 16],
  max_disk_gb: 200,
  is_running: true,
};

const TIMEZONE: WorkspaceTimezoneData = {
  is_available: true,
  timezone: "America/Los_Angeles",
  is_chosen_by_user: false,
  computer_timezone: "America/Los_Angeles",
  is_different_from_computer: false,
  is_switch_offered: false,
  timezone_name: "Pacific Time",
  computer_timezone_name: "Pacific Time",
  timezone_choices: [
    { zone: "America/Los_Angeles", label: "UTC-08:00 Pacific Time" },
    { zone: "America/New_York", label: "UTC-05:00 Eastern Time" },
    { zone: "Europe/London", label: "UTC+00:00 London" },
  ],
  selected_timezone_choice: "America/Los_Angeles",
};

const SUGGESTIONS: SuggestionSwitches = { is_next_step_suggestions_enabled: true, is_new_chat_suggestions_enabled: false };

const DEVICE_VIEW_LOW_DISK: DeviceResourceView = {
  ...DEVICE_VIEW,
  readings: {
    ...DEVICE_VIEW.readings,
    disk: { free_bytes: 4.2 * GIB, total_bytes: 926 * GIB, used_bytes: 921.8 * GIB, seconds_to_full: 5400 },
  },
  alerts: [
    {
      resource: "disk",
      severity: "critical",
      headline: "This computer is almost out of disk space",
      detail: "4.2 GB free. Workspaces on this computer stop when the disk fills.",
    },
  ],
};

function appUpdate(status: UpdateState["status"], downloadedVersion: string | null = null): UpdateState {
  return {
    channel: "stable",
    currentVersion: "0.6.2",
    available: ["stable", "beta", "alpha"],
    status,
    lastCheckedAt: "2026-12-14T09:12:00Z",
    downloadedVersion,
    installPolicy: "on-quit",
  };
}

function workspaceUpdate(overrides: Record<string, unknown>) {
  return updateStateDocument({
    installed_version: "minds-v0.6.2",
    channel_version: {
      channel: "stable",
      template_ref: "minds-v0.7.0",
      read_at: 1_797_200_000,
      checked_at: 1_797_200_000,
      error: "",
    },
    is_backup_configured: true,
    ...overrides,
  });
}

/** The snapshot's update facts for Research desk: its update row as the backend hands it over, with the
 * workspace's own update read as `state`. Without a row the Updates page stays on "Checking for updates". */
function withUpdateRow(
  availability: UpdateAvailability,
  supportedVersion: string,
  state: Record<string, unknown>,
): (base: UiSnapshot) => UiSnapshot {
  return (base) => ({
    ...base,
    workspace_updates: {
      ...base.workspace_updates,
      is_auto_update_enabled: true,
      facts: {
        [RESEARCH.id]: {
          is_auto_update_enabled: true,
          is_backup_configured: true,
          row_state: handedOverRowState(
            { availability, supported_version: supportedVersion },
            { installed_version: "minds-v0.6.2", ...state },
          ),
        },
      },
    },
  });
}

const SCHEDULE = {
  target_ref: "minds-v0.7.0",
  override_ref: "",
  is_auto_armed: true,
  window_opens_at: 1_797_300_000,
  window_closes_at: 1_797_310_800,
  last_skip_reason: null,
};

const PASSWORD_LOCKED: UiMasterPasswordStatus = { state: "LOCKED", removal_blockers: [] };

/** One request of each kind the popup draws, with the dialog the backend computes for it (null for the kinds the
 * front end builds from the machine's catalog). */
interface RequestWithDetail {
  request: PermissionRequest;
  detail: object | null;
}

function request(id: string, overrides: Partial<PermissionRequest>): PermissionRequest {
  return permissionRequest({
    request_id: id,
    workspace_id: NEWSLETTER.id,
    workspace_name: NEWSLETTER.name,
    workspace_accent: NEWSLETTER.accent,
    agent_id: "agent-writer",
    created_at: "2026-12-14T08:40:00Z",
    ...overrides,
  });
}

const REQUESTS: Record<string, RequestWithDetail> = {
  predefined: {
    request: request("req-gmail", {
      kind: "predefined",
      payload: { scope: "gmail-api", permissions: ["gmail-read"] },
      rationale: "I'd like to read your newsletter drafts so I can tighten this week's issue.",
    }),
    detail: null,
  },
  "custom-service": {
    request: request("req-strava", {
      kind: "custom-service",
      payload: { domain: "www.strava.com", scheme: "https" },
      rationale: "Your training log lives on Strava; I'd like to pull this month's runs for the recap.",
    }),
    detail: null,
  },
  "file-sharing": {
    request: request("req-files", {
      kind: "file-sharing",
      payload: { path: "/Users/maya/Documents/Newsletter", access: "READ" },
      rationale: "The issue archive is in your Documents folder.",
    }),
    detail: {
      kind: "file_sharing",
      request_id: "req-files",
      agent_id: "agent-writer",
      ws_name: NEWSLETTER.name,
      rationale: "The issue archive is in your Documents folder.",
      file_path: "/Users/maya/Documents/Newsletter",
      access: "READ",
      access_human_label: "read-only",
      allowed_roots: ["/Users/maya"],
      home_dir: "/Users/maya",
      is_sync_supported: true,
      is_sync_requested: true,
      sync_conflict: "NEWER",
      sync_unavailable_reason: "",
      is_edited_path_shareable: true,
    } satisfies FileSharingPermissionDetail,
  },
  "remote-execution": {
    request: request("req-exec", {
      kind: "remote-execution",
      payload: { program: "pandoc" },
      rationale: "I'd like to convert the issue to PDF with pandoc on your Mac.",
    }),
    detail: {
      kind: "remote_execution",
      request_id: "req-exec",
      agent_id: "agent-writer",
      ws_name: NEWSLETTER.name,
      rationale: "I'd like to convert the issue to PDF with pandoc on your Mac.",
      device_hostname: "Mayas-MacBook-Pro",
      program: "pandoc",
      resolved_program_path: "/opt/homebrew/bin/pandoc",
      is_program_interpreter: false,
      is_setting_enabled: true,
      is_workspace_shared: false,
    } satisfies RemoteExecutionPermissionDetail,
  },
  workspace: {
    request: request("req-workspace", {
      kind: "workspace",
      payload: { workspace: RESEARCH.id },
      rationale: "Your Research desk has the sources I want to cite.",
    }),
    detail: {
      kind: "workspace",
      request_id: "req-workspace",
      agent_id: "agent-writer",
      ws_name: NEWSLETTER.name,
      rationale: "Your Research desk has the sources I want to cite.",
      verbs: [
        { permission: "workspace-read", display_name: "Read", description: "Read its files and chats", is_targeted: true },
        { permission: "workspace-message", display_name: "Message", description: "Send its agents messages", is_targeted: true },
      ],
      checked_permissions: ["workspace-read"],
      target_workspace_id: RESEARCH.id,
      target_workspace_name: RESEARCH.name,
      show_target_choice: false,
    } satisfies WorkspacePermissionDetail,
  },
  accounts: {
    request: request("req-accounts", {
      kind: "accounts",
      payload: {},
      rationale: "Which of your accounts should I post the issue from?",
    }),
    detail: {
      kind: "accounts",
      request_id: "req-accounts",
      agent_id: "agent-writer",
      ws_name: NEWSLETTER.name,
      rationale: "Which of your accounts should I post the issue from?",
    } satisfies AccountsPermissionDetail,
  },
};

const ALL_REQUESTS = Object.values(REQUESTS).map((entry) => entry.request);

function withPendingRequests(requests: readonly PermissionRequest[]) {
  return (base: UiSnapshot): UiSnapshot => ({
    ...base,
    requests: {
      type: "requests",
      count: requests.length,
      request_ids: requests.map((entry) => entry.request_id),
      workspace_agent_id_by_request_id: Object.fromEntries(
        requests.map((entry) => [entry.request_id, entry.workspace_id]),
      ),
      workspace_agent_ids: [...new Set(requests.map((entry) => entry.workspace_id))],
    },
  });
}

function requestAnswers(requests: readonly PermissionRequest[]): RouteTable {
  return {
    "GET /ui/api/requests": ok({ requests }),
    "GET /ui/api/workspaces/*/machine/requests/*": (asked) => {
      const id = decodeURIComponent(new URL(asked.url).pathname.split("/").pop() ?? "");
      const found = Object.values(REQUESTS).find((entry) => entry.request.request_id === id);
      return found === undefined
        ? { status: 404, body: { code: "UNKNOWN_REQUEST", error: "No such request.", detail: null } }
        : ok({ request: found.request, detail: found.detail });
    },
  };
}

function inboxScenario(kind: string, label: string): Scenario {
  const entry = REQUESTS[kind];
  return {
    id: `inbox-${kind}`,
    group: "Requests",
    label,
    route: `/inbox?selected=${entry.request.request_id}`,
    snapshot: withPendingRequests(ALL_REQUESTS),
    answers: requestAnswers(ALL_REQUESTS),
  };
}

const NOTIFICATIONS = [
  notification("n-gmail", { request_id: "req-gmail" }),
  notification("n-chat", {
    kind: "agent_message",
    title: "Research desk",
    body: "I finished the literature summary. Want me to start on the outline?",
    request_id: "",
    chat_agent_id: "agent-research-chat",
    workspace_agent_id: RESEARCH.id,
    workspace_name: RESEARCH.name,
    workspace_accent: RESEARCH.accent,
    service_name: "",
    created_at: "2026-12-14T09:05:00Z",
  }),
  notification("n-backup", {
    kind: "system_event",
    title: "Backups paused",
    body: "Garden planner could not back up for 2 days.",
    request_id: "",
    workspace_agent_id: GARDEN.id,
    workspace_name: GARDEN.name,
    workspace_accent: GARDEN.accent,
    service_name: "",
    created_at: "2026-12-13T18:00:00Z",
  }),
  notification("n-done", {
    title: "Slack access",
    body: "was granted",
    is_resolved: true,
    outcome: "approved",
    service_name: "slack",
    created_at: "2026-12-12T10:00:00Z",
  }),
];

const SETTINGS_ANSWERS: RouteTable = {
  [workspaceRoute("GET", "/api/workspace/status")]: ok({
    schema: 1,
    template_ref: "minds-v0.6.2",
    operations: WORKSPACE_OPERATIONS,
  }),
  [workspaceRoute("GET", "/api/workspace/sharing")]: ok(sharingState(false, NO_GRANTS)),
  [workspaceRoute("GET", "/api/workspace/backups")]: ok(BACKUP_STATE),
  [workspaceRoute("GET", "/api/workspace/backups/snapshots")]: ok({ snapshots: SNAPSHOTS, total: SNAPSHOTS.length }),
  [workspaceRoute("GET", "/api/workspace/update")]: ok(
    updateStateDocument({ installed_version: "minds-v0.6.2", channel_version: null, allowed_actions: [] }),
  ),
  [workspaceRoute("GET", "/api/workspace/suggestions")]: ok(SUGGESTIONS),
  "GET /ui/api/passthrough/connector/*/shares/*/status": ok(NO_SHARE),
  "PUT /ui/api/passthrough/connector/*/shares/*/grants": ok(grantsPushed(SHARE)),
  "GET /ui/api/workspaces/*/machine-size": ok(MACHINE_SIZE),
  "GET /ui/api/workspaces/*/timezone": ok(TIMEZONE),
  "GET /api/v1/workspaces/*/backup-check": ok({ check_state: "OK", problems: [], installed_version: "0.17.3" }),
  "GET /api/v1/workspaces/*/backups": ok({
    is_configured: true,
    snapshots: SNAPSHOTS,
    snapshots_total: SNAPSHOTS.length,
    snapshots_error: null,
  }),
  "GET /api/v1/workspace-sharing/*/agents": ok({ agents: [] } satisfies VisitingAgentsResponse),
  // A shared workspace's link is live.
  "GET /api/v1/workspace-sharing/*/readiness": ok({ ready: true } satisfies SharingReadinessResponse),
  "GET /api/v1/workspaces/operations/backup/*": ok({ status: "IDLE" }),
  "GET /ui/api/device-resources": ok(DEVICE_VIEW),
  "GET /ui/api/this-computer": ok(THIS_COMPUTER),
  "GET /ui/api/requests": ok({ requests: [] }),
  "GET /ui/api/accounts/*/plan-context": ok({ trim_status: null, privacy_policy_url: "https://imbue.com/privacy" }),
  "GET /ui/api/accounts/*/master-password": ok(PASSWORD_NOT_SET),
  "GET /ui/api/passthrough/connector/*/account": ok(ACCOUNT_INFO),
  "GET /ui/api/passthrough/connector/*/backups/usage": ok(BACKUP_USAGE),
  "GET /ui/api/passthrough/connector/*/accounts/me/notification-preferences": ok({
    email_enabled: true,
    in_app_enabled: true,
  }),
  "GET /ui/api/passthrough/machine/*/doorway/v1/status": {
    status: 409,
    body: { error: "This workspace's machine runs no doorway", code: "NO_DOORWAY" },
  },
  "GET /ui/api/workspaces/*/options": ok(workspaceOptions()),
  "GET /ui/api/workspaces/*/client-permissions": ok(CLIENT_PERMISSIONS),
  "GET /ui/api/workspaces/*/folder-syncs": ok({ rows: [] }),
  "GET /ui/api/workspaces/*/machine/device-grants": ok({ own_permissions: null }),
  "GET /ui/api/workspaces/*/machine/snapshot": ok(SNAPSHOT),
  "GET /ui/api/workspaces/*/machine/catalog": ok(CATALOG),
  "POST /ui/api/workspaces/*/machine/credentials/check": ok({
    accounts: [{ account: "", status: "VALID" }],
  } satisfies CredentialsCheckAnswer),
  "GET /ui/api/passthrough/connector/*/shares/*/invitation-outcomes": ok({
    host_id: SHARE.host_id,
    outcomes: [],
  } satisfies ShareInvitationOutcomes),
};

function studio(section: string, label: string, extra: Partial<Scenario> = {}): Scenario {
  return {
    id: `settings-studio-${section}`,
    group: "Settings",
    label: `Studio: ${label}`,
    route: `/settings?tab=studio&section=${section}`,
    ...extra,
  };
}

function workspaceGroup(group: string, label: string, extra: Partial<Scenario> = {}): Scenario {
  return {
    id: `settings-workspace-${group}`,
    group: "Workspace options",
    label,
    route: `/settings?tab=workspace&settings_workspace=${RESEARCH.id}&group=${group}`,
    ...extra,
  };
}

export const SETTINGS_SURFACE: Surface = {
  answers: SETTINGS_ANSWERS,
  scenarios: [
    studio("notifications", "Notifications"),
    studio("display", "Display"),
    studio("keyboard-shortcuts", "Keyboard shortcuts"),
    studio("browser-import", "Browser cookies"),
    studio("error-reporting", "Error reporting"),
    studio("updates", "Updates"),
    studio("updates", "Updates: new version ready", {
      id: "settings-studio-updates-ready",
      updateState: appUpdate({ type: "update-downloaded", version: "0.6.3", channel: "stable" }, "0.6.3"),
    }),
    studio("updates", "Updates: check failed", {
      id: "settings-studio-updates-failed",
      updateState: appUpdate({
        type: "error",
        kind: "network",
        message: "Could not reach the update server.",
        channel: "stable",
      }),
    }),
    studio("sign-ins", "Sign-ins"),
    studio("this-computer", "This computer"),
    studio("this-computer", "This computer: low disk", {
      id: "settings-studio-this-computer-low-disk",
      answers: { "GET /ui/api/device-resources": ok(DEVICE_VIEW_LOW_DISK) },
      snapshot: (base) => ({ ...base, device_resources: { type: "device_resources", view: DEVICE_VIEW_LOW_DISK } }),
    }),
    { id: "settings-account", group: "Settings", label: "Account", route: "/settings?tab=account" },
    {
      id: "settings-account-password-set",
      group: "Settings",
      label: "Account: master password set",
      route: "/settings?tab=account",
      answers: { "GET /ui/api/accounts/*/master-password": ok(PASSWORD_SET) },
    },
    {
      id: "settings-account-password-locked",
      group: "Settings",
      label: "Account: master password locked",
      route: "/settings?tab=account",
      answers: { "GET /ui/api/accounts/*/master-password": ok(PASSWORD_LOCKED) },
    },
    {
      id: "settings-account-signed-out",
      group: "Settings",
      label: "Account: signed out",
      note: "A window on an account whose session ended on this computer.",
      route: "/settings?tab=account",
      seed: { account_id: SECOND_ACCOUNT.user_id },
      snapshot: (base) => ({
        ...base,
        accounts: { ...base.accounts, account_id: SECOND_ACCOUNT.user_id, signed_out_accounts: [SECOND_ACCOUNT] },
      }),
    },
    {
      id: "settings-account-load-failed",
      group: "Settings",
      label: "Account: could not load plan",
      route: "/settings?tab=account",
      answers: {
        "GET /ui/api/passthrough/connector/*/account": { status: 502, body: { detail: "Imbue Cloud is not answering" } },
        "GET /ui/api/accounts/*/master-password": { status: 500, body: { error: "The app server failed." } },
      },
    },
    {
      id: "settings-account-loading",
      group: "Settings",
      label: "Account: loading",
      route: "/settings?tab=account",
      answers: {
        "GET /ui/api/passthrough/connector/*/account": "pending",
        "GET /ui/api/accounts/*/master-password": "pending",
      },
    },
    workspaceGroup("general", "General"),
    workspaceGroup("general", "General: loading", {
      id: "settings-workspace-general-loading",
      answers: { "GET /ui/api/workspaces/*/options": "pending" },
    }),
    workspaceGroup("general", "General: could not load", {
      id: "settings-workspace-general-failed",
      answers: { "GET /ui/api/workspaces/*/options": { status: 500, body: { error: "The app server failed." } } },
    }),
    workspaceGroup("permissions", "Permissions"),
    workspaceGroup("permissions", "Permissions: nothing connected", {
      id: "settings-workspace-permissions-none",
      answers: { "GET /ui/api/workspaces/*/machine/snapshot": ok(machineSnapshot()) },
    }),
    workspaceGroup("sharing", "Sharing: not shared"),
    workspaceGroup("sharing", "Sharing: shared with people", {
      id: "settings-workspace-sharing-shared",
      answers: {
        [workspaceRoute("GET", "/api/workspace/sharing")]: ok(sharingState(true, PEOPLE_GRANTS)),
        "GET /ui/api/passthrough/connector/*/shares/*/status": ok(SHARE),
      },
    }),
    workspaceGroup("sharing", "Sharing: could not read", {
      id: "settings-workspace-sharing-failed",
      answers: {
        [workspaceRoute("GET", "/api/workspace/sharing")]: { status: 500, body: { detail: "The workspace failed." } },
      },
    }),
    workspaceGroup("backup", "Backups"),
    workspaceGroup("backup", "Backups: failing", {
      id: "settings-workspace-backup-failing",
      answers: {
        [workspaceRoute("GET", "/api/workspace/backups")]: ok({
          ...BACKUP_STATE,
          runs: {
            state: "FAILING",
            last_success_at: 1_797_062_400,
            last_failure_at: 1_797_235_200,
            failure_detail: "The backup store refused the upload: quota exceeded.",
          },
        } satisfies BackupState),
        "GET /api/v1/workspaces/*/backup-check": ok({
          check_state: "PROBLEMS",
          problems: ["The last two backups failed."],
          installed_version: "0.17.3",
        }),
      },
    }),
    workspaceGroup("backup", "Backups: not set up", {
      id: "settings-workspace-backup-none",
      answers: {
        [workspaceRoute("GET", "/api/workspace/backups")]: ok({
          ...BACKUP_STATE,
          destination: "NONE",
          is_configured: false,
          repository: "",
          credentials_digest: "",
          runs: null,
          setup: { state: "NONE", detail: "", started_at: null, finished_at: null, retry_at: null },
        } satisfies BackupState),
        "GET /api/v1/workspaces/*/backups": ok({
          is_configured: false,
          snapshots: [],
          snapshots_total: 0,
          snapshots_error: null,
        }),
      },
    }),
    workspaceGroup("updates", "Updates: up to date", {
      snapshot: withUpdateRow("UP_TO_DATE", "minds-v0.6.2", { channel_version: null, allowed_actions: [] }),
    }),
    workspaceGroup("updates", "Updates: new version available", {
      id: "settings-workspace-updates-available",
      snapshot: withUpdateRow("OUT_OF_DATE", "minds-v0.7.0", { allowed_actions: ["START", "SCHEDULE", "SKIP"] }),
      answers: { [workspaceRoute("GET", "/api/workspace/update")]: ok(workspaceUpdate({})) },
    }),
    workspaceGroup("updates", "Updates: scheduled", {
      id: "settings-workspace-updates-scheduled",
      snapshot: withUpdateRow("OUT_OF_DATE", "minds-v0.7.0", { schedule: SCHEDULE, allowed_actions: ["START", "SKIP"] }),
      answers: {
        [workspaceRoute("GET", "/api/workspace/update")]: ok(
          workspaceUpdate({
            schedule: SCHEDULE,
            allowed_actions: ["START", "SKIP"],
          }),
        ),
      },
    }),
    workspaceGroup("timezone", "Time zone"),
    workspaceGroup("timezone", "Time zone: differs from this computer", {
      id: "settings-workspace-timezone-differs",
      answers: {
        "GET /ui/api/workspaces/*/timezone": ok({
          ...TIMEZONE,
          timezone: "UTC",
          timezone_name: "Coordinated Universal Time",
          is_different_from_computer: true,
          is_switch_offered: true,
          selected_timezone_choice: "",
        } satisfies WorkspaceTimezoneData),
      },
    }),
    workspaceGroup("suggestions", "Suggestions"),
    { id: "inbox-empty", group: "Requests", label: "No requests", route: "/inbox" },
    inboxScenario("predefined", "Request: built-in service (Gmail)"),
    inboxScenario("custom-service", "Request: other service (Strava)"),
    inboxScenario("file-sharing", "Request: share a folder"),
    inboxScenario("remote-execution", "Request: run a program on this computer"),
    inboxScenario("workspace", "Request: reach another workspace"),
    inboxScenario("accounts", "Request: list signed-in accounts"),
    {
      id: "inbox-notifications",
      group: "Requests",
      label: "Notifications panel",
      route: `/account/${ACCOUNT_ID}`,
      snapshot: (base) => ({
        ...withPendingRequests([REQUESTS.predefined.request])(base),
        notifications: {
          type: "notifications",
          entries: NOTIFICATIONS,
          unresolved_count: NOTIFICATIONS.filter((entry) => !entry.is_resolved).length,
          is_snapshot: true,
        },
      }),
      answers: requestAnswers([REQUESTS.predefined.request]),
      afterStart: ({ shell }) => shell.openNotifications(),
    },
    {
      id: "inbox-notifications-empty",
      group: "Requests",
      label: "Notifications panel: empty",
      route: `/account/${ACCOUNT_ID}`,
      afterStart: ({ shell }) => shell.openNotifications(),
    },
    { id: "help-idle", group: "Help", label: "Get help", route: "/help" },
    {
      id: "help-agent-report",
      group: "Help",
      label: "Get help: an agent asked for help",
      note: "What Get help shows when a workspace's agent escalated a problem it could not fix.",
      route: `/account/${ACCOUNT_ID}`,
      afterStart: ({ shell }) =>
        shell.openHelpForAgentAsk(
          GARDEN.id,
          "The garden planner can't reach the weather service; requests time out after 30 seconds.",
        ),
    },
    {
      id: "help-error",
      group: "Help",
      label: "Get help: from an error",
      route: `/account/${ACCOUNT_ID}`,
      afterStart: ({ shell }) =>
        shell.openHelpForError(
          {
            message: "Couldn't start Research desk.",
            details: "Imbue Cloud answered 503: no machine of that size is free right now.",
          },
          RESEARCH.id,
        ),
    },
  ],
};
