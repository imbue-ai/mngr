// The shares the account holds: the workspaces it has shared with others. The
// connector lists them, and each is joined to the account's record of its
// workspace, so a share whose workspace is destroyed or unknown reads as
// leaked. It is the same code on every platform, over a fetcher that reaches
// the connector as the account.
//
// Removing a share is its removal at the connector. A workspace keeps what it
// holds of a share until something that reaches its machine clears it, so a
// platform with the user's computer hands in what that computer runs, and
// how it stops sharing one of those.

import type {
  SharedWorkspaceRecordState,
  SharedWorkspaceRow,
} from "../../models/sharedWorkspaces";
import type { Fetcher, RequestResult } from "../result";
import {
  sharingFailure,
  sharingFailureOfConnector,
} from "../workspace/sharingFailures";
import { connectorResult, createConnectorApi } from "./api";
import { createShareStatus } from "./shareStatus";

/** The shares the account holds: the workspaces it has shared with others. */
export interface ConnectorShares {
  /** Every share the account holds, each joined to the account's record of
   * its workspace. */
  list(): Promise<RequestResult>;
  /** Free the slot the share of `hostId` takes. */
  remove(hostId: string): Promise<RequestResult>;
}

/** What a row reads of the account's record of a workspace. */
export interface SharesRecord {
  agent_id: string;
  host_id: string | null;
  display_name: string | null;
  device_label: string | null;
  state: string;
}

/** The account whose shares these are. */
export interface SharesAccount {
  readonly userId: string;
  readonly email: string;
}

export interface SharesOptions {
  readonly now?: () => number;
  /** Stop sharing the workspace on `hostId`, on a platform with the user's
   * computer: it takes what the workspace holds of the share out of it
   * before the share is removed. It answers `NOT_HOSTED_HERE_STATUS` with
   * the reason `NOT_HOSTED_HERE_REASON` for a share of anything that
   * computer does not run for the account. */
  readonly stopSharing?: (hostId: string) => Promise<RequestResult>;
}

/** The shared methods behind `ConnectorShares`, which a platform's client
 * hands the account and what its computer runs. */
export interface Shares {
  /** Every share `account` holds, each joined to the account's record of its
   * workspace. `hostedWorkspaceIds` names the workspaces the user's computer
   * runs for the account, on a platform that has one. */
  list(
    account: SharesAccount,
    hostedWorkspaceIds?: ReadonlySet<string>,
  ): Promise<RequestResult>;
  /** Free the slot the share of `hostId` takes. */
  remove(hostId: string): Promise<RequestResult>;
}

export const NOT_HOSTED_HERE_STATUS = 404;
export const NOT_HOSTED_HERE_REASON = "NOT_HOSTED_HERE";

/** One share as the connector lists it, with what a row reads of it. */
interface ListedShare {
  host_id: string;
  workspace_id: string | null;
  workspace_domain: string;
  state: string;
  created_at: string | null;
  last_seen_at: string | null;
}

// The states in which a share takes one of the account's slots.
const SLOT_HOLDING_STATES: ReadonlySet<string> = new Set([
  "active",
  "suspended",
]);
const ACTIVE_RECORD_STATE = "active";
const NOT_FOUND_STATUS = 404;

// A live tunnel stamps its share at most once in fifteen minutes, so a stamp
// younger than this reads as connected now.
const CONNECTED_NOW_WINDOW_MS = 20 * 60 * 1000;
const HOUR_MS = 60 * 60 * 1000;
const HOURS_PER_DAY = 24;

// The connector writes a time as its database prints it: a space between the
// date and the time, up to six digits of a second's fraction, and an offset.
const CONNECTOR_TIMESTAMP_RE =
  /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$/;

interface ConnectorTimestamp {
  /** The date as the connector wrote it. */
  date: string;
  ms: number;
}

/** A time the connector answered, or null for none or one that is not a
 * time. One with no offset is UTC. */
