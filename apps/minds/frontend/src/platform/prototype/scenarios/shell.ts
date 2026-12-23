// The window's chrome around every page: the titlebar, its menus, notices, and the overlays the shell floats.

import type { UiHealthMessage, UiSnapshot, UiWorkspaceEntry } from "../../../generated/ui";
import type { AppContext } from "../../../app-context";
import type { RecoveryInfo } from "../../../models/backups";
import type { UiWorkspaceUpdate } from "../../feed/messages";
import type { SettingsOverview } from "../../../models/settings";
import type { WorkspaceTimezoneData } from "../../../models/workspaceTimezone";
import {
  ACCOUNT_ID,
  SEVERAL_NOTIFICATIONS,
  UPDATE_DOWNLOADED,
  withAccounts,
  withNotifications,
  withPendingRequests,
  GARDEN,
  NEWSLETTER,
  RESEARCH,
  SETTINGS_OVERVIEW,
  TAXES,
  WORKSPACES,
  baseSnapshot,
} from "../fixtures";
import type { Scenario, Surface } from "../scenario";

const HOME = `/account/${ACCOUNT_ID}`;

// The models an overlay is opened through are loaded only once the app has
// started: each builds its singleton over the platform as its module loads,
// and the platform is still being assembled from this module then.
const models = {
  errorDialog: () => import("../../../models/errorDialog"),
  firstRunCover: () => import("../../../models/firstRunCover"),
  clientPermissions: () => import("../../../models/clientPermissions"),
  webLogin: () => import("../../../models/webLogin"),
};
const IN_RESEARCH = `/workspace/${RESEARCH.id}`;
const IN_NEWSLETTER = `/workspace/${NEWSLETTER.id}`;

function withHealth(snapshot: UiSnapshot, health: UiHealthMessage[]): UiSnapshot {
  return { ...snapshot, health };
}

function withWorkspaces(snapshot: UiSnapshot, workspaces: UiWorkspaceEntry[]): UiSnapshot {
  return { ...snapshot, workspaces: { ...snapshot.workspaces, workspaces } };
}

function recoveryInfo(overrides: Partial<RecoveryInfo>): RecoveryInfo {
  return {
    agent_id: RESEARCH.id,
    workspace_name: RESEARCH.name,
    health: "stuck",
    health_error: "",
    recovery_kind: null,
    recovery_failure_cause: null,
    ssh_command: `ssh -p 2222 root@research.example`,
    is_host_offline: false,
    device_environment: "NONE",
    is_backend_unreachable: false,
    provider_label: "Imbue Cloud",
    unreachable_reason: "",
    is_access_rejected: false,
    is_device_cannot_connect: false,
    device_error_detail: "",
    ...overrides,
  };
}

const OUT_OF_DATE: UiWorkspaceUpdate = {
  availability: "OUT_OF_DATE",
  current_version: "minds-v0.5.4",
  supported_version: "minds-v0.6.2",
  is_workspace_readable: true,
  will_self_arm: false,
  activity: "IDLE",
  is_backup_configured: true,
};

/** Leave the updates store holding `update` for the Research desk, as the rows the platform composes would. */
function publishResearchUpdate(update: UiWorkspaceUpdate, isAutoUpdateEnabled: boolean): (context: AppContext) => void {
  return ({ stores }) =>
    stores.updates.applyUpdatesMessage({
      type: "workspace_updates",
      updates: { [RESEARCH.id]: update },
      update_window: "2:00 AM-5:00 AM",
      is_auto_update_enabled: isAutoUpdateEnabled,
    });
}

const AUTO_UPDATE_UNANSWERED: SettingsOverview = {
  ...SETTINGS_OVERVIEW,
  is_auto_update_enabled: false,
  auto_update_prompt_decision: null,
};

