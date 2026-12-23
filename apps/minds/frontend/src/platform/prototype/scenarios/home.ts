// The home page: the account's workspaces, apps, and what is shared with it,
// and the hub pages that hang off a workspace (destroyed, shared, backups,
// destroying, recovery).

import type { UiHealthMessage, UiSharedWorkspace, UiSnapshot, UiWorkspaceEntry } from "../../../generated/ui";
import { OTHER_DEVICE_REMOTE_KIND } from "../../feed/messages";
import { ACCOUNT, ACCOUNT_ID, agentId, GARDEN, LANDING_EXTRAS, NEWSLETTER, RESEARCH, TAXES, WORKSPACES, baseSnapshot, workspace } from "../fixtures";
import type { components } from "../../../generated/connector";
import type { BackupSnapshotSummary, WorkspaceBackupsResponse } from "../../../generated/ui";
import type { DestroyedWorkspaceRow, RecoveryInfo } from "../../../models/backups";
import type { LandingExtras } from "../../../models/create";
import type { CannedAnswer } from "../fakeBackend";
import type { Scenario, Surface } from "../scenario";

const HOME = `/account/${ACCOUNT_ID}`;
const GROUP = "Home";
const CARDS = "Home: cards";
const SHARED = "Home: shared with me";
const PAGES = "Workspace pages";
const CONNECTOR = `/ui/api/passthrough/connector/${ACCOUNT_ID}`;

const HOUR_MS = 60 * 60 * 1000;

/** What the backend says this computer runs for the account, which the Shared workspaces page reads. */
interface HostedAnswer {
  email: string;
  workspace_ids: string[];
}

function isoAgo(ms: number): string {
  return new Date(Date.now() - ms).toISOString();
}

function withWorkspaces(workspaces: UiWorkspaceEntry[], change: (snapshot: UiSnapshot) => UiSnapshot = (s) => s): () => UiSnapshot {
  return () => change(baseSnapshot(workspaces));
}

/** The home page's extras with `overrides`, as the backend answers them. */
function extras(overrides: Partial<LandingExtras>): { "GET /ui/api/create/landing-extras": CannedAnswer } {
  const body: LandingExtras = { ...LANDING_EXTRAS, ...overrides };
  return { "GET /ui/api/create/landing-extras": { body } };
}

function health(agentId: string, overrides: Partial<UiHealthMessage>): UiHealthMessage {
  return { type: "health", agent_id: agentId, status: "healthy", ...overrides };
}

const SHARE_DOMAIN = "r7k2.priya.us1.shares.example";

function share(key: string, overrides: Partial<UiSharedWorkspace> = {}): UiSharedWorkspace {
  return {
    share_key: agentId(key),
    host_id: `host-${key}`,
    workspace_domain: SHARE_DOMAIN,
    owner: { user_id: "user-priya", email: "priya@example.com", display_name: "Priya Raman", profile_picture_url: null },
    status: "accepted",
    granted_via: "user",
    last_seen_at: isoAgo(5 * 60 * 1000),
    latest_grant_at: isoAgo(26 * HOUR_MS),
    targets: [
      { app: "system_interface", display_name: "Book club", link: `https://shell-${key}.${SHARE_DOMAIN}/`, granted_via: "user" },
    ],
    verdict: "admitted",
    verdict_at: isoAgo(HOUR_MS),
    is_manual: false,
    ...overrides,
  };
}

function sharedEntry(name: string, accent: string, value: UiSharedWorkspace): UiWorkspaceEntry {
  return {
    id: value.share_key,
    name,
    accent,
    host_id: value.host_id,
    is_backend_unreachable: false,
    supports_shutdown: false,
    liveness: "",
    account: "",
    create_attempt_state: "",
    is_remote: false,
    location: "",
    is_owned: false,
    share: value,
  };
}

const SHARED_ROWS: UiWorkspaceEntry[] = [
  sharedEntry("Book club", "#5b4a8c", share("5a00")),
  sharedEntry("Family recipes", "#9a4f2a", share("5a01", {
    owner: { user_id: "user-dan", email: "dan.okafor@example.com", display_name: "Dan Okafor", profile_picture_url: null },
    last_seen_at: isoAgo(3 * 24 * HOUR_MS),
    verdict: "offline",
    targets: [{ app: "system_interface", display_name: "Family recipes", link: `https://shell-5a01.${SHARE_DOMAIN}/`, granted_via: "user" }],
  })),
  sharedEntry("Studio launch", "#2a6b7a", share("5a02", {
    owner: { user_id: "user-lee", email: "lee@northwind.example", display_name: null, profile_picture_url: null },
    granted_via: "domain",
    verdict: "refused",
    targets: [{ app: "system_interface", display_name: "Studio launch", link: `https://shell-5a02.${SHARE_DOMAIN}/`, granted_via: "domain" }],
  })),
  sharedEntry("Trip planning", "#3e6b2f", share("5a03", {
    verdict: "misconfigured",
    last_seen_at: null,
    targets: [{ app: "system_interface", display_name: "Trip planning", link: `https://shell-5a03.${SHARE_DOMAIN}/`, granted_via: "user" }],
  })),
  sharedEntry("Neighborhood watch", "#6b2f4a", share("5a04", {
    verdict: "sign_in_failed",
    targets: [{ app: "system_interface", display_name: "Neighborhood watch", link: `https://shell-5a04.${SHARE_DOMAIN}/`, granted_via: "user" }],
  })),
  sharedEntry("Pasted link", "#444444", share("5a05", { is_manual: true, verdict: null, last_seen_at: null,
    targets: [{ app: "system_interface", display_name: "Pasted link", link: `https://shell-5a05.${SHARE_DOMAIN}/`, granted_via: "user" }],
  })),
];

