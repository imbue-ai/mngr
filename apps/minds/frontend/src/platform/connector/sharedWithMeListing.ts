// The connector's listing of what others have shared with the account. A
// window stays open across deploys of the connector, so the listing is read
// entry by entry: a value this build does not know reads as "unknown", and an
// entry that lacks what a row cannot do without is skipped instead of failing
// the whole listing.

import type { components } from "../../generated/connector";
import { knownOr } from "./known";
import type { Known } from "./known";

export type ShareResponseKind = components["schemas"]["ShareResponseKind"];
export type SharedWithMeStatus = Known<components["schemas"]["ShareStatus"]>;
export type ShareGrantedVia = Known<components["schemas"]["ShareGrantKind"]>;

export interface SharedWithMeOwner {
  user_id: string;
  email: string | null;
  display_name: string | null;
  profile_picture_url: string | null;
}

export interface SharedWithMeTarget {
  app: string;
  display_name: string | null;
  link: string | null;
  granted_via: ShareGrantedVia;
  is_granted_as_app: boolean;
}

export interface SharedWithMeShare {
  host_id: string;
  share_key: string;
  workspace_domain: string;
  workspace_name: string | null;
  owner: SharedWithMeOwner;
  status: SharedWithMeStatus;
  granted_via: ShareGrantedVia;
  last_seen_at: string | null;
  latest_grant_at: string;
  targets: SharedWithMeTarget[];
}

/** One share naming the account, as change detection compares it: the
 * listing is read again when the set differs from the one it was built from. */
export interface SharedWithMeMatch {
  share_key: string;
  version: number;
  response: ShareResponseKind | null;
  is_visited: boolean;
}

export interface SharedWithMeListing {
  matches: SharedWithMeMatch[];
  shares: SharedWithMeShare[];
}

export interface ReadListing {
  listing: SharedWithMeListing;
  readAtMs: number;
}

const SHARE_STATUSES = ["invited", "accepted", "declined"] as const;
const GRANT_KINDS = ["user", "email", "domain"] as const;
const RESPONSE_KINDS = ["accepted", "declined", "reported"] as const;

/** The match set says nothing of a share's liveness stamp, so the listing is
 * read again this often whatever the set says. */
export const LIVENESS_REREAD_INTERVAL_MS = 10 * 60 * 1000;

function objectOf(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function optionalString(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function requiredString(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

function parseTarget(raw: unknown): SharedWithMeTarget | null {
  const entry = objectOf(raw);
  const app = entry === null ? null : requiredString(entry.app);
  if (entry === null || app === null) return null;
  return {
    app,
    display_name: optionalString(entry.display_name),
    link: optionalString(entry.link),
    granted_via: knownOr(entry.granted_via, GRANT_KINDS),
    is_granted_as_app: entry.is_granted_as_app === true,
  };
}

/** One entry of the listing as a row reads it, or null for an entry that
 * names no share, no domain or no owner. */
export function parseSharedWithMeShare(raw: unknown): SharedWithMeShare | null {
  const entry = objectOf(raw);
  if (entry === null) return null;
  const hostId = requiredString(entry.host_id);
  const shareKey = requiredString(entry.share_key);
  const workspaceDomain = requiredString(entry.workspace_domain);
  const owner = objectOf(entry.owner);
  const ownerUserId = owner === null ? null : requiredString(owner.user_id);
  if (
    hostId === null ||
    shareKey === null ||
    workspaceDomain === null ||
    owner === null ||
    ownerUserId === null
  )
    return null;
  const rawTargets = Array.isArray(entry.targets) ? entry.targets : [];
  return {
    host_id: hostId,
    share_key: shareKey,
    workspace_domain: workspaceDomain,
    workspace_name: optionalString(entry.workspace_name),
    owner: {
      user_id: ownerUserId,
      email: optionalString(owner.email),
      display_name: optionalString(owner.display_name),
      profile_picture_url: optionalString(owner.profile_picture_url),
    },
    status: knownOr(entry.status, SHARE_STATUSES),
    granted_via: knownOr(entry.granted_via, GRANT_KINDS),
    last_seen_at: optionalString(entry.last_seen_at),
    latest_grant_at: optionalString(entry.latest_grant_at) ?? "",
    targets: rawTargets
      .map(parseTarget)
      .filter((target): target is SharedWithMeTarget => target !== null),
  };
}

function parseMatch(raw: unknown): SharedWithMeMatch | null {
  const entry = objectOf(raw);
  const shareKey = entry === null ? null : requiredString(entry.share_key);
  if (entry === null || shareKey === null || typeof entry.version !== "number")
    return null;
  const response = knownOr(entry.response, RESPONSE_KINDS);
  return {
    share_key: shareKey,
    version: entry.version,
    response: response === "unknown" ? null : response,
    is_visited: entry.is_visited === true,
  };
}

/** The match set a listing or the matches route carries. Null for a body
 * that is no list: that is an answer this build cannot read, never an empty
 * set, which would read as nothing being shared. */
export function parseSharedWithMeMatches(
  raw: unknown,
): SharedWithMeMatch[] | null {
  if (!Array.isArray(raw)) return null;
  return raw
    .map(parseMatch)
    .filter((match): match is SharedWithMeMatch => match !== null);
}

/** The whole listing, or null for a body this build cannot read. */
export function parseSharedWithMeListing(
  body: unknown,
): SharedWithMeListing | null {
  const listing = objectOf(body);
  const matches =
    listing === null ? null : parseSharedWithMeMatches(listing.matches);
  if (listing === null || matches === null) return null;
  const rawShares = Array.isArray(listing.shares) ? listing.shares : [];
  const shares = rawShares
    .map(parseSharedWithMeShare)
    .filter((share): share is SharedWithMeShare => share !== null);
  if (shares.length !== rawShares.length)
    console.warn(
      `[shared-with-me] skipped ${rawShares.length - shares.length} listing entries this build cannot read`,
    );
  return { matches, shares };
}

/** One string for a match set, the same however the set is ordered. */
function matchesKey(matches: readonly SharedWithMeMatch[]): string {
  return JSON.stringify(
    [...matches]
      .sort((left, right) => left.share_key.localeCompare(right.share_key))
      .map((match) => [
        match.share_key,
        match.version,
        match.response,
        match.is_visited,
      ]),
  );
}

/** Whether the listing has to be read again: none was read yet, the
 * connector's match set moved, or the one held is old enough for its
 * liveness stamps to have moved. */
export function isListingRereadNeeded(
  held: ReadListing | null,
  serverMatches: readonly SharedWithMeMatch[],
  nowMs: number,
): boolean {
  if (held === null) return true;
  if (matchesKey(held.listing.matches) !== matchesKey(serverMatches))
    return true;
  return nowMs - held.readAtMs >= LIVENESS_REREAD_INTERVAL_MS;
}