const titlebar: Scenario[] = [
  { id: "shell-titlebar-hub", group: "Titlebar", label: "On the home page", route: HOME },
  {
    id: "shell-titlebar-workspace",
    group: "Titlebar",
    label: "Inside a workspace (accent painted)",
    note: "The workspace frame itself is blank in the prototype; look at the bar's accent and controls.",
    route: IN_RESEARCH,
  },
  {
    id: "shell-titlebar-workspace-light-accent",
    group: "Titlebar",
    label: "Inside a workspace with a pale accent",
    note: "Checks the bar's text contrast on a light accent.",
    route: `/workspace/agent-e5`,
    snapshot: (base) =>
      withWorkspaces(base, [...WORKSPACES, { ...RESEARCH, id: "agent-e5", host_id: "host-e5", name: "Recipes", accent: "#f1e3b8" }]),
  },
  {
    id: "shell-titlebar-badges",
    group: "Titlebar",
    label: "Unread notifications and waiting requests",
    route: HOME,
    snapshot: (base) => withPendingRequests(withNotifications(base, SEVERAL_NOTIFICATIONS), [NEWSLETTER.id, GARDEN.id]),
    answers: { "GET /ui/api/workspaces/*/machine/requests/*": "pending" },
  },
  {
    id: "shell-titlebar-badges-workspace",
    group: "Titlebar",
    label: "Waiting request for the open workspace",
    route: IN_NEWSLETTER,
    snapshot: (base) => withPendingRequests(withNotifications(base, SEVERAL_NOTIFICATIONS), [NEWSLETTER.id]),
    answers: { "GET /ui/api/workspaces/*/machine/requests/*": "pending" },
  },
  {
    id: "shell-titlebar-two-accounts",
    group: "Titlebar",
    label: "Two accounts signed in",
    route: HOME,
    snapshot: (base) => withAccounts(base, false),
  },
];

titlebar.push({
  id: "shell-titlebar-update-available",
  group: "Titlebar",
  label: "Workspace update available",
  route: IN_RESEARCH,
  afterStart: publishResearchUpdate(OUT_OF_DATE, true),
});

const menus: Scenario[] = [
  {
    id: "shell-menu-workspace-switcher",
    group: "Menus",
    label: "Workspace switcher open",
    route: HOME,
    afterStart: ({ shell }) => shell.openWorkspaceSwitcher(),
  },
  {
    id: "shell-menu-workspace-switcher-in-workspace",
    group: "Menus",
    label: "Workspace switcher open, inside a workspace",
    route: IN_RESEARCH,
    afterStart: ({ shell }) => shell.openWorkspaceSwitcher(),
  },
  {
    id: "shell-menu-workspace-switcher-empty",
    group: "Menus",
    label: "Workspace switcher open, no workspaces",
    route: HOME,
    snapshot: () => baseSnapshot([]),
    afterStart: ({ shell }) => shell.openWorkspaceSwitcher(),
  },
  {
    id: "shell-menu-account-one",
    group: "Menus",
    label: "Account switcher, one account",
    route: HOME,
    afterStart: ({ shell }) => shell.openAccountSwitcher(),
  },
  {
    id: "shell-menu-account-several",
    group: "Menus",
    label: "Account switcher, several accounts and a signed-out one",
    route: HOME,
    snapshot: (base) => withAccounts(base, true),
    afterStart: ({ shell }) => shell.openAccountSwitcher(),
  },
  {
    id: "shell-menu-notifications-empty",
    group: "Menus",
    label: "Notifications, none yet",
    route: HOME,
    afterStart: ({ shell }) => shell.openNotifications(),
  },
  {
    id: "shell-menu-notifications-several",
    group: "Menus",
    label: "Notifications, unread and resolved",
    route: HOME,
    snapshot: (base) => withNotifications(base, SEVERAL_NOTIFICATIONS),
    afterStart: ({ shell }) => shell.openNotifications(),
  },
];

