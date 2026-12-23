// The made-up world the prototype's scenarios vary: one person signed in,
// a handful of workspaces, and the backend's ordinary answers about them.
// Content is written to read like real use, since the point is to judge how
// the app looks.

import type { UpdateState } from "../../electron-bridge";
import type { LandingExtras } from "../../models/create";
import type { SettingsOverview } from "../../models/settings";
import type {
  UiAccountEntry,
  UiBootstrapSeed,
  UiNotificationEntry,
  UiSnapshot,
  UiWorkspaceEntry,
} from "../../generated/ui";

export const ACCOUNT_ID = "user-maya";

export const ACCOUNT: UiAccountEntry = {
  user_id: ACCOUNT_ID,
  email: "maya.chen@example.com",
  display_name: "Maya Chen",
  workspace_count: 4,
};

export const SECOND_ACCOUNT: UiAccountEntry = {
  user_id: "user-maya-work",
  email: "maya@northwind.example",
  display_name: "Maya (Northwind)",
  workspace_count: 1,
};

/** A workspace's agent id from a short hex tag: the shell recognizes a workspace in a route only by an id of the
 * form `agent-<hex>` (views/shell/classify.ts), and its host's id is `host-<the same hex>`. */
export function agentId(hex: string): string {
  return `agent-${hex}`;
}

export function workspace(overrides: Partial<UiWorkspaceEntry> & Pick<UiWorkspaceEntry, "id" | "name">): UiWorkspaceEntry {
  return {
    accent: "#2f5d50",
    account: ACCOUNT.email,
    account_user_id: ACCOUNT_ID,
    host_id: overrides.id.replace(/^agent-/, "host-"),
    is_backend_unreachable: false,
    supports_shutdown: true,
    liveness: "RUNNING",
    create_attempt_state: "",
    is_remote: false,
    is_owned: true,
    location: "",
    provider_label: "Imbue Cloud",
    apps: [],
    ...overrides,
  };
}

export const RESEARCH = workspace({ id: agentId("a1"), name: "Research desk", accent: "#2f5d50" });
export const GARDEN = workspace({ id: agentId("b2"), name: "Garden planner", accent: "#8a5a2b", provider_label: "This computer" });
export const NEWSLETTER = workspace({ id: agentId("c3"), name: "Newsletter", accent: "#3b4a8c" });
export const TAXES = workspace({ id: agentId("d4"), name: "Taxes 2026", accent: "#7a2e45", liveness: "STOPPED" });

export const WORKSPACES: UiWorkspaceEntry[] = [RESEARCH, GARDEN, NEWSLETTER, TAXES];

export function notification(id: string, overrides: Partial<UiNotificationEntry> = {}): UiNotificationEntry {
  return {
    id,
    kind: "permission_request",
    created_at: "2026-12-14T08:40:00Z",
    is_resolved: false,
    outcome: null,
    title: "Gmail access",
    body: "wants to read your newsletter drafts",
    request_id: `req-${id}`,
    chat_agent_id: "",
    workspace_agent_id: NEWSLETTER.id,
    workspace_name: NEWSLETTER.name,
    workspace_accent: NEWSLETTER.accent,
    service_name: "gmail",
    ...overrides,
  };
}

export const BASE_SEED: UiBootstrapSeed = {
  accent: "",
  account_id: ACCOUNT_ID,
  is_mac: true,
  is_onboarding_complete: true,
  mngr_forward_origin: "",
};

export function baseSnapshot(workspaces: UiWorkspaceEntry[] = WORKSPACES): UiSnapshot {
  return {
    accounts: {
      type: "accounts",
      account_id: ACCOUNT_ID,
      has_accounts: true,
      accounts: [ACCOUNT],
      signed_out_accounts: [],
    },
    device_resources: { type: "device_resources", view: null },
    discovery_health: { type: "discovery_health", state: "healthy" },
    environment: { type: "environment", state: "NONE" },
    health: [],
    notifications: { type: "notifications", entries: [], unresolved_count: 0, is_snapshot: true },
    providers: {
      type: "providers",
      accounts: [],
      device_providers: [],
      last_event_at: "2026-12-14T09:00:00Z",
      last_full_snapshot_at: "2026-12-14T09:00:00Z",
    },
    requests: { type: "requests", count: 0, request_ids: [] },
    workspace_updates: { type: "workspace_update_facts", facts: {}, update_window: "02:00–05:00" },
    workspaces: {
      type: "workspaces",
      account_id: ACCOUNT_ID,
      workspaces,
      destroying_agent_ids: [],
      restorable_workspace_ids: workspaces.flatMap((entry) => [entry.id, entry.host_id ?? ""]).filter(Boolean),
      remote_workspace_states: {},
      is_shared_listing_read: true,
      workspace_count_by_account_id: { [ACCOUNT_ID]: workspaces.length },
    },
  };
}

