import { describe, expect, it } from "vitest";
import { jsonResponse } from "../../testing";
import { createGatewayVisitingAgents } from "./visitingAgents";

const WORKSPACE = "agent-" + "c".repeat(32);
const AUTH_ORIGIN = "https://auth-x1y2.m.relay.example";

interface Sent {
  line: string;
  body: unknown;
}

/** The visiting agents over a gateway that records each request as
 * "METHOD path" and answers every one with `answer`. */
function harness(answer: () => Response) {
  const sent: Sent[] = [];
  const agents = createGatewayVisitingAgents((workspaceId) => ({
    authOrigin: AUTH_ORIGIN,
    fetcher: async (path, init) => {
      sent.push({
        line: `${workspaceId} ${init?.method ?? "GET"} ${path}`,
        body: typeof init?.body === "string" ? JSON.parse(init.body) : null,
      });
      return answer();
    },
  }));
  return { agents, sent };
}

const GRANT = {
  agent_id: "va-" + "1".repeat(32),
  name: "claude",
  fingerprint: "SHA256:abc",
  scope: "workspace",
  granter: "user:owner",
  created_at: "2026-11-01T00:00:00+00:00",
  expires_at: null,
  last_seen_at: null,
};

describe("a workspace's visiting agents through its share gateway", () => {
  it("lists the grants the gateway answers", async () => {
    const { agents, sent } = harness(() => jsonResponse({ agents: [GRANT] }));

    const result = await agents.list(WORKSPACE);

    expect(sent).toEqual([
      { line: `${WORKSPACE} GET /_agent/grants`, body: null },
    ]);
    expect(result).toEqual({ ok: true, status: 200, body: { agents: [GRANT] } });
  });

  it("mints an invite for the scope asked, and names the origin the agent joins at", async () => {
    const { agents, sent } = harness(() =>
      jsonResponse({
        code: "one-time",
        expires_at: "2026-11-25T12:15:00+00:00",
        scope: ["web"],
        granter: "user:owner",
        instructions: "Join with this code.",
      }),
    );

    const result = await agents.invite(WORKSPACE, ["web"]);

    expect(sent).toEqual([
      {
        line: `${WORKSPACE} POST /_agent/invites`,
        body: { scope: ["web"] },
      },
    ]);
    expect(result).toEqual({
      ok: true,
      status: 200,
      body: {
        code: "one-time",
        expires_at: "2026-11-25T12:15:00+00:00",
        scope: ["web"],
        auth_origin: AUTH_ORIGIN,
        instructions: "Join with this code.",
      },
    });
  });

  it("revokes one grant by its id", async () => {
    const { agents, sent } = harness(() =>
      jsonResponse({ revoked: GRANT.agent_id }),
    );

    const result = await agents.revoke(WORKSPACE, GRANT.agent_id);

    expect(sent.map((request) => request.line)).toEqual([
      `${WORKSPACE} DELETE /_agent/grants/${GRANT.agent_id}`,
    ]);
    expect(result).toMatchObject({
      ok: true,
      body: { revoked: GRANT.agent_id },
    });
  });

  it("says a scope the gateway refuses cannot be invited to", async () => {
    const { agents } = harness(() =>
      jsonResponse({ error: "no such app: nope" }, 400),
    );

    expect(await agents.invite(WORKSPACE, ["nope"])).toEqual({
      ok: false,
      status: 400,
      body: { error: "no such app: nope", reason: "AGENT_INVITE_REFUSED" },
    });
  });

  it("says an agent the gateway no longer knows is gone", async () => {
    const { agents } = harness(() =>
      jsonResponse({ error: "no such agent" }, 404),
    );

    expect(await agents.revoke(WORKSPACE, GRANT.agent_id)).toEqual({
      ok: false,
      status: 404,
      body: { error: "no such agent", reason: "AGENT_GONE" },
    });
  });

  it("says a gateway with no such route is from before visiting agents", async () => {
    const { agents } = harness(() => new Response("", { status: 404 }));

    for (const result of [
      await agents.list(WORKSPACE),
      await agents.invite(WORKSPACE, "workspace"),
      await agents.revoke(WORKSPACE, GRANT.agent_id),
    ])
      expect(result).toMatchObject({
        ok: false,
        status: 409,
        body: { reason: "AGENTS_UNSUPPORTED" },
      });
  });

  it("reports any other answer in the gateway's own words, with no reason of its own", async () => {
    const { agents } = harness(() =>
      jsonResponse({ error: "agent access is misconfigured" }, 503),
    );

    expect(await agents.list(WORKSPACE)).toEqual({
      ok: false,
      status: 502,
      body: { error: "agent access is misconfigured" },
    });
  });

  it("answers that no response came when the gateway did not answer", async () => {
    const { agents } = harness(() => {
      throw new TypeError("Failed to fetch");
    });

    expect(await agents.list(WORKSPACE)).toMatchObject({ ok: false, status: 0 });
  });

  it("asks nothing of a workspace that has no address on the web", async () => {
    const agents = createGatewayVisitingAgents(() => null);

    for (const result of [
      await agents.list(WORKSPACE),
      await agents.invite(WORKSPACE, "workspace"),
      await agents.revoke(WORKSPACE, GRANT.agent_id),
    ])
      expect(result).toMatchObject({
        ok: false,
        body: { reason: "NOT_PUBLISHED" },
      });
  });
});