export function parseConnectorTimestamp(
  value: string | null,
): ConnectorTimestamp | null {
  const match = value === null ? null : CONNECTOR_TIMESTAMP_RE.exec(value);
  if (match === null) return null;
  const [, date, time, fraction, offset] = match;
  const millis = (fraction ?? "").slice(0, 3).padEnd(3, "0");
  const zone =
    offset === undefined || offset === "Z"
      ? "Z"
      : `${offset.slice(0, 3)}:${offset.slice(-2)}`;
  const ms = Date.parse(`${date}T${time}.${millis}${zone}`);
  return Number.isNaN(ms) ? null : { date, ms };
}

/** When a share's tunnel last proved itself alive, as the page words it. */
export function describeLastSeen(
  lastSeenAt: string | null,
  nowMs: number,
): string {
  const seen = parseConnectorTimestamp(lastSeenAt);
  if (seen === null) return "Never connected";
  const ageMs = nowMs - seen.ms;
  if (ageMs < CONNECTED_NOW_WINDOW_MS) return "Connected now";
  const hours = Math.max(Math.floor(ageMs / HOUR_MS), 1);
  if (hours < HOURS_PER_DAY)
    return `Last connected ${hours} hour${hours === 1 ? "" : "s"} ago`;
  const days = Math.floor(hours / HOURS_PER_DAY);
  return `Last connected ${days} day${days === 1 ? "" : "s"} ago`;
}

