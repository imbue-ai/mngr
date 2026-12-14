import type {
  VisitingAgentEditResponse,
  VisitingAgentEntry,
  VisitingAgentInviteResponse,
  VisitingAgentPendingInvite,
  VisitingAgentPendingInvitesResponse,
  VisitingAgentsResponse,
} from "../../models/workspaceOptions";
import { TextResponseBody, requestJson } from "../result";
import type { Fetcher, RequestResult } from "../result";
import { sharingFailure } from "./sharingFailures";
import type { SharingFailure, SharingFailureReason } from "./sharingFailures";

/** The names a workspace's agent access gives what it can do beyond
 * inviting, listing and revoking (the template's `AGENT_ACCESS_OPERATIONS`).
 * A workspace names the ones it has in its list of agents, and a control is
 * offered only for one it names. */
export const AGENT_OPERATION_APPS_WRITE = "grants.apps.write";
export const AGENT_OPERATION_INVITES_READ = "invites.read";
export const AGENT_OPERATION_INVITES_CANCEL = "invites.cancel";

export interface VisitingAgentAppsChange {
  readonly addApps: readonly string[];
  readonly removeApps: readonly string[];
}

/** The outside coding agents invited into a workspace. */
export interface WorkspaceVisitingAgents {
  list(workspaceId: string): Promise<RequestResult>;
  /** Mint a one-time code an agent joins with: for the whole workspace when
   * `scope` is "workspace", else for the apps it names. */
  invite(workspaceId: string, scope: string | string[]): Promise<RequestResult>;
  revoke(workspaceId: string, agentId: string): Promise<RequestResult>;
  /** Give apps to, and take apps from, an agent that has named apps. Taking
   * its last app removes the agent. For a workspace that names
   * `grants.apps.write`. */
  editApps(
    workspaceId: string,
    agentId: string,
    change: VisitingAgentAppsChange,
  ): Promise<RequestResult>;
  /** The invites still waiting to be joined with. For a workspace that names
   * `invites.read`. */
  listInvites(workspaceId: string): Promise<RequestResult>;
  /** Cancel one waiting invite, so its code no longer joins. For a workspace
   * that names `invites.cancel`. */
  cancelInvite(workspaceId: string, inviteId: string): Promise<RequestResult>;
}

/** A workspace's share gateway: how a request reaches its own routes, and
 * the origin they are served at, which an agent joins at. */
export interface WorkspaceGateway {
  readonly fetcher: Fetcher;
  readonly authOrigin: string;
}

/** The gateway of a workspace, or null for a workspace that has no address
 * on the web: its gateway runs only while it has one. */
export type WorkspaceGatewayReach = (
  workspaceId: string,
) => WorkspaceGateway | null;

const AGENT_GRANTS_PATH = "/_agent/grants";
const AGENT_INVITES_PATH = "/_agent/invites";

const HTTP_BAD_REQUEST = 400;
const HTTP_NOT_FOUND = 404;
const HTTP_CONFLICT = 409;
const GATEWAY_FAILURE_STATUS = 502;

function noGatewayFailure(): SharingFailure {
  return sharingFailure(
    "NOT_PUBLISHED",
    "This workspace has no address on the web, so its share gateway cannot be asked.",
  );
}

/** The sentence a gateway route gave for its refusal, or null for an answer
 * that is not one of its routes'. */
function routeSentenceOf(result: RequestResult & { ok: false }): string | null {
  const body = result.body;
  if (body === null || body instanceof TextResponseBody) return null;
  const sentence = body["error"];
  return typeof sentence === "string" && sentence !== "" ? sentence : null;
}

function gatewayFailure(sentence: string): RequestResult {
  return {
    ok: false,
    status: GATEWAY_FAILURE_STATUS,
    body: { error: sentence },
  };
}

/** A gateway's failure as the sharing failure the share panel words. A 404
 * that is not a route's own is a gateway from before visiting agents. */
function gatewayFailureOf(
  result: RequestResult & { ok: false },
  refusals: Readonly<Record<number, SharingFailureReason>>,
): RequestResult {
  if (result.status === 0) return result;
  const sentence = routeSentenceOf(result);
  if (sentence === null && result.status === HTTP_NOT_FOUND)
    return sharingFailure(
      "AGENTS_UNSUPPORTED",
      "This workspace predates visiting agents; update it before inviting one.",
      409,
    );
  const reason = sentence === null ? undefined : refusals[result.status];
  if (reason !== undefined && sentence !== null)
    return sharingFailure(reason, sentence, result.status);
  return gatewayFailure(
    sentence ?? `The workspace's share gateway answered HTTP ${result.status}`,
  );
}

// What a gateway answers is read as a workspace on another template version
// would send it: a member this build does not know is ignored, and one that
// is missing reads as its empty value.

function textOf(raw: unknown): string {
  return typeof raw === "string" ? raw : "";
}

function scopeOf(raw: unknown): string | string[] | null {
  if (typeof raw === "string" && raw !== "") return raw;
  if (Array.isArray(raw) && raw.every((name) => typeof name === "string"))
    return raw as string[];
  return null;
}

function operationsOf(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter((name): name is string => typeof name === "string");
}

function pendingInviteOf(raw: unknown): VisitingAgentPendingInvite | null {
  if (raw === null || typeof raw !== "object") return null;
  const entry = raw as Record<string, unknown>;
  const scope = scopeOf(entry["scope"]);
  if (textOf(entry["invite_id"]) === "" || scope === null) return null;
  return {
    invite_id: textOf(entry["invite_id"]),
    scope,
    granter: textOf(entry["granter"]),
    name_hint: textOf(entry["name_hint"]),
    created_at: textOf(entry["created_at"]),
    expires_at: textOf(entry["expires_at"]),
    grant_expires_at: textOf(entry["grant_expires_at"]) || null,
  };
}