const INVITATIONS: UiWorkspaceEntry[] = [
  sharedEntry("Quarterly planning", "#2f4a6b", share("5a06", {
    status: "invited",
    verdict: null,
    last_seen_at: null,
    latest_grant_at: isoAgo(2 * HOUR_MS),
    owner: { user_id: "user-sam", email: "sam@northwind.example", display_name: "Sam Okafor", profile_picture_url: null },
    targets: [{ app: "system_interface", display_name: "Quarterly planning", link: `https://shell-5a06.${SHARE_DOMAIN}/`, granted_via: "user" }],
  })),
  sharedEntry("Notes", "#6b5a2f", share("5a07", {
    status: "invited",
    verdict: null,
    latest_grant_at: isoAgo(30 * HOUR_MS),
    targets: [{ app: "notes", display_name: "Notes", link: `https://notes-5a07.${SHARE_DOMAIN}/`, granted_via: "user", is_granted_as_app: true }],
  })),
  sharedEntry("Old project", "#555555", share("5a08", { status: "declined", verdict: null })),
];

const SHARED_APP_ROWS: UiWorkspaceEntry[] = [
  sharedEntry("Priya's tools", "#5b4a8c", share("5a09", {
    targets: [
      { app: "kanban", display_name: "Kanban", link: `https://kanban-5a09.${SHARE_DOMAIN}/`, granted_via: "user", is_granted_as_app: true },
      { app: "reading-list", display_name: "Reading list", link: `https://reading-list-5a09.${SHARE_DOMAIN}/`, granted_via: "user", is_granted_as_app: true },
    ],
  })),
];

const WITH_APPS: UiWorkspaceEntry[] = [
  { ...RESEARCH, apps: [{ name: "papers", display_name: "Paper tracker" }, { name: "notes", display_name: "Notes" }, { name: "web", display_name: "Reading room" }] },
  { ...GARDEN, apps: [{ name: "planner", display_name: "Planting calendar" }, { name: "inventory", display_name: "Seed inventory" }] },
  { ...NEWSLETTER, apps: [{ name: "drafts", display_name: "Drafts" }] },
  TAXES,
];

// A sharer's photo: a flat portrait drawn inline, so the prototype fetches nothing.
const PHOTO_URL = `data:image/svg+xml,${encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" fill="#c9a27a"/><circle cx="32" cy="26" r="12" fill="#6b4a32"/><rect x="12" y="42" width="40" height="30" rx="20" fill="#2f4a6b"/></svg>',
)}`;

const OWNERS = {
  priya: { user_id: "user-priya", email: "priya@example.com", display_name: "Priya Raman", profile_picture_url: PHOTO_URL },
  dan: { user_id: "user-dan", email: "dan.okafor@example.com", display_name: "Dan Okafor", profile_picture_url: null },
  lee: { user_id: "user-lee", email: "lee@northwind.example", display_name: null, profile_picture_url: null },
  sam: { user_id: "user-sam", email: "sam@northwind.example", display_name: "Sam Okafor", profile_picture_url: null },
  ana: { user_id: "user-ana", email: "ana.villanueva-castellanos@example.com", display_name: "Ana Villanueva-Castellanos", profile_picture_url: null },
} satisfies Record<string, UiSharedWorkspace["owner"]>;

/** An invitation from `owner`, to a workspace or, given `app`, to one of its apps. */
function invitation(
  key: string,
  name: string,
  accent: string,
  owner: UiSharedWorkspace["owner"],
  hoursAgo: number,
  app?: { name: string; display_name: string },
): UiWorkspaceEntry {
  const target =
    app === undefined
      ? { app: "system_interface", display_name: name, link: `https://shell-${key}.${SHARE_DOMAIN}/`, granted_via: "user" as const }
      : { app: app.name, display_name: app.display_name, link: `https://${app.name}-${key}.${SHARE_DOMAIN}/`, granted_via: "user" as const, is_granted_as_app: true };
  return sharedEntry(name, accent, share(key, {
    owner, status: "invited", verdict: null, last_seen_at: null, latest_grant_at: isoAgo(hoursAgo * HOUR_MS), targets: [target],
  }));
}

const SOME_INVITATIONS: UiWorkspaceEntry[] = [
  invitation("5b00", "Quarterly planning", "#2f4a6b", OWNERS.sam, 2),
  invitation("5b01", "Notes", "#6b5a2f", OWNERS.priya, 30, { name: "notes", display_name: "Notes" }),
  invitation("5b02", "Board games night", "#7a2e45", OWNERS.dan, 50),
];

/** Twelve waiting, for a two-digit count: workspaces and apps, every kind of sharer, a long name, one with no link
 * yet, and two declined. */