const notices: Scenario[] = [
  {
    id: "shell-notice-offline",
    group: "Notices",
    label: "This computer is offline (home)",
    route: HOME,
    snapshot: (base) => ({ ...base, environment: { type: "environment", state: "OFFLINE" } }),
  },
  {
    id: "shell-notice-offline-workspace",
    group: "Notices",
    label: "This computer is offline (in a workspace)",
    route: IN_RESEARCH,
    snapshot: (base) => ({ ...base, environment: { type: "environment", state: "OFFLINE" } }),
  },
  {
    id: "shell-notice-ssh-blocked",
    group: "Notices",
    label: "Network blocks SSH",
    route: IN_RESEARCH,
    snapshot: (base) => ({ ...base, environment: { type: "environment", state: "SSH_BLOCKED" } }),
  },
  {
    id: "shell-notice-discovery-reconnecting",
    group: "Notices",
    label: "Lost contact with workspaces, reconnecting",
    route: HOME,
    snapshot: (base) => ({ ...base, discovery_health: { type: "discovery_health", state: "reconnecting" } }),
  },
  {
    id: "shell-notice-discovery-blocked",
    group: "Notices",
    label: "Lost contact with workspaces, cannot reconnect",
    route: IN_RESEARCH,
    snapshot: (base) => ({ ...base, discovery_health: { type: "discovery_health", state: "blocked" } }),
  },
  {
    id: "shell-notice-feed-reconnecting",
    group: "Notices",
    label: "App server connection reconnecting",
    route: HOME,
    isReconnecting: true,
  },
  {
    id: "shell-notice-resources-warning",
    group: "Notices",
    label: "This computer is low on disk and memory",
    route: HOME,
    snapshot: (base) => ({
      ...base,
      device_resources: {
        type: "device_resources",
        view: {
          alerts: [
            {
              resource: "disk",
              severity: "critical",
              headline: "Your disk is almost full",
              detail: "4.1 GB free of 494 GB. Workspaces running on this computer may stop writing files.",
            },
            {
              resource: "memory",
              severity: "warning",
              headline: "Memory is running low",
              detail: "92% of 16 GB in use.",
            },
          ],
          readings: {
            cpu: { cores: 10, percent: 38, recent_percent: 41 },
            disk: { free_bytes: 4.1e9, total_bytes: 494e9, used_bytes: 489.9e9, seconds_to_full: 5400 },
            memory: { free_bytes: 1.3e9, total_bytes: 16e9, used_bytes: 14.7e9 },
          },
          settings: { cpu_warning_percent: 90, disk_warning_free_gb: 10, memory_warning_percent: 90 },
        },
      },
    }),
  },
  {
    id: "shell-notice-health-stuck",
    group: "Notices",
    label: "Workspace not responding",
    route: IN_RESEARCH,
    snapshot: (base) => withHealth(base, [{ type: "health", agent_id: RESEARCH.id, status: "stuck" }]),
  },
  {
    id: "shell-notice-health-recovering",
    group: "Notices",
    label: "Workspace restarting",
    route: IN_RESEARCH,
    snapshot: (base) =>
      withHealth(base, [{ type: "health", agent_id: RESEARCH.id, status: "recovering", recovery_kind: "restart" }]),
  },
  {
    id: "shell-notice-health-failed",
    group: "Notices",
    label: "Workspace restart failed",
    route: IN_RESEARCH,
    snapshot: (base) =>
      withHealth(base, [
        {
          type: "health",
          agent_id: RESEARCH.id,
          status: "recovery_failed",
          recovery_kind: "restart",
          recovery_failure_cause: "STEP_FAILED",
          error: "The machine did not come back within 5 minutes.",
        },
      ]),
  },
  {
    id: "shell-notice-maintenance",
    group: "Notices",
    label: "Workspace stopped for maintenance",
    route: `/workspace/${TAXES.id}`,
    snapshot: (base) =>
      withWorkspaces(base, WORKSPACES.map((entry) => (entry.id === TAXES.id ? { ...entry, stop_kind: "maintenance" } : entry))),
  },
  {
    id: "shell-notice-retired",
    group: "Notices",
    label: "Workspace's machine retired",
    route: `/workspace/${TAXES.id}`,
    snapshot: (base) =>
      withWorkspaces(base, WORKSPACES.map((entry) => (entry.id === TAXES.id ? { ...entry, stop_kind: "retired" } : entry))),
  },
  {
    id: "shell-notice-suspended",
    group: "Notices",
    label: "Account suspended, workspace held",
    route: `/workspace/${TAXES.id}`,
    snapshot: (base) =>
      withWorkspaces(base, WORKSPACES.map((entry) => (entry.id === TAXES.id ? { ...entry, stop_kind: "suspension" } : entry))),
  },
];