/** The waiting invites a gateway listed, or null for an answer that is no
 * list of them: an entry that cannot be read is left out, and a list none of
 * whose entries can be read is not an empty one. */
function pendingInvitesOf(raw: unknown): VisitingAgentPendingInvite[] | null {
  if (!Array.isArray(raw)) return null;
  const invites = raw
    .map(pendingInviteOf)
    .filter((invite): invite is VisitingAgentPendingInvite => invite !== null);
  if (invites.length < raw.length)
    console.warn(
      `Left out ${raw.length - invites.length} of a workspace's ${raw.length} waiting agent invites, which could not be read`,
    );
  return raw.length > 0 && invites.length === 0 ? null : invites;
}

/** The visiting agents of a workspace through its share gateway's own routes
 * (`/_agent/...`), which admit the workspace's owner by the session a
 * request to the gateway carries. */
export function createGatewayVisitingAgents(
  gatewayOf: WorkspaceGatewayReach,
): WorkspaceVisitingAgents {
  return {
    list: async (workspaceId) => {
      const gateway = gatewayOf(workspaceId);
      if (gateway === null) return noGatewayFailure();
      const result = await requestJson(gateway.fetcher, AGENT_GRANTS_PATH);
      if (!result.ok) return gatewayFailureOf(result, {});
      const { agents, operations } = (result.body ??
        {}) as Partial<VisitingAgentsResponse>;
      const listed: VisitingAgentsResponse = {
        agents: Array.isArray(agents) ? agents : [],
        operations: operationsOf(operations),
      };
      return { ok: true, status: result.status, body: listed };
    },
    invite: async (workspaceId, scope) => {
      const gateway = gatewayOf(workspaceId);
      if (gateway === null) return noGatewayFailure();
      const result = await requestJson(gateway.fetcher, AGENT_INVITES_PATH, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope }),
      });
      if (!result.ok)
        return gatewayFailureOf(result, {
          [HTTP_BAD_REQUEST]: "AGENT_INVITE_REFUSED",
        });
      const minted = (result.body ?? {}) as Partial<VisitingAgentInviteResponse>;
      const invite: VisitingAgentInviteResponse = {
        invite_id: textOf(minted.invite_id),
        code: minted.code ?? "",
        expires_at: minted.expires_at ?? "",
        scope: minted.scope ?? scope,
        auth_origin: gateway.authOrigin,
        instructions: minted.instructions ?? "",
      };
      return { ok: true, status: result.status, body: invite };
    },
    revoke: async (workspaceId, agentId) => {
      const gateway = gatewayOf(workspaceId);
      if (gateway === null) return noGatewayFailure();
      const result = await requestJson(
        gateway.fetcher,
        `${AGENT_GRANTS_PATH}/${encodeURIComponent(agentId)}`,
        { method: "DELETE" },
      );
      return result.ok
        ? result
        : gatewayFailureOf(result, { [HTTP_NOT_FOUND]: "AGENT_GONE" });
    },
    editApps: async (workspaceId, agentId, change) => {
      const gateway = gatewayOf(workspaceId);
      if (gateway === null) return noGatewayFailure();
      const result = await requestJson(
        gateway.fetcher,
        `${AGENT_GRANTS_PATH}/${encodeURIComponent(agentId)}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            add_apps: change.addApps,
            remove_apps: change.removeApps,
          }),
        },
      );
      if (!result.ok)
        return gatewayFailureOf(result, {
          [HTTP_NOT_FOUND]: "AGENT_GONE",
          [HTTP_BAD_REQUEST]: "AGENT_EDIT_REFUSED",
          [HTTP_CONFLICT]: "AGENT_EDIT_REFUSED",
        });
      const answer = (result.body ?? {}) as Record<string, unknown>;
      const agent = answer["agent"];
      const isGrant = agent !== null && typeof agent === "object";
      if (!isGrant && textOf(answer["revoked"]) === "")
        return gatewayFailure(
          "The workspace's share gateway did not say how the agent's access now stands",
        );
      const edited: VisitingAgentEditResponse = {
        agent: isGrant ? (agent as VisitingAgentEntry) : null,
        revoked: isGrant ? null : textOf(answer["revoked"]),
      };
      return { ok: true, status: result.status, body: edited };
    },
    listInvites: async (workspaceId) => {
      const gateway = gatewayOf(workspaceId);
      if (gateway === null) return noGatewayFailure();
      const result = await requestJson(gateway.fetcher, AGENT_INVITES_PATH);
      if (!result.ok) return gatewayFailureOf(result, {});
      const invites = pendingInvitesOf(
        ((result.body ?? {}) as Record<string, unknown>)["invites"],
      );
      if (invites === null)
        return gatewayFailure(
          "The workspace's share gateway answered a list of waiting invites this app cannot read",
        );
      const listed: VisitingAgentPendingInvitesResponse = { invites };
      return { ok: true, status: result.status, body: listed };
    },
    cancelInvite: async (workspaceId, inviteId) => {
      const gateway = gatewayOf(workspaceId);
      if (gateway === null) return noGatewayFailure();
      const result = await requestJson(
        gateway.fetcher,
        `${AGENT_INVITES_PATH}/${encodeURIComponent(inviteId)}`,
        { method: "DELETE" },
      );
      return result.ok
        ? result
        : gatewayFailureOf(result, { [HTTP_NOT_FOUND]: "AGENT_INVITE_GONE" });
    },
  };
}
