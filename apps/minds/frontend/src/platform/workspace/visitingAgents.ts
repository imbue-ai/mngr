import type {
  VisitingAgentInviteResponse,
  VisitingAgentsResponse,
} from "../../models/workspaceOptions";
import { TextResponseBody, requestJson } from "../result";
import type { Fetcher, RequestResult } from "../result";
import { sharingFailure } from "./sharingFailures";
import type { SharingFailure } from "./sharingFailures";

/** The outside coding agents invited into a workspace. */
export interface WorkspaceVisitingAgents {
  list(workspaceId: string): Promise<RequestResult>;
  /** Mint a one-time code an agent joins with: for the whole workspace when
   * `scope` is "workspace", else for the apps it names. */
  invite(workspaceId: string, scope: string | string[]): Promise<RequestResult>;
  revoke(workspaceId: string, agentId: string): Promise<RequestResult>;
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

/** A gateway's failure as the sharing failure the share panel words. A 404
 * that is not a route's own is a gateway from before visiting agents. */
function gatewayFailureOf(
  result: RequestResult & { ok: false },
  refusals: Readonly<Record<number, "AGENT_INVITE_REFUSED" | "AGENT_GONE">>,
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
  return {
    ok: false,
    status: GATEWAY_FAILURE_STATUS,
    body: {
      error: sentence ?? `The workspace's share gateway answered HTTP ${result.status}`,
    },
  };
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
      const { agents } = (result.body ?? {}) as Partial<VisitingAgentsResponse>;
      return {
        ok: true,
        status: result.status,
        body: { agents: Array.isArray(agents) ? agents : [] },
      };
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
  };
}