const RESEARCH_RECOVERY_ANSWER = `GET /ui/api/workspaces/${RESEARCH.id}/recovery-info`;

const overlays: Scenario[] = [
  {
    id: "shell-overlay-recovery-stuck",
    group: "Overlays",
    label: "Recovery card: not responding",
    route: IN_RESEARCH,
    snapshot: (base) => withHealth(base, [{ type: "health", agent_id: RESEARCH.id, status: "stuck" }]),
    answers: { [RESEARCH_RECOVERY_ANSWER]: { body: recoveryInfo({}) } },
    afterStart: ({ shell }) => shell.openRecoveryModal(RESEARCH.id),
  },
  {
    id: "shell-overlay-recovery-failed",
    group: "Overlays",
    label: "Recovery card: restart failed",
    route: IN_RESEARCH,
    snapshot: (base) =>
      withHealth(base, [
        { type: "health", agent_id: RESEARCH.id, status: "recovery_failed", recovery_kind: "restart", recovery_failure_cause: "STEP_FAILED" },
      ]),
    answers: {
      [RESEARCH_RECOVERY_ANSWER]: {
        body: recoveryInfo({
          health: "recovery_failed",
          recovery_kind: "restart",
          recovery_failure_cause: "STEP_FAILED",
          health_error: "The machine did not come back within 5 minutes.",
        }),
      },
    },
    afterStart: ({ shell }) => shell.openRecoveryModal(RESEARCH.id),
  },
  {
    id: "shell-overlay-recovery-offline-host",
    group: "Overlays",
    label: "Recovery card: machine unreachable",
    route: IN_RESEARCH,
    snapshot: (base) => withHealth(base, [{ type: "health", agent_id: RESEARCH.id, status: "stuck" }]),
    answers: {
      [RESEARCH_RECOVERY_ANSWER]: {
        body: recoveryInfo({
          is_host_offline: true,
          is_backend_unreachable: true,
          unreachable_reason: "Imbue Cloud reports the machine as unreachable.",
        }),
      },
    },
    afterStart: ({ shell }) => shell.openRecoveryModal(RESEARCH.id),
  },
  {
    id: "shell-overlay-update-ready",
    group: "Overlays",
    label: "App update downloaded",
    route: HOME,
    updateState: UPDATE_DOWNLOADED,
  },
  {
    id: "shell-overlay-auto-update-prompt",
    group: "Overlays",
    label: "Turn on automatic updates? (a workspace is out of date)",
    route: HOME,
    answers: { "GET /ui/api/settings": { body: AUTO_UPDATE_UNANSWERED } },
    afterStart: publishResearchUpdate(OUT_OF_DATE, false),
  },
  {
    id: "shell-overlay-update-applying",
    group: "Overlays",
    label: "Workspace update being applied",
    route: IN_RESEARCH,
    afterStart: publishResearchUpdate({ ...OUT_OF_DATE, activity: "APPLYING", started_by: "IMMEDIATE" }, true),
  },
  {
    id: "shell-overlay-error-dialog",
    group: "Overlays",
    label: "Error dialog",
    route: HOME,
    afterStart: async () =>
      (await models.errorDialog()).showErrorDialog({
        title: `Couldn't start "${TAXES.name}"`,
        error: {
          message: "Imbue Cloud did not answer in time.",
          details: "POST /api/v1/workspaces/agent-d4/start\n504 Gateway Timeout after 60s",
        },
        actions: [{ label: "Try again", onclick: () => undefined }],
        isBugReportOffered: true,
        workspaceAgentId: TAXES.id,
      }),
  },
  {
    id: "shell-overlay-web-login-waiting",
    group: "Overlays",
    label: "Sign in with your browser, waiting",
    route: HOME,
    answers: {
      "POST /auth/api/web-login/start": {
        body: { flow_id: "flow-1", login_url: "https://accounts.example/login?flow=flow-1", is_already_running: false },
      },
      "GET /auth/api/web-login/status/*": "pending",
    },
    afterStart: async () => void (await models.webLogin()).webLogin.start("Sign in to use Imbue Cloud workspaces."),
  },
  {
    id: "shell-overlay-web-login-failed",
    group: "Overlays",
    label: "Sign in with your browser, could not start",
    route: HOME,
    answers: { "POST /auth/api/web-login/start": { status: 500, body: { error: "upstream unavailable" } } },
    afterStart: async () => void (await models.webLogin()).webLogin.start(),
  },
  {
    id: "shell-overlay-microphone",
    group: "Overlays",
    label: "Microphone permission prompt",
    route: IN_RESEARCH,
    afterStart: async () =>
      (await models.clientPermissions()).clientPermissionPrompt.show({
        promptId: "prompt-1",
        workspaceId: RESEARCH.id,
        permission: "microphone",
        workspaceName: RESEARCH.name,
        isRememberable: true,
      }),
  },
  {
    id: "shell-overlay-microphone-once",
    group: "Overlays",
    label: "Microphone permission prompt, not rememberable",
    note: "An ask the answer to which cannot be remembered, so the prompt offers no Remember choice.",
    route: IN_RESEARCH,
    afterStart: async () =>
      (await models.clientPermissions()).clientPermissionPrompt.show({
        promptId: "prompt-2",
        workspaceId: RESEARCH.id,
        permission: "microphone",
        workspaceName: RESEARCH.name,
        isRememberable: false,
      }),
  },
  {
    id: "shell-overlay-toasts",
    group: "Overlays",
    label: "Toasts",
    route: HOME,
    afterStart: ({ shell }) => {
      shell.notificationsUi?.showTransientToast("Backup finished", "Research desk was backed up to Imbue Cloud.");
      shell.notificationsUi?.showTransientToast(
        "Microphone blocked",
        "Garden planner asked for the microphone and was refused.",
        { kind: "client-permissions", workspaceId: GARDEN.id, text: "Change" },
      );
    },
  },
  {
    id: "shell-overlay-first-run-cover",
    group: "Overlays",
    label: "First-run cover over a new workspace",
    route: IN_RESEARCH,
    afterStart: async () => (await models.firstRunCover()).firstRunCover.raise(RESEARCH.id, "Welcome to Research desk", null),
  },
];

