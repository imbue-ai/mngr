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
    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { agents: [GRANT], operations: [] },
    });
  });

  it("passes on the operations a gateway names, and reads a gateway that names none as one from before them", async () => {
    const named = harness(() =>
      jsonResponse({
        agents: [],
        operations: ["grants.apps.write", "invites.read", "a.later.one", 7],
        a_later_member: true,
      }),
    );
    expect(await named.agents.list(WORKSPACE)).toEqual({
      ok: true,
      status: 200,
      body: {
        agents: [],
        operations: ["grants.apps.write", "invites.read", "a.later.one"],
      },
    });

    const unreadable = harness(() =>
      jsonResponse({ agents: [], operations: "grants.apps.write" }),
    );
    expect(await unreadable.agents.list(WORKSPACE)).toMatchObject({
      body: { operations: [] },
    });
  });

  it("changes an agent's apps with one request, and answers the grant as it then stands", async () => {
    const edited = { ...GRANT, scope: ["docs", "web"] };
    const { agents, sent } = harness(() =>
      jsonResponse({ agent: edited, revoked: null, a_later_member: 1 }),
    );

    const result = await agents.editApps(WORKSPACE, GRANT.agent_id, {
      addApps: ["docs"],
      removeApps: ["notes"],
    });

    expect(sent).toEqual([
      {
        line: `${WORKSPACE} PATCH /_agent/grants/${GRANT.agent_id}`,
        body: { add_apps: ["docs"], remove_apps: ["notes"] },
      },
    ]);
    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { agent: edited, revoked: null },
    });
  });

  it("answers the grant that went with its last app, and fails an answer that says neither", async () => {
    const removed = harness(() =>
      jsonResponse({ agent: null, revoked: GRANT.agent_id }),
    );
    expect(
      await removed.agents.editApps(WORKSPACE, GRANT.agent_id, {
        addApps: [],
        removeApps: ["web"],
      }),
    ).toEqual({
      ok: true,
      status: 200,
      body: { agent: null, revoked: GRANT.agent_id },
    });

    const unreadable = harness(() => jsonResponse({ ok: true }));
    expect(
      await unreadable.agents.editApps(WORKSPACE, GRANT.agent_id, {
        addApps: ["web"],
        removeApps: [],
      }),
    ).toMatchObject({ ok: false, status: 502 });
  });

  it.each([
    [404, "no agent", "AGENT_GONE"],
    [409, "agent has access to the whole workspace", "AGENT_EDIT_REFUSED"],
    [400, "not a grantable app: terminal", "AGENT_EDIT_REFUSED"],
  ])(
    "names a refused change to an agent's apps (%i) by what the gateway refused",
    async (status, error, reason) => {
      const { agents } = harness(() => jsonResponse({ error }, status));

      expect(
        await agents.editApps(WORKSPACE, GRANT.agent_id, {
          addApps: ["web"],
          removeApps: [],
        }),
      ).toEqual({ ok: false, status, body: { error, reason } });
    },
  );

  const WAITING = {
    invite_id: "vi-" + "2".repeat(32),
    scope: ["web"],
    granter: "user:owner",
    name_hint: "Ada",
    created_at: "2026-11-25T12:00:00+00:00",
    expires_at: "2026-11-26T12:00:00+00:00",
    grant_expires_at: null,
  };

  it("lists the waiting invites, without what this build does not know and with what an entry leaves out", async () => {
    const { agents, sent } = harness(() =>
      jsonResponse({
        invites: [
          { ...WAITING, a_later_member: "ignored" },
          { invite_id: "vi-" + "3".repeat(32), scope: "workspace" },
          { scope: ["web"] },
        ],
      }),
    );

    const result = await agents.listInvites(WORKSPACE);

    expect(sent.map((request) => request.line)).toEqual([
      `${WORKSPACE} GET /_agent/invites`,
    ]);
    expect(result).toEqual({
      ok: true,
      status: 200,
      body: {
        invites: [
          WAITING,
          {
            invite_id: "vi-" + "3".repeat(32),
            scope: "workspace",
            granter: "",
            name_hint: "",
            created_at: "",
            expires_at: "",
            grant_expires_at: null,
          },
        ],
      },
    });
  });

  it("does not read a list of invites it cannot read as an empty one", async () => {
    const noList = harness(() => jsonResponse({ agents: [] }));
    expect(await noList.agents.listInvites(WORKSPACE)).toMatchObject({
      ok: false,
      status: 502,
    });

    const noEntry = harness(() =>
      jsonResponse({ invites: [{ code: "x" }, "vi-1"] }),
    );
    expect(await noEntry.agents.listInvites(WORKSPACE)).toMatchObject({
      ok: false,
      status: 502,
    });

    const empty = harness(() => jsonResponse({ invites: [] }));
    expect(await empty.agents.listInvites(WORKSPACE)).toEqual({
      ok: true,
      status: 200,
      body: { invites: [] },
    });
  });

  it("cancels one waiting invite by its id, and says one that no longer waits is gone", async () => {
    const { agents, sent } = harness(() =>
      jsonResponse({ cancelled: WAITING.invite_id }),
    );

    expect(
      await agents.cancelInvite(WORKSPACE, WAITING.invite_id),
    ).toMatchObject({ ok: true, body: { cancelled: WAITING.invite_id } });
    expect(sent.map((request) => request.line)).toEqual([
      `${WORKSPACE} DELETE /_agent/invites/${WAITING.invite_id}`,
    ]);

    const gone = harness(() =>
      jsonResponse({ error: "no invite is waiting" }, 404),
    );
    expect(await gone.agents.cancelInvite(WORKSPACE, WAITING.invite_id)).toEqual({
      ok: false,
      status: 404,
      body: { error: "no invite is waiting", reason: "AGENT_INVITE_GONE" },
    });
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
        invite_id: "",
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