const MANY_INVITATIONS: UiWorkspaceEntry[] = [
  ...SOME_INVITATIONS,
  invitation("5b03", "Kanban", "#5b4a8c", OWNERS.priya, 4, { name: "kanban", display_name: "Kanban" }),
  invitation("5b04", "Northwind customer research and interview synthesis, spring round", "#2a6b7a", OWNERS.lee, 6),
  invitation("5b05", "Reading list", "#3e6b2f", OWNERS.ana, 9, { name: "reading-list", display_name: "Reading list" }),
  invitation("5b06", "Wedding", "#9a4f2a", OWNERS.ana, 26),
  invitation("5b07", "Budget tracker", "#2f5d50", OWNERS.sam, 72, { name: "budget", display_name: "Budget tracker" }),
  invitation("5b08", "Garage band", "#8a5a2b", OWNERS.dan, 24 * 5),
  invitation("5b09", "Photo archive", "#4a4a4a", OWNERS.lee, 24 * 9, { name: "photos", display_name: "Photo archive" }),
  invitation("5b0a", "Hiking club", "#3b4a8c", OWNERS.priya, 24 * 20),
  sharedEntry("Not ready yet", "#6b2f4a", share("5b0b", {
    owner: OWNERS.dan, status: "invited", verdict: null, last_seen_at: null, latest_grant_at: isoAgo(HOUR_MS),
    targets: [{ app: "system_interface", display_name: "Not ready yet", link: "", granted_via: "user" }],
  })),
  sharedEntry("Old project", "#555555", share("5b0c", { owner: OWNERS.sam, status: "declined", verdict: null })),
  sharedEntry("Retired wiki", "#555555", share("5b0d", { owner: OWNERS.lee, status: "declined", verdict: null })),
];

const ONLY_DECLINED: UiWorkspaceEntry[] = MANY_INVITATIONS.filter((entry) => entry.share?.status === "declined");

/** A shared app: one target granted as an app. */
function sharedApp(key: string, name: string, owner: UiSharedWorkspace["owner"], overrides: Partial<UiSharedWorkspace> = {}): UiWorkspaceEntry {
  const slug = name.toLowerCase().replace(/[^a-z0-9]+/g, "-");
  return sharedEntry(name, "#444444", share(key, {
    owner,
    targets: [{ app: slug, display_name: name, link: `https://${slug}-${key}.${SHARE_DOMAIN}/`, granted_via: "user", is_granted_as_app: true }],
    ...overrides,
  }));
}

/** Apps from several sharers (each face on its icon's corner), one whose workspace is unreachable, and one from a
 * pasted link, which has no sharer to show. */
const MANY_SHARED_APPS: UiWorkspaceEntry[] = [
  ...SHARED_APP_ROWS,
  sharedApp("5c00", "Expense splitter", OWNERS.dan),
  sharedApp("5c01", "Interview notes", OWNERS.lee),
  sharedApp("5c02", "Seating chart", OWNERS.ana),
  sharedApp("5c03", "Standup bot", OWNERS.priya),
  sharedApp("5c04", "Recipe box", OWNERS.dan, { verdict: "offline", last_seen_at: isoAgo(3 * 24 * HOUR_MS) }),
  sharedApp("5c05", "Pasted dashboard", OWNERS.priya, { is_manual: true }),
];

/** Sixteen apps of the account's own over five workspaces, with long names, and two on a suspended workspace,
 * which cannot be opened. */
const MANY_OWN_APPS: UiWorkspaceEntry[] = [
  ...WITH_APPS.slice(0, 3),
  { ...TAXES, liveness: "RUNNING", apps: [{ name: "receipts", display_name: "Receipts" }, { name: "deductions", display_name: "Deductions checklist and document tracker" }] },
  workspace({
    id: agentId("e30"),
    name: "Side business",
    accent: "#2a6b7a",
    apps: [
      { name: "invoices", display_name: "Invoices" },
      { name: "crm", display_name: "Customers" },
      { name: "orders", display_name: "Orders" },
      { name: "inventory", display_name: "Inventory" },
      { name: "shipping", display_name: "Shipping labels" },
      { name: "analytics", display_name: "Weekly sales analytics" },
    ],
  }),
  workspace({
    id: agentId("e31"),
    name: "Suspended workspace",
    accent: "#6b2f4a",
    liveness: "STOPPED",
    stop_kind: "suspension",
    apps: [{ name: "journal", display_name: "Journal" }, { name: "habits", display_name: "Habits" }],
  }),
];

/** One card in each state a live, owned workspace can be in. */
const CARD_STATES: UiWorkspaceEntry[] = [
  workspace({ id: agentId("e1e"), name: "Running", accent: "#2f5d50" }),
  workspace({ id: agentId("e21"), name: "Stopped", accent: "#7a2e45", liveness: "STOPPED" }),
  workspace({ id: agentId("e20"), name: "Starting", accent: "#3b4a8c", liveness: "STARTING" }),
  workspace({ id: agentId("e22"), name: "Stopping", accent: "#8a5a2b", liveness: "STOPPING" }),
  workspace({ id: agentId("e25"), name: "Status unknown", accent: "#4a4a4a", liveness: "UNKNOWN" }),
  workspace({ id: agentId("e1b"), name: "Restart only (no shutdown)", accent: "#2a6b7a", supports_shutdown: false, liveness: "" }),
  workspace({ id: agentId("e15"), name: "Held for maintenance", accent: "#5b4a8c", liveness: "STOPPED", stop_kind: "maintenance" }),
  workspace({ id: agentId("e24"), name: "Suspended", accent: "#6b2f4a", liveness: "STOPPED", stop_kind: "suspension" }),
  workspace({ id: agentId("e1d"), name: "Retired machine", accent: "#555555", liveness: "STOPPED", stop_kind: "retired" }),
  workspace({ id: agentId("e09"), name: "Keys locked", accent: "#2f4a6b", key_state: "locked" }),
  workspace({ id: agentId("e0b"), name: "Keys syncing", accent: "#3e6b2f", key_state: "syncing" }),
  workspace({ id: agentId("e0a"), name: "Keys rejected", accent: "#9a4f2a", key_state: "rejected" }),
  workspace({ id: agentId("e19"), name: "Not syncing", accent: "#6b5a2f", record_sync_failure: "The account server refused the write (403)." }),
  workspace({ id: agentId("e01"), name: "Can't connect", accent: "#2f5d50", is_device_cannot_connect: true }),
  workspace({ id: agentId("e23"), name: "Not responding", accent: "#7a2e45" }),
  workspace({ id: agentId("e18"), name: "Reconnecting", accent: "#3b4a8c" }),
  workspace({ id: agentId("e1c"), name: "Restarting", accent: "#8a5a2b" }),
  workspace({ id: agentId("e1a"), name: "Restart failed", accent: "#4a4a4a" }),
];