export const LANDING_EXTRAS: LandingExtras = {
  destroying_status_by_agent_id: {},
  orphaned_failed_destroys: [],
  locked_account_emails: [],
  master_password_removed_account_emails: [],
  is_discovery_complete: true,
  has_restorable_workspaces: false,
};

export const SETTINGS_OVERVIEW: SettingsOverview = {
  report_unexpected_errors: true,
  version: "0.6.2",
  update_window_start_hour: 2,
  update_window_end_hour: 5,
  is_auto_update_enabled: true,
  auto_update_prompt_decision: "accepted",
};

/** Notifications as they pile up over a few days: requests waiting, an agent's message, and two answered. */
export const SEVERAL_NOTIFICATIONS: UiNotificationEntry[] = [
  notification("n1"),
  notification("n2", {
    kind: "agent_message",
    title: "Literature review",
    body: "I finished the literature summary on soil carbon. Want me to draft the intro next?",
    request_id: "",
    chat_agent_id: "chat-research",
    workspace_agent_id: RESEARCH.id,
    workspace_name: RESEARCH.name,
    workspace_accent: RESEARCH.accent,
    service_name: "",
    created_at: "2026-12-14T08:12:00Z",
  }),
  notification("n3", {
    title: "Google Calendar access",
    body: "wants to add planting reminders to your calendar",
    workspace_agent_id: GARDEN.id,
    workspace_name: GARDEN.name,
    workspace_accent: GARDEN.accent,
    service_name: "google_calendar",
    created_at: "2026-12-13T17:30:00Z",
  }),
  notification("n4", {
    title: "GitHub access",
    body: "wanted to open an issue on your newsletter repo",
    is_resolved: true,
    outcome: "approved",
    service_name: "github",
    created_at: "2026-12-12T10:05:00Z",
  }),
  notification("n5", {
    title: "Slack access",
    body: "wanted to post in #general",
    is_resolved: true,
    outcome: "denied",
    service_name: "slack",
    created_at: "2026-12-11T15:45:00Z",
  }),
];

export function withNotifications(snapshot: UiSnapshot, entries: UiNotificationEntry[]): UiSnapshot {
  return {
    ...snapshot,
    notifications: {
      type: "notifications",
      entries,
      unresolved_count: entries.filter((entry) => !entry.is_resolved).length,
      is_snapshot: true,
    },
  };
}

/** The requests waiting on an answer, one in each of `workspaceIds`. */
export function withPendingRequests(snapshot: UiSnapshot, workspaceIds: string[]): UiSnapshot {
  return {
    ...snapshot,
    requests: {
      type: "requests",
      count: workspaceIds.length,
      request_ids: workspaceIds.map((id, index) => `req-${index}`),
      workspace_agent_ids: workspaceIds,
      workspace_agent_id_by_request_id: Object.fromEntries(workspaceIds.map((id, index) => [`req-${index}`, id])),
    },
  };
}

/** Two accounts signed in, and when `signedOut`, a third whose sign-in lapsed. */
export function withAccounts(snapshot: UiSnapshot, signedOut: boolean): UiSnapshot {
  return {
    ...snapshot,
    accounts: {
      ...snapshot.accounts,
      accounts: [ACCOUNT, SECOND_ACCOUNT],
      signed_out_accounts: signedOut
        ? [{ user_id: "user-old", email: "maya.old@example.org", display_name: "", workspace_count: 1 }]
        : [],
    },
  };
}

/** The app's next version, downloaded and waiting for a restart. */
export const UPDATE_DOWNLOADED: UpdateState = {
  channel: "stable",
  currentVersion: "0.6.2",
  available: ["stable", "beta", "alpha"],
  status: { type: "update-downloaded", channel: "stable", currentVersion: "0.6.2", version: "0.6.3" },
  lastCheckedAt: "2026-12-14T09:12:00Z",
  downloadedVersion: "0.6.3",
  installPolicy: "on-quit",
};