const windows: Scenario[] = [
  {
    id: "shell-popout",
    group: "Windows",
    label: "Popped-out workspace window",
    route: `/popout/${RESEARCH.id}/win-0f1e`,
  },
  { id: "shell-route-not-found", group: "Windows", label: "Page not found", route: "/no/such/page" },
];

/** Every scenario starts from the world with hex workspace ids. */
function onHexWorld(scenario: Scenario): Scenario {
  const vary = scenario.snapshot ?? ((snapshot: UiSnapshot) => snapshot);
  return { ...scenario, snapshot: () => vary(baseSnapshot()) };
}

const TIMEZONE: WorkspaceTimezoneData = {
  is_available: true,
  timezone: "America/Los_Angeles",
  is_chosen_by_user: false,
  computer_timezone: "America/Los_Angeles",
  is_different_from_computer: false,
  is_switch_offered: false,
  timezone_name: "Pacific Time",
  computer_timezone_name: "Pacific Time",
  timezone_choices: [{ zone: "America/Los_Angeles", label: "UTC-8 Pacific Time" }],
  selected_timezone_choice: "America/Los_Angeles",
};

export const SHELL_SURFACE: Surface = {
  answers: {
    "GET /ui/api/workspaces/*/timezone": { body: TIMEZONE },
    // The verdicts a workspace's page is told of as it loads: none yet.
    "GET /ui/api/inbox/resolutions": { body: { resolutions: [] } },
  },
  scenarios: [...titlebar, ...menus, ...notices, ...overlays, ...windows].map(onHexWorld),
};