const CARD_HEALTH: UiHealthMessage[] = [
  health(agentId("e01"), { status: "stuck" }),
  health(agentId("e23"), { status: "stuck" }),
  health(agentId("e18"), { status: "recovering", recovery_kind: "start" }),
  health(agentId("e1c"), { status: "recovering", recovery_kind: "restart" }),
  health(agentId("e1a"), { status: "recovery_failed", recovery_kind: "restart", error: "The machine did not come back within 5 minutes." }),
];

/** Rows that are not a live workspace: create attempts, destroys, and workspaces known only from a synced record. */
const OTHER_ROWS: UiWorkspaceEntry[] = [
  RESEARCH,
  workspace({ id: agentId("e07"), name: "Old experiments", accent: "#4a4a4a" }),
  workspace({ id: agentId("e06"), name: "Scratchpad", accent: "#6b2f4a" }),
  workspace({ id: "create-attempt-c0ffee00", name: "Recipe box", accent: "#9a4f2a", host_id: "", create_attempt_state: "creating" }),
  workspace({ id: "create-attempt-c0ffee11", name: "Photo archive", accent: "#2a6b7a", host_id: "", create_attempt_state: "interrupted" }),
  workspace({ id: "create-attempt-c0ffee22", name: "Job search", accent: "#3e6b2f", host_id: "", create_attempt_state: "failed" }),
  workspace({ id: agentId("e0c"), name: "Home server", accent: "#5b4a8c", is_remote: true, remote_kind: OTHER_DEVICE_REMOTE_KIND, location: "Maya's MacBook Air", liveness: "", supports_shutdown: false }),
  workspace({ id: agentId("e02"), name: "Shared drive", accent: "#2f4a6b", is_remote: true, remote_kind: "cloud", location: "AWS", liveness: "", supports_shutdown: false }),
  workspace({ id: agentId("e05"), name: "Side project", accent: "#6b5a2f", is_remote: true, remote_kind: "cloud", location: "Imbue Cloud", liveness: "", supports_shutdown: false }),
  workspace({ id: agentId("e03"), name: "Analytics", accent: "#2f5d50", is_remote: true, remote_kind: "cloud", location: "GCP", liveness: "", supports_shutdown: false }),
  workspace({ id: agentId("e04"), name: "Journal", accent: "#7a2e45", is_remote: true, remote_kind: "cloud", location: "Imbue Cloud", liveness: "", supports_shutdown: false, backup_access: "locked" }),
];

const MANY: UiWorkspaceEntry[] = [
  ...WORKSPACES,
  workspace({ id: agentId("e0d"), name: "Reading list", accent: "#5b4a8c" }),
  workspace({ id: agentId("e0e"), name: "Wedding planning", accent: "#9a4f2a" }),
  workspace({ id: agentId("e0f"), name: "Home renovation", accent: "#2a6b7a", liveness: "STOPPED" }),
  workspace({ id: agentId("e10"), name: "Language practice", accent: "#3e6b2f" }),
  workspace({ id: agentId("e11"), name: "Fitness log", accent: "#6b2f4a" }),
  workspace({ id: agentId("e12"), name: "Podcast research with a long name that wraps", accent: "#2f4a6b" }),
  workspace({ id: agentId("e13"), name: "Kids' school", accent: "#6b5a2f", liveness: "STOPPED" }),
  workspace({ id: agentId("e14"), name: "Volunteer roster", accent: "#4a4a4a" }),
];

// The hub pages around a workspace.

function destroyedPayload(rows: DestroyedWorkspaceRow[]): { retention_days: number; rows: DestroyedWorkspaceRow[] } {
  return { retention_days: 30, rows };
}

