// The rows of "Shared with me": the connector's listing joined with the
// account's own entry for each share. The desktop's backend builds the same
// rows for its workspaces frame (shared_with_me_store.py), so the pages read
// one shape wherever a row came from.

import type { SharedVerdict } from "../../models/sharedWithMe";
import type { UiWorkspaceEntry } from "../feed/messages";
import type { EntriesByKey, SharedWithMeEntry } from "./sharedWithMeEntries";
import type {
  SharedWithMeListing,
  SharedWithMeOwner,
  SharedWithMeShare,
  SharedWithMeTarget,
} from "./sharedWithMeListing";

/** One row: a listed share with the account's entry for it, or a pasted
 * link alone. */
export interface SharedRow {
  /** The share's key; a pasted link's id. */
  share_key: string;
  /** "" for a pasted link. */
  host_id: string;
  /** The share's domain; a pasted link's host. */
  workspace_domain: string;
  workspace_name: string | null;
  /** Null for a pasted link. */
  owner: SharedWithMeOwner | null;
  /** invited, accepted or declined; "accepted" for a pasted link. */
  status: string;
  granted_via: string;
  last_seen_at: string | null;
  latest_grant_at: string;
  /** What may be opened, the shell first. */
  targets: SharedWithMeTarget[];
  verdict: SharedVerdict | null;
  verdict_at: string | null;
  is_manual: boolean;
}

/** The account a row is listed under. */
export interface SharedRowAccount {
  readonly userId: string;
  readonly email: string;
}

/** The app name of a workspace's shell, which stands for the whole workspace. */
export const SHELL_APP = "system_interface";

// A shared row has no colour of its own: the share carries none.
const SHARED_ROW_ACCENT = "#6b7280";

function hostOfLink(link: string): string {
  try {
    return new URL(link).hostname.toLowerCase();
  } catch {
    return "";
  }
}

/** Whether a link's host is the domain or a label under it. */
export function isLinkUnder(link: string, workspaceDomain: string): boolean {
  const hostname = hostOfLink(link);
  const domain = workspaceDomain.toLowerCase();
  return (
    domain !== "" && (hostname === domain || hostname.endsWith(`.${domain}`))
  );
}

function listedRow(
  share: SharedWithMeShare,
  entry: SharedWithMeEntry | undefined,
): SharedRow {
  return {
    share_key: share.share_key,
    host_id: share.host_id,
    workspace_domain: share.workspace_domain,
    workspace_name: share.workspace_name,
    owner: share.owner,
    status: share.status,
    granted_via: share.granted_via,
    last_seen_at: share.last_seen_at,
    latest_grant_at: share.latest_grant_at,
    targets: share.targets,
    verdict: entry?.last_verdict ?? null,
    verdict_at: entry?.last_verdict_at ?? null,
    is_manual: false,
  };
}

/** A pasted link's row: nothing is known of it beyond what the user gave. */
export function manualRow(key: string, entry: SharedWithMeEntry): SharedRow {
  return {
    share_key: key,
    host_id: "",
    workspace_domain: hostOfLink(entry.link),
    workspace_name: entry.label || null,
    owner: null,
    status: "accepted",
    granted_via: "unknown",
    last_seen_at: null,
    latest_grant_at: "",
    targets: [
      {
        app: SHELL_APP,
        display_name: entry.label || null,
        link: entry.link,
        granted_via: "unknown",
        is_granted_as_app: false,
      },
    ],
    verdict: entry.last_verdict,
    verdict_at: entry.last_verdict_at,
    is_manual: true,
  };
}

/** The account's rows: every listed share in the connector's order, then
 * every pasted link by its id. A pasted link under a listed share's domain
 * is that share's, and is not listed a second time. */
export function mergeSharedRows(
  listing: SharedWithMeListing | null,
  entries: EntriesByKey,
): SharedRow[] {
  const listed = listing?.shares ?? [];
  const rows = listed.map((share) =>
    listedRow(share, entries[share.share_key]),
  );
  for (const key of Object.keys(entries).sort()) {
    const entry = entries[key];
    if (entry.kind !== "manual") continue;
    if (listed.some((share) => isLinkUnder(entry.link, share.workspace_domain)))
      continue;
    rows.push(manualRow(key, entry));
  }
  return rows;
}

/** The link an open of `app` loads, the shell's when `app` is null: the
 * shell's own link, else the first target's that has one. Null when the
 * workspace has registered no such address. */
export function linkForApp(row: SharedRow, app: string | null): string | null {
  if (app !== null)
    return row.targets.find((target) => target.app === app)?.link ?? null;
  const shell = row.targets.find(
    (target) => target.app === SHELL_APP && target.link,
  );
  return shell?.link ?? row.targets.find((target) => target.link)?.link ?? null;
}

/** The home page's row for one share: listed under the account it is shared
 * with, and marked as not the account's own. Every field of a workspace row
 * is given, with the value the desktop's backend sends for a shared one. */
export function sharedWorkspaceEntry(
  row: SharedRow,
  account: SharedRowAccount,
): UiWorkspaceEntry {
  return {
    id: row.share_key,
    name: row.workspace_name || row.owner?.email || row.workspace_domain,
    accent: SHARED_ROW_ACCENT,
    host_id: row.host_id,
    is_backend_unreachable: false,
    is_device_cannot_connect: false,
    provider_label: "",
    is_network_dependent: true,
    supports_shutdown: false,
    liveness: "",
    stop_kind: "",
    account: account.email,
    account_user_id: account.userId,
    create_attempt_state: "",
    is_remote: false,
    remote_kind: "",
    location: "",
    backup_access: "",
    key_state: "",
    is_owned: false,
    share: {
      share_key: row.share_key,
      host_id: row.host_id,
      workspace_domain: row.workspace_domain,
      owner: row.owner ?? {
        user_id: "",
        email: null,
        display_name: null,
        profile_picture_url: null,
      },
      status: row.status,
      granted_via: row.granted_via,
      last_seen_at: row.last_seen_at,
      latest_grant_at: row.latest_grant_at,
      targets: row.targets.map((target) => ({ ...target })),
      verdict: row.verdict,
      verdict_at: row.verdict_at,
      is_manual: row.is_manual,
    },
    apps: [],
    wallpaper_version: "",
  };
}