function stringOrNull(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function listedShareOf(raw: unknown): ListedShare | null {
  if (typeof raw !== "object" || raw === null) return null;
  const share = raw as Record<string, unknown>;
  const hostId = stringOrNull(share.host_id);
  const workspaceDomain = stringOrNull(share.workspace_domain);
  const state = stringOrNull(share.state);
  if (hostId === null || workspaceDomain === null || state === null)
    return null;
  return {
    host_id: hostId,
    workspace_id: stringOrNull(share.workspace_id),
    workspace_domain: workspaceDomain,
    state,
    created_at: stringOrNull(share.created_at),
    last_seen_at: stringOrNull(share.last_seen_at),
  };
}

/** The record of a share's workspace, paired as the connector pairs them: by
 * the workspace the share names, else by the machine. A machine that held a
 * destroyed workspace before its current one is named by both records, and
 * the active one is the share's. */
function recordOf(
  share: ListedShare,
  records: readonly SharesRecord[],
): SharesRecord | null {
  if (share.workspace_id !== null)
    return (
      records.find((record) => record.agent_id === share.workspace_id) ?? null
    );
  const onHost = records.filter((record) => record.host_id === share.host_id);
  return (
    onHost.find((record) => record.state === ACTIVE_RECORD_STATE) ??
    onHost[0] ??
    null
  );
}

function recordStateOf(
  record: SharesRecord | null,
): SharedWorkspaceRecordState {
  if (record === null) return "missing";
  return record.state === ACTIVE_RECORD_STATE ? "active" : "destroyed";
}

/** The page's rows: every share that takes a slot, in the connector's
 * order, each joined to the record of its workspace. `hostedWorkspaceIds`
 * names the workspaces the user's computer runs for the account, whose share
 * that computer stops. */
export function buildSharedWorkspaceRows(
  shares: readonly unknown[],
  records: readonly SharesRecord[],
  accountEmail: string,
  hostedWorkspaceIds: ReadonlySet<string>,
  nowMs: number,
): SharedWorkspaceRow[] {
  const rows: SharedWorkspaceRow[] = [];
  for (const raw of shares) {
    const share = listedShareOf(raw);
    if (share === null) {
      console.warn("[shares] skipped a share this build cannot read");
      continue;
    }
    if (!SLOT_HOLDING_STATES.has(share.state)) continue;
    const record = recordOf(share, records);
    const recordState = recordStateOf(record);
    const workspaceId = share.workspace_id || (record?.agent_id ?? null);
    const isHostedHere =
      workspaceId !== null && hostedWorkspaceIds.has(workspaceId);
    rows.push({
      host_id: share.host_id,
      workspace_id: workspaceId,
      account_email: accountEmail,
      display_name: record?.display_name || share.workspace_domain,
      workspace_domain: share.workspace_domain,
      device_label: isHostedHere
        ? "This device"
        : record?.device_label || "Unknown device",
      share_state: share.state,
      record_state: recordState,
      created_display: parseConnectorTimestamp(share.created_at)?.date ?? "",
      last_seen_display: describeLastSeen(share.last_seen_at, nowMs),
      is_likely_leaked: recordState !== "active",
      is_hosted_here: isHostedHere,
    });
  }
  return rows;
}

function recordOfEntry(raw: unknown): SharesRecord | null {
  if (typeof raw !== "object" || raw === null) return null;
  const record = raw as Record<string, unknown>;
  const agentId = stringOrNull(record.agent_id);
  const state = stringOrNull(record.state);
  if (agentId === null || state === null) return null;
  return {
    agent_id: agentId,
    host_id: stringOrNull(record.host_id),
    display_name: stringOrNull(record.display_name),
    device_label: stringOrNull(record.device_label),
    state,
  };
}

const NO_WORKSPACES: ReadonlySet<string> = new Set();

/** The shares of the account `fetcher` reaches the connector as. */
export function createShares(
  fetcher: Fetcher,
  options: SharesOptions = {},
): Shares {
  const api = createConnectorApi(fetcher);
  const shareStatus = createShareStatus(api);
  const now = options.now ?? (() => Date.now());

  /** The account's workspace records, the destroyed ones included, or null
   * when they could not be read. */
  async function listRecords(): Promise<SharesRecord[] | null> {
    const listed = await connectorResult(api.GET("/sync/records"));
    const answer: { records?: unknown } | null | undefined = listed.ok
      ? listed.body
      : null;
    if (!Array.isArray(answer?.records)) return null;
    return answer.records
      .map(recordOfEntry)
      .filter((record): record is SharesRecord => record !== null);
  }

  async function removeAtConnector(hostId: string): Promise<RequestResult> {
    const status = await shareStatus.get(hostId);
    if (!status.ok && status.status !== NOT_FOUND_STATUS)
      return sharingFailureOfConnector(
        "Could not read this share's status",
        status,
      );
    // A share already gone, or one that takes no slot, needs nothing.
    if (status.ok && SLOT_HOLDING_STATES.has(status.body.state)) {
      const removed = await connectorResult(
        api.DELETE("/shares/{host_id}", {
          params: { path: { host_id: hostId } },
        }),
      );
      if (!removed.ok && removed.status !== NOT_FOUND_STATUS)
        return sharingFailureOfConnector(
          "Could not remove this share",
          removed,
        );
    }
    return {
      ok: true,
      status: 200,
      body: { host_id: hostId, outcome: "removed" },
    };
  }

  return {
    list: async (account, hostedWorkspaceIds = NO_WORKSPACES) => {
      const [listed, records] = await Promise.all([
        connectorResult(api.GET("/shares")),
        listRecords(),
      ]);
      if (!listed.ok)
        return sharingFailureOfConnector(
          "Could not list this account's shares",
          listed,
        );
      const answer: { shares?: unknown } | null | undefined = listed.body;
      const shares = answer?.shares;
      if (!Array.isArray(shares))
        return sharingFailure(
          "CONNECTOR_FAILED",
          "Imbue Cloud answered this account's shares in a form this page cannot read.",
        );
      // Without the records every share would read as leaked, which invites
      // the removal of one that is in use.
      if (records === null)
        return sharingFailure(
          "CONNECTOR_FAILED",
          "Could not read this account's workspace records, which say whether each share's workspace still exists.",
        );
      return {
        ok: true,
        status: listed.status,
        body: {
          account_id: account.userId,
          email: account.email,
          rows: buildSharedWorkspaceRows(
            shares,
            records,
            account.email,
            hostedWorkspaceIds,
            now(),
          ),
        },
      };
    },

    remove: async (hostId) => {
      if (options.stopSharing === undefined) return removeAtConnector(hostId);
      const stopped = await options.stopSharing(hostId);
      const isElsewhere =
        !stopped.ok &&
        stopped.status === NOT_HOSTED_HERE_STATUS &&
        stopped.body !== null &&
        "reason" in stopped.body &&
        stopped.body.reason === NOT_HOSTED_HERE_REASON;
      return isElsewhere ? removeAtConnector(hostId) : stopped;
    },
  };
}