const DESTROYED_ROWS: DestroyedWorkspaceRow[] = [
  {
    agent_id: agentId("e16"),
    display_name: "Old blog",
    is_orphan: false,
    account_label: ACCOUNT.email,
    destroyed_at_display: "Dec 9",
    days_left_display: "25 days left",
    has_backup: true,
    can_download: true,
    is_locked: false,
    can_delete: true,
    delete_hint: "",
    size_display: "1.2 GB",
  },
  {
    agent_id: agentId("e08"),
    display_name: "Holiday cards",
    is_orphan: false,
    account_label: ACCOUNT.email,
    destroyed_at_display: "Nov 30",
    days_left_display: "16 days left",
    has_backup: true,
    can_download: false,
    is_locked: true,
    can_delete: true,
    delete_hint: "",
    size_display: "340 MB",
  },
  {
    agent_id: agentId("e1f"),
    display_name: "Scratchpad",
    is_orphan: false,
    account_label: ACCOUNT.email,
    destroyed_at_display: "Nov 21",
    days_left_display: "7 days left",
    has_backup: false,
    can_download: false,
    is_locked: false,
    can_delete: false,
    delete_hint: "",
  },
  {
    agent_id: agentId("e17"),
    display_name: agentId("4f1c9e"),
    is_orphan: true,
    account_label: "",
    destroyed_at_display: "",
    days_left_display: "2 days left",
    has_backup: true,
    can_download: true,
    is_locked: false,
    can_delete: true,
    delete_hint: "",
  },
];

type ShareRecord = components["schemas"]["ShareRecord"];
type WorkspaceRecord = components["schemas"]["WorkspaceRecordResponse"];

function shareRecord(hostId: string, workspaceId: string | null, overrides: Partial<ShareRecord> = {}): ShareRecord {
  return {
    created_at: "2026-10-02 14:31:07.123456+00:00",
    entry_label: null,
    host_id: hostId,
    last_seen_at: new Date(Date.now() - 5 * 60 * 1000).toISOString(),
    last_tunnel_login_at: null,
    listing_version: 1,
    media_port: null,
    needs_reshare: false,
    region: "us1",
    share_label: null,
    state: "active",
    updated_at: null,
    user_id: ACCOUNT_ID,
    workspace_domain: `${hostId.slice(5)}.maya.us1.shares.example`,
    workspace_id: workspaceId,
    ...overrides,
  };
}

function shareList(shares: ShareRecord[]): components["schemas"]["ShareListResponse"] {
  return { shares };
}

function workspaceRecord(entry: UiWorkspaceEntry, overrides: Partial<WorkspaceRecord> = {}): WorkspaceRecord {
  return {
    agent_id: entry.id,
    color: entry.accent,
    created_at: "2026-09-01T10:00:00Z",
    destroyed_at: null,
    device_label: "Maya's Mac mini",
    display_name: entry.name,
    encrypted_secrets: null,
    host_id: entry.host_id ?? "",
    hosting_device_id: null,
    provider_kind: "imbue_cloud",
    record_format: 1,
    restored_from_host_id: null,
    revision: 1,
    state: "active",
    updated_at: "2026-12-01T10:00:00Z",
    ...overrides,
  };
}

const RECORDS: components["schemas"]["WorkspaceRecordListResponse"] = {
  records: [
    workspaceRecord(RESEARCH),
    workspaceRecord(NEWSLETTER, { device_label: "Maya's MacBook Air" }),
    workspaceRecord(GARDEN),
    workspaceRecord(workspace({ id: agentId("e16"), name: "Old blog" }), { state: "destroyed", destroyed_at: "2026-12-09T10:00:00Z" }),
  ],
  shared_agent_ids: [],
  shared_with_me_matches: null,
};

const SHARES: ShareRecord[] = [
  shareRecord(RESEARCH.host_id ?? "", RESEARCH.id),
  shareRecord(NEWSLETTER.host_id ?? "", NEWSLETTER.id, { last_seen_at: "2026-12-12 08:15:00+00:00" }),
  shareRecord(GARDEN.host_id ?? "", GARDEN.id, { state: "suspended" }),
  shareRecord("host-e16", agentId("e16")),
  shareRecord("host-9d2e71", agentId("9d2e71")),
];

const BACKUP_SNAPSHOTS: BackupSnapshotSummary[] = Array.from({ length: 8 }, (_, index) => {
  const snapshotId = `5f3a${(9071 + index * 37).toString(16)}e2c1d4b7`;
  return {
    snapshot_id: snapshotId,
    short_id: snapshotId.slice(0, 8),
    time: new Date(Date.UTC(2026, 11, 14 - index, 3, 12)).toISOString(),
    total_size_bytes: 1_240_000_000 - index * 3_100_000,
  };
});

function backupListing(snapshots: BackupSnapshotSummary[], total: number): WorkspaceBackupsResponse {
  return { agent_id: RESEARCH.id, is_backing_up: false, is_configured: true, snapshots, snapshots_total: total };
}

/** The backup service check's answer, as the Backups page reads it. */
interface BackupCheck {
  check_state: "OK" | "PROBLEMS" | "OFFLINE" | "UNKNOWN";
  problems: string[];
  installed_version: string | null;
  minimum_version: string | null;
  update_target_version: string | null;
  check_detail: string;
  is_verification_enabled: boolean;
}

const BACKUP_CHECK_OK: BackupCheck = {
  check_state: "OK",
  problems: [],
  installed_version: "0.5.2",
  minimum_version: "0.5.0",
  update_target_version: null,
  check_detail: "",
  is_verification_enabled: true,
};

function backupsScenario(id: string, label: string, listing: WorkspaceBackupsResponse, check: BackupCheck): Scenario {
  return home({
    id,
    group: PAGES,
    label,
    route: `/workspace/${RESEARCH.id}/backups`,
    answers: {
      // A workspace that serves no status routes is listed by this computer.
      [`GET /ui/api/passthrough/workspace/${RESEARCH.id}/system_interface/api/workspace/status`]: { status: 404, body: {} },
      [`GET /api/v1/workspaces/operations/backup/${RESEARCH.id}`]: { status: 404, body: {} },
      [`GET /api/v1/workspaces/${RESEARCH.id}/backups`]: { body: listing },
      [`GET /api/v1/workspaces/${RESEARCH.id}/backup-check`]: { body: check },
    },
  });
}

