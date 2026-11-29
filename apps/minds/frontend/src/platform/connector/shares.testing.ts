// The connector and the local backend as a desktop window reaches them about
// the shares accounts hold, for a test of the shared-workspaces page or its
// model. A test names the rows it expects the page to draw, and this holds
// what makes the shared method answer them: each row's share at the
// connector, the record of its workspace, and whether this computer runs it.

import type { SharedWorkspaceRow } from "../../models/sharedWorkspaces";
import { forwardedResponse, jsonResponse } from "../../testing";
import type { JsonObject } from "../result";

const PASSTHROUGH_PREFIX = "/ui/api/passthrough/connector/";
const BACKEND_PREFIX = "/api/v1/account-shares/";

/** When the fixture rows read "Connected now". */
const SEEN_NOW = (): string => new Date().toISOString();

interface HeldShare {
  share: JsonObject;
  record: JsonObject | null;
  isHostedHere: boolean;
}

/** What makes the shared method answer `row`. A row is refused when no
 * share and record could: its fixture then says something the page would
 * never be handed. */
function behind(row: SharedWorkspaceRow): HeldShare {
  if (row.workspace_id === null)
    throw new Error("a fixture row names the workspace its share is of");
  if (
    row.last_seen_display !== "Connected now" &&
    row.last_seen_display !== "Never connected"
  )
    throw new Error(`no stamp reads "${row.last_seen_display}" at any time`);
  if (
    row.record_state === "missing" &&
    row.display_name !== row.workspace_domain
  )
    throw new Error("a share with no record is called by its domain");
  const share = {
    host_id: row.host_id,
    workspace_id: row.workspace_id,
    workspace_domain: row.workspace_domain,
    state: row.share_state,
    created_at:
      row.created_display === ""
        ? null
        : `${row.created_display} 10:00:00+00:00`,
    last_seen_at: row.last_seen_display === "Connected now" ? SEEN_NOW() : null,
  };
  const record =
    row.record_state === "missing"
      ? null
      : {
          agent_id: row.workspace_id,
          host_id: row.host_id,
          display_name: row.display_name,
          device_label: row.is_hosted_here ? "laptop" : row.device_label,
          state: row.record_state === "active" ? "active" : "destroyed",
        };
  return { share, record, isHostedHere: row.is_hosted_here };
}

/** One account's side of the servers: its email, and the rows the page is
 * to draw for it. */
export interface AccountSharesFixture {
  email: string;
  rows: readonly SharedWorkspaceRow[];
}

export class AccountSharesServers {
  /** Every request, in the order sent: `METHOD path`, the path being the
   * connector's own for a request that went through the pass-through. */
  readonly sent: string[] = [];
  /** Answers a request in place of the rules; null lets them answer. */
  intercept: (line: string, accountId: string) => Response | null = () => null;
  private readonly held = new Map<string, HeldShare[]>();
  private readonly emails = new Map<string, string>();

  constructor(accounts: Readonly<Record<string, AccountSharesFixture>> = {}) {
    for (const [accountId, account] of Object.entries(accounts))
      this.set(accountId, account);
  }

  /** Replace what `accountId` holds with what makes `account.rows`. */
  set(accountId: string, account: AccountSharesFixture): void {
    const workspaceIds = account.rows.map((row) => row.workspace_id);
    if (new Set(workspaceIds).size !== workspaceIds.length)
      throw new Error("each fixture row is the share of another workspace");
    this.emails.set(accountId, account.email);
    this.held.set(accountId, account.rows.map(behind));
  }

  /** How many of the requests were `line`. */
  count(line: string): number {
    return this.sent.filter((each) => each === line).length;
  }

  /** The answer to a request the window sent, or null for one that is not
   * about the shares an account holds. */
  answer(url: string, init?: RequestInit): Response | null {
    const method = init?.method ?? "GET";
    const [prefix, isBackend] = url.startsWith(BACKEND_PREFIX)
      ? [BACKEND_PREFIX, true]
      : [PASSTHROUGH_PREFIX, false];
    if (!url.startsWith(prefix)) return null;
    const [accountId, ...rest] = url.slice(prefix.length).split("/");
    const path = `/${rest.join("/")}`;
    const line = `${method} ${isBackend ? `${BACKEND_PREFIX}${accountId}${path}` : path}`;
    this.sent.push(line);
    const instead = this.intercept(line, accountId);
    if (instead !== null) return instead;
    const held = this.held.get(accountId);
    if (isBackend) return this.backendAnswer(method, accountId, path, held);
    if (held === undefined)
      return forwardedResponse({ detail: "connector down" }, 503);
    return this.connectorAnswer(method, accountId, path, held);
  }

  private remove(accountId: string, hostId: string): void {
    const kept = (this.held.get(accountId) ?? []).filter(
      (each) => each.share["host_id"] !== hostId,
    );
    this.held.set(accountId, kept);
  }

  private backendAnswer(
    method: string,
    accountId: string,
    path: string,
    held: HeldShare[] | undefined,
  ): Response {
    if (path === "/hosted")
      return jsonResponse({
        account_id: accountId,
        email: this.emails.get(accountId) ?? "",
        workspace_ids: (held ?? [])
          .filter((each) => each.isHostedHere)
          .map((each) => each.share["workspace_id"]),
      });
    const hostId = path.slice(1);
    const hosted = (held ?? []).find(
      (each) => each.isHostedHere && each.share["host_id"] === hostId,
    );
    if (method !== "DELETE" || hosted === undefined)
      return jsonResponse(
        {
          error: "This device runs no workspace on that host for this account.",
          reason: "NOT_HOSTED_HERE",
        },
        404,
      );
    this.remove(accountId, hostId);
    return jsonResponse({ host_id: hostId, outcome: "stopped_sharing" });
  }

  private connectorAnswer(
    method: string,
    accountId: string,
    path: string,
    held: HeldShare[],
  ): Response {
    if (path === "/shares")
      return forwardedResponse({ shares: held.map((each) => each.share) });
    if (path === "/sync/records")
      return forwardedResponse({
        records: held.flatMap((each) =>
          each.record === null ? [] : [each.record],
        ),
        shared_agent_ids: [],
      });
    const named = /^\/shares\/([^/]+)(\/status)?$/.exec(path);
    const share =
      named === null
        ? undefined
        : held.find((each) => each.share["host_id"] === named[1])?.share;
    if (named === null || share === undefined)
      return forwardedResponse({ detail: "No share found" }, 404);
    if (method === "DELETE") this.remove(accountId, named[1]);
    return forwardedResponse(
      method === "DELETE" ? { ...share, state: "inactive" } : share,
    );
  }
}

/** The backend being asked which workspaces this computer runs for
 * `accountId`. */
export function hostedOf(accountId: string): string {
  return `GET ${BACKEND_PREFIX}${accountId}/hosted`;
}

/** The backend being asked to stop sharing the workspace on `hostId`. */
export function stopSharing(accountId: string, hostId: string): string {
  return `DELETE ${BACKEND_PREFIX}${accountId}/${hostId}`;
}
