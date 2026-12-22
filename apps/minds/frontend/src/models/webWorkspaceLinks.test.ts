import { describe, expect, it } from "vitest";
import type {
  ConnectorShareStatus,
  ShareStatus,
} from "../platform/connector/shareStatus";
import type { ClientResult } from "../platform/result";
import { WebWorkspaceLinks } from "./webWorkspaceLinks";

const RETRY_AFTER_MS = 30_000;
const REFRESH_AFTER_MS = 600_000;

const SUBJECT = {
  agentId: "agent-c4f1",
  hostId: "host-c4f1",
  accountUserId: "user-c4f1",
};

function shareStatus(overrides: Partial<ShareStatus>): ShareStatus {
  return {
    cert_not_after: null,
    chrome_origin: "https://studio.example/",
    created_at: "2026-12-01T00:00:00+00:00",
    entry_label: null,
    host_id: SUBJECT.hostId,
    last_seen_at: null,
    last_tunnel_login_at: null,
    media_port: null,
    needs_reshare: false,
    region: "us1",
    relay_endpoints: [],
    relays: [],
    share_label: null,
    state: "active",
    updated_at: "2026-12-01T00:00:00+00:00",
    workspace_domain: "k3j9.a1b2.us1.shares.example",
    workspace_id: SUBJECT.agentId,
    ...overrides,
  };
}

const UNANSWERED: ClientResult<ShareStatus> = {
  ok: false,
  status: 0,
  body: null,
  answeredBy: "nobody",
};

/** Links over a connector that answers each share read with the next of `answers` (the last repeating),
 * counting its asks and the redraws, on a clock the test moves. */
function linksAnswering(
  answers: readonly ClientResult<ShareStatus>[],
  isOffered = true,
): {
  links: WebWorkspaceLinks;
  asks: string[];
  redraws: number[];
  clock: { nowMs: number };
} {
  const asks: string[] = [];
  const redraws: number[] = [];
  const clock = { nowMs: 1_000_000 };
  const connector: ConnectorShareStatus = {
    get: (hostId) => {
      const answer = answers[Math.min(asks.length, answers.length - 1)];
      asks.push(hostId);
      return Promise.resolve(answer);
    },
  };
  const links = new WebWorkspaceLinks({
    isOffered,
    shareStatusFor: (accountId) =>
      accountId === SUBJECT.accountUserId ? connector : null,
    redraw: () => redraws.push(1),
    retryAfterMs: RETRY_AFTER_MS,
    refreshAfterMs: REFRESH_AFTER_MS,
    now: () => clock.nowMs,
  });
  return { links, asks, redraws, clock };
}

async function settle(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
}

describe("WebWorkspaceLinks", () => {
  it("links an actively shared workspace to its page on the share's web origin, once Imbue Cloud answers", async () => {
    const { links, asks, redraws } = linksAnswering([
      { ok: true, status: 200, body: shareStatus({}) },
    ]);

    expect(links.urlFor(SUBJECT)).toBeNull();
    await settle();

    expect(links.urlFor(SUBJECT)).toBe(
      "https://studio.example/web/workspace/agent-c4f1",
    );
    expect(asks).toEqual([SUBJECT.hostId]);
    expect(redraws).toEqual([1]);
  });

  it("asks Imbue Cloud once per workspace however often it is drawn", async () => {
    const { links, asks } = linksAnswering([
      { ok: true, status: 200, body: shareStatus({}) },
    ]);

    links.urlFor(SUBJECT);
    links.urlFor(SUBJECT);
    await settle();
    links.urlFor(SUBJECT);

    expect(asks).toEqual([SUBJECT.hostId]);
  });

  it.each([
    [
      "a share that is not active",
      { ok: true, status: 200, body: shareStatus({ state: "suspended" }) },
    ],
    [
      "a share with no web origin",
      { ok: true, status: 200, body: shareStatus({ chrome_origin: null }) },
    ],
    [
      "a workspace that was never shared",
      { ok: false, status: 404, body: null, answeredBy: "upstream" },
    ],
  ] as const)("offers no link for %s", async (_case, answer) => {
    const { links, asks, clock } = linksAnswering([
      answer as ClientResult<ShareStatus>,
    ]);

    links.urlFor(SUBJECT);
    await settle();
    clock.nowMs += RETRY_AFTER_MS * 10;

    expect(links.urlFor(SUBJECT)).toBeNull();
    expect(asks).toEqual([SUBJECT.hostId]);
  });

  it("asks again about a share Imbue Cloud did not answer for, once the retry wait has passed", async () => {
    const { links, asks, clock } = linksAnswering([
      UNANSWERED,
      { ok: true, status: 200, body: shareStatus({}) },
    ]);

    links.urlFor(SUBJECT);
    await settle();
    expect(links.urlFor(SUBJECT)).toBeNull();
    expect(asks).toEqual([SUBJECT.hostId]);

    clock.nowMs += RETRY_AFTER_MS;
    links.urlFor(SUBJECT);
    await settle();

    expect(links.urlFor(SUBJECT)).toBe(
      "https://studio.example/web/workspace/agent-c4f1",
    );
    expect(asks).toEqual([SUBJECT.hostId, SUBJECT.hostId]);
  });

  it("asks again once an answer is older than the refresh wait, so a workspace shared since gets its link", async () => {
    const { links, asks, clock } = linksAnswering([
      { ok: false, status: 404, body: null, answeredBy: "upstream" },
      { ok: true, status: 200, body: shareStatus({}) },
    ]);

    links.urlFor(SUBJECT);
    await settle();
    clock.nowMs += REFRESH_AFTER_MS;
    expect(links.urlFor(SUBJECT)).toBeNull();
    await settle();

    expect(links.urlFor(SUBJECT)).toBe(
      "https://studio.example/web/workspace/agent-c4f1",
    );
    expect(asks).toEqual([SUBJECT.hostId, SUBJECT.hostId]);
  });

  it("keeps offering a held link while its refresh goes unanswered", async () => {
    const { links, asks, clock } = linksAnswering([
      { ok: true, status: 200, body: shareStatus({}) },
      UNANSWERED,
    ]);

    links.urlFor(SUBJECT);
    await settle();
    clock.nowMs += REFRESH_AFTER_MS;
    links.urlFor(SUBJECT);
    await settle();

    expect(links.urlFor(SUBJECT)).toBe(
      "https://studio.example/web/workspace/agent-c4f1",
    );
    expect(asks).toEqual([SUBJECT.hostId, SUBJECT.hostId]);
  });

  it("asks nothing where the web is the only way to a workspace, or for one with no account signed in here", async () => {
    const notOffered = linksAnswering(
      [{ ok: true, status: 200, body: shareStatus({}) }],
      false,
    );
    expect(notOffered.links.urlFor(SUBJECT)).toBeNull();

    const signedOut = linksAnswering([
      { ok: true, status: 200, body: shareStatus({}) },
    ]);
    expect(
      signedOut.links.urlFor({ ...SUBJECT, accountUserId: "someone-else" }),
    ).toBeNull();
    await settle();

    expect(notOffered.asks).toEqual([]);
    expect(signedOut.asks).toEqual([]);
  });
});