/** The destroy operation's status, as its poll answers it. */
interface DestroyStatusAnswer {
  status: "RUNNING" | "CONFIRMING" | "FAILED";
}

/** One frame of the destroy operation's log stream. */
interface DestroyLogFrame {
  log?: string;
  done?: boolean;
  status?: string;
}

const DESTROY_LOG: DestroyLogFrame[] = [
  { log: "Stopping the workspace's agents...\n" },
  { log: "Taking a final backup (1.2 GB)...\n" },
  { log: "Backup 5f3a2c1e saved.\n" },
  { log: "Releasing the machine...\n" },
];

function destroyingScenario(id: string, label: string, status: DestroyStatusAnswer["status"]): Scenario {
  const frames: DestroyLogFrame[] =
    status === "FAILED" ? [...DESTROY_LOG, { log: "Error: the provider did not release the machine within 10 minutes.\n" }] : DESTROY_LOG;
  const answer: DestroyStatusAnswer = { status };
  return home({
    id,
    group: PAGES,
    label,
    route: `/destroying/${RESEARCH.id}`,
    snapshot: withWorkspaces(WORKSPACES, (snapshot) => ({
      ...snapshot,
      workspaces: { ...snapshot.workspaces, destroying_agent_ids: [RESEARCH.id] },
    })),
    answers: { [`GET /api/v1/workspaces/operations/destroy/${RESEARCH.id}`]: { body: answer } },
    streams: { [`/api/v1/workspaces/operations/destroy/${RESEARCH.id}/logs`]: frames.map((frame) => JSON.stringify(frame)) },
  });
}

function recoveryInfo(overrides: Partial<RecoveryInfo>): RecoveryInfo {
  return {
    agent_id: RESEARCH.id,
    workspace_name: RESEARCH.name,
    health: "stuck",
    health_error: "",
    recovery_kind: null,
    ssh_command: "ssh -i ~/.imbue/keys/research root@34.82.10.4",
    is_host_offline: false,
    device_environment: "NONE",
    is_backend_unreachable: false,
    provider_label: "Imbue Cloud",
    unreachable_reason: "",
    is_device_cannot_connect: false,
    device_error_detail: "",
    ...overrides,
  };
}

function recoveryScenario(id: string, label: string, reading: Partial<UiHealthMessage>, info: Partial<RecoveryInfo>): Scenario {
  return home({
    id,
    group: PAGES,
    label,
    route: `/agents/${RESEARCH.id}/recovery`,
    snapshot: withWorkspaces(WORKSPACES, (snapshot) => ({ ...snapshot, health: [health(RESEARCH.id, reading)] })),
    answers: { [`GET /ui/api/workspaces/${RESEARCH.id}/recovery-info`]: { body: recoveryInfo({ health: reading.status, ...info }) } },
    // A recovery in flight follows its operation's log, which stays open with nothing new to say.
    streams: { [`/api/v1/workspaces/operations/restart/${RESEARCH.id}/logs`]: [] },
  });
}

const home = (overrides: Omit<Scenario, "route" | "group"> & { group?: string; route?: string }): Scenario => ({
  group: GROUP,
  route: HOME,
  ...overrides,
});

export const HOME_SURFACE: Surface = {
  answers: {
    "GET /ui/api/destroyed-workspaces": { body: destroyedPayload(DESTROYED_ROWS) },
    [`GET /api/v1/account-shares/${ACCOUNT_ID}/hosted`]: { body: { email: ACCOUNT.email, workspace_ids: [RESEARCH.id] } satisfies HostedAnswer },
    [`GET ${CONNECTOR}/shares`]: { body: shareList(SHARES) },
    [`GET ${CONNECTOR}/sync/records`]: { body: RECORDS },
  },
  scenarios: [
    home({ id: "home-several", label: "Several workspaces" }),
    home({ id: "home-empty", label: "No workspaces yet", snapshot: withWorkspaces([]) }),
    home({ id: "home-one", label: "One workspace", snapshot: withWorkspaces(WORKSPACES.slice(0, 1)) }),
    home({ id: "home-many", label: "Twelve workspaces", snapshot: withWorkspaces(MANY) }),
    home({
      id: "home-discovering",
      label: "Discovering workspaces",
      note: "Discovery has not finished and nothing is listed yet.",
      snapshot: withWorkspaces([]),
      answers: extras({ is_discovery_complete: false }),
    }),
    home({
      id: "home-extras-loading",
      label: "Extras still loading",
      note: "The home page's extras have not answered: the list shows, the discovery line waits.",
      snapshot: withWorkspaces([]),
      answers: { "GET /ui/api/create/landing-extras": "pending" },
    }),
    home({
      id: "home-extras-failed",
      label: "Extras failed to load",
      note: "The error notice at the top, with Retry.",
      answers: { "GET /ui/api/create/landing-extras": { status: 500, body: { error: "internal error" } } },
    }),
    home({
      id: "home-other-accounts",
      label: "Empty, other accounts have workspaces",
      note: "The notice pointing at the window's other accounts.",
      snapshot: withWorkspaces([], (snapshot) => ({
        ...snapshot,
        accounts: {
          ...snapshot.accounts,
          accounts: [{ ...ACCOUNT, workspace_count: 0 }, { user_id: "user-maya-work", email: "maya@northwind.example", display_name: "Maya (Northwind)", workspace_count: 3 }],
        },
        workspaces: { ...snapshot.workspaces, workspace_count_by_account_id: { [ACCOUNT_ID]: 0, "user-maya-work": 3 } },
      })),
    }),
    home({
      id: "home-locked-account",
      label: "Synced workspaces locked",
      note: "The master password banner at the top.",
      answers: extras({ locked_account_emails: [ACCOUNT.email] }),
    }),
    home({
      id: "home-master-password-removed",
      label: "Master password removed elsewhere",
      answers: extras({ master_password_removed_account_emails: [ACCOUNT.email] }),
    }),
    home({
      id: "home-apps",
      label: "Apps tab",
      snapshot: withWorkspaces([...WITH_APPS, ...SHARED_APP_ROWS]),
      afterStart: () => clickTab("Apps"),
    }),
    home({
      id: "home-apps-empty",
      label: "Apps tab, no apps",
      afterStart: () => clickTab("Apps"),
    }),
    home({
      id: "home-apps-many",
      label: "Apps tab, many apps",
      note: "Sixteen of the account's own over five workspaces (two faded: their workspace is suspended), and shared apps with their sharer's face as a badge: one unreachable, one pasted with no face.",
      snapshot: withWorkspaces([...MANY_OWN_APPS, ...MANY_SHARED_APPS]),
      afterStart: () => clickTab("Apps"),
    }),
    home({
      id: "home-apps-shared-only",
      label: "Apps tab, only shared apps",
      snapshot: withWorkspaces([...WORKSPACES, ...MANY_SHARED_APPS]),
      afterStart: () => clickTab("Apps"),
    }),

    home({
      id: "home-cards-states",
      group: CARDS,
      label: "Every live card state",
      note: "One card per lifecycle, hold, key, sync and health state; each card is named for its state.",
      snapshot: withWorkspaces(CARD_STATES, (snapshot) => ({ ...snapshot, health: CARD_HEALTH })),
    }),
    home({
      id: "home-cards-other-rows",
      group: CARDS,
      label: "Create attempts, destroys, remote rows",
      note: "Creating / interrupted / failed creates, a destroy in flight, one awaiting confirmation, a failed destroy, and workspaces known only from a synced record.",
      snapshot: withWorkspaces(OTHER_ROWS, (snapshot) => ({
        ...snapshot,
        workspaces: {
          ...snapshot.workspaces,
          destroying_agent_ids: [agentId("e07"), agentId("e06")],
          remote_workspace_states: {
            [agentId("e02")]: { state: "connecting" },
            [agentId("e05")]: { state: "unreachable" },
            [agentId("e03")]: { state: "error", detail: "ssh: connect to host 34.82.10.4 port 22: Connection timed out" },
            [agentId("e04")]: { state: "locked" },
          },
        },
      })),
      answers: extras({
        destroying_status_by_agent_id: { [agentId("e07")]: "destroying", [agentId("e06")]: "confirming" },
        orphaned_failed_destroys: [{ agent_id: agentId("e17"), name: "Holiday cards", accent: "#7a2e45" }],
      }),
    }),
    home({
      id: "home-cards-discovery-blocked",
      group: CARDS,
      label: "Discovery down: every status unknown",
      snapshot: withWorkspaces(WORKSPACES, (snapshot) => ({ ...snapshot, discovery_health: { type: "discovery_health", state: "blocked" } })),
    }),
    home({
      id: "home-cards-offline",
      group: CARDS,
      label: "This computer offline",
      snapshot: withWorkspaces(WORKSPACES, (snapshot) => ({
        ...snapshot,
        environment: { type: "environment", state: "OFFLINE" },
        health: WORKSPACES.map((entry) => health(entry.id, { status: "stuck" })),
      })),
    }),

    home({
      id: "home-shared",
      group: SHARED,
      label: "Shared with me, every verdict",
      note: "Online, offline, refused, misconfigured, sign-in failed, and a pasted link not yet opened.",
      snapshot: withWorkspaces([...WORKSPACES, ...SHARED_ROWS]),
    }),
    home({
      id: "home-invitations",
      group: SHARED,
      label: "Invitations tab",
      note: "A workspace invitation, an app invitation, and one declined.",
      snapshot: withWorkspaces([...WORKSPACES, ...INVITATIONS]),
      afterStart: () => clickTab("Invitations"),
    }),
    home({
      id: "home-invitations-waiting",
      group: SHARED,
      label: "Invitations waiting, seen from Workspaces",
      note: "The Invitations tab's count badge (3) while another tab is open.",
      snapshot: withWorkspaces([...WORKSPACES, ...SOME_INVITATIONS]),
    }),
    home({
      id: "home-invitations-many",
      group: SHARED,
      label: "Invitations tab, twelve waiting",
      note: "A two-digit badge; workspaces and apps from every kind of sharer, a long name, one with no link yet (Join off), and two declined.",
      snapshot: withWorkspaces([...WORKSPACES, ...MANY_INVITATIONS]),
      afterStart: () => clickTab("Invitations"),
    }),
    home({
      id: "home-invitations-declined-only",
      group: SHARED,
      label: "Invitations tab, only declined",
      note: "The tab stays for the declined ones, with no count.",
      snapshot: withWorkspaces([...WORKSPACES, ...ONLY_DECLINED]),
      afterStart: () => clickTab("Invitations"),
    }),
    home({
      id: "home-shared-empty",
      group: SHARED,
      label: "Nothing shared, paste-a-link field",
    }),
    home({
      id: "home-destroyed",
      group: PAGES,
      label: "Recently destroyed",
      route: `${HOME}/workspaces/destroyed`,
      note: "A backup to download, one locked behind the master password, one with no backup, and an orphan.",
    }),
    home({
      id: "home-destroyed-empty",
      group: PAGES,
      label: "Recently destroyed, none",
      route: `${HOME}/workspaces/destroyed`,
      answers: { "GET /ui/api/destroyed-workspaces": { body: destroyedPayload([]) } },
    }),
    home({
      id: "home-destroyed-error",
      group: PAGES,
      label: "Recently destroyed, failed to load",
      route: `${HOME}/workspaces/destroyed`,
      answers: { "GET /ui/api/destroyed-workspaces": { status: 500, body: { error: "Could not read the account's workspace records." } } },
    }),
    home({
      id: "home-shares",
      group: PAGES,
      label: "Shared workspaces",
      route: `${HOME}/workspaces/shared`,
      note: "Hosted here, hosted on another device, suspended, and two likely-leaked shares (workspace destroyed, workspace unknown).",
    }),
    home({
      id: "home-shares-empty",
      group: PAGES,
      label: "Shared workspaces, none",
      route: `${HOME}/workspaces/shared`,
      answers: { [`GET ${CONNECTOR}/shares`]: { body: shareList([]) } },
    }),
    home({
      id: "home-shares-error",
      group: PAGES,
      label: "Shared workspaces, failed to load",
      route: `${HOME}/workspaces/shared`,
      answers: { [`GET ${CONNECTOR}/shares`]: { status: 503, body: { detail: "Service unavailable" } } },
    }),
    backupsScenario("home-backups", "Backups", backupListing(BACKUP_SNAPSHOTS, 23), BACKUP_CHECK_OK),
    backupsScenario("home-backups-empty", "Backups, none yet", backupListing([], 0), BACKUP_CHECK_OK),
    backupsScenario("home-backups-off", "Backups turned off", { ...backupListing([], 0), is_configured: false }, BACKUP_CHECK_OK),
    backupsScenario(
      "home-backups-error",
      "Backups, history failed to load",
      { ...backupListing([], 0), snapshots_error: "Fatal: unable to open repository: 403 Forbidden" },
      BACKUP_CHECK_OK,
    ),
    recoveryScenario("home-recovery-stuck", "Recovery: not responding", { status: "stuck" }, {}),
    recoveryScenario("home-recovery-reconnecting", "Recovery: reconnecting", { status: "recovering", recovery_kind: "start" }, { health: "recovering", recovery_kind: "start" }),
    recoveryScenario("home-recovery-restarting", "Recovery: restarting", { status: "recovering", recovery_kind: "restart" }, { health: "recovering", recovery_kind: "restart" }),
    recoveryScenario(
      "home-recovery-failed",
      "Recovery: restart failed",
      { status: "recovery_failed", recovery_kind: "restart", error: "The machine did not come back within 5 minutes." },
      { health: "recovery_failed", recovery_kind: "restart", health_error: "The machine did not come back within 5 minutes.", recovery_failure_cause: "STEP_FAILED" },
    ),
    recoveryScenario("home-recovery-host-offline", "Recovery: machine offline", { status: "stuck" }, { is_host_offline: true }),
    recoveryScenario("home-recovery-device-offline", "Recovery: this computer offline", { status: "stuck" }, { device_environment: "OFFLINE" }),
    recoveryScenario("home-recovery-provider", "Recovery: provider unreachable", { status: "stuck" }, {
      is_backend_unreachable: true,
      provider_label: "Docker",
      unreachable_reason: "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?",
      unreachable_remediation: "start Docker",
    }),
    recoveryScenario("home-recovery-access-rejected", "Recovery: access key rejected", { status: "stuck" }, {
      is_backend_unreachable: true,
      is_access_rejected: true,
      provider_label: "Imbue Cloud",
      unreachable_reason: "Permission denied (publickey).",
    }),
    recoveryScenario("home-recovery-cannot-connect", "Recovery: can't connect from this device", { status: "stuck" }, {
      is_device_cannot_connect: true,
      device_error_detail: "ssh: connect to host 34.82.10.4 port 22: Operation timed out",
    }),
    destroyingScenario("home-destroying", "Destroying", "RUNNING"),
    destroyingScenario("home-destroying-confirming", "Destroying, confirming removal", "CONFIRMING"),
    destroyingScenario("home-destroying-failed", "Destroy failed", "FAILED"),
    home({
      id: "home-shared-link",
      group: PAGES,
      label: "Opened a shared link",
      route: "/shared/host-5a00",
      note: "The invitation email's landing: refreshes the listing and lands on the tile.",
      snapshot: withWorkspaces([...WORKSPACES, ...SHARED_ROWS]),
    }),
  ],
};

/** Choose a home tab by its label, as a click would. */
function clickTab(label: string): void {
  const tab = [...document.querySelectorAll<HTMLElement>("[role=tab], button")].find((element) =>
    element.textContent?.trim().startsWith(label),
  );
  tab?.click();
}
