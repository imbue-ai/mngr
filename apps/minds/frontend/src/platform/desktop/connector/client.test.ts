// The connector groups the desktop assembles from the shared methods
// and the local backend: which requests go through the account's
// pass-through, and what the backend is asked for itself.

import { describe, expect, it } from "vitest";
import {
  connectorPassthroughUrl,
  forwardedResponse,
  jsonResponse,
} from "../../../testing";
import type { ConnectorClient } from "../../connector/client";
import type { RequestResult } from "../../result";
import { desktopTransportOverFetch, PASSTHROUGH_HEADER } from "../transport";
import { createDesktopConnectorClient } from "./client";

const ACCOUNT_ID = "user-me";
const HOST = "host-" + "a".repeat(32);
const KEY = "agent-" + "a".repeat(32);
const DOMAIN = "k3j9.a1b2.us1.example.com";
const SHELL_LINK = `https://shell-1.${DOMAIN}/`;
const REDEEM = "https://accounts.example/accounts/session?code=c0de";

const LISTED_SHARE = {
  host_id: HOST,
  workspace_id: KEY,
  share_key: KEY,
  workspace_domain: DOMAIN,
  workspace_name: "alpha",
  owner: { user_id: "user-owner", email: "owner@example.com" },
  status: "invited",
  granted_via: "user",
  last_seen_at: null,
  latest_grant_at: "2026-11-04T09:00:00Z",
  targets: [
    {
      app: "system_interface",
      display_name: "alpha",
      link: SHELL_LINK,
      granted_via: "user",
      is_granted_as_app: false,
    },
  ],
};

interface Sent {
  url: string;
  method: string;
  body: unknown;
  credentials: RequestCredentials | undefined;
  isPassthrough: boolean;
}

/** The client over a backend and a connector that answer `answer`, or a
 * plain success where it answers nothing. */
function client(answer: (sent: Sent) => Response | null = () => null): {
  connector: ConnectorClient;
  sent: Sent[];
  lines: () => string[];
} {
  const sent: Sent[] = [];
  const transport = desktopTransportOverFetch(async (url, init) => {
    const request: Sent = {
      url,
      method: init?.method ?? "GET",
      body:
        typeof init?.body === "string" && init.body !== ""
          ? JSON.parse(init.body)
          : null,
      credentials: init?.credentials,
      isPassthrough: new Headers(init?.headers).get(PASSTHROUGH_HEADER) === "1",
    };
    sent.push(request);
    return answer(request) ?? jsonResponse({});
  });
  return {
    connector: createDesktopConnectorClient(transport, ACCOUNT_ID),
    sent,
    lines: () => sent.map((each) => `${each.method} ${each.url}`),
  };
}

function through(path: string): string {
  return connectorPassthroughUrl(ACCOUNT_ID, path);
}

function body(result: RequestResult): Record<string, unknown> {
  if (!result.ok)
    throw new Error(`expected an answer: ${JSON.stringify(result)}`);
  return result.body as Record<string, unknown>;
}

/** A connector that lists the one share and holds no entries. */
function listingOf(request: Sent): Response | null {
  if (request.url === through("/shares/shared-with-me"))
    return forwardedResponse({ matches: [], shares: [LISTED_SHARE] });
  if (request.url === through("/sync/documents/shared_with_me"))
    return forwardedResponse({ documents: [] });
  if (request.url.startsWith(through("/")))
    return forwardedResponse({ host_id: HOST, share_key: KEY });
  return null;
}

describe("what others shared with the account, on the desktop", () => {
  it("opens through the account's pass-through, and has the backend sign the frame in on the way", async () => {
    const { connector, sent, lines } = client((request) =>
      request.url.startsWith("/ui/api/shared-with-me/handoff")
        ? jsonResponse({ redeem_url: REDEEM })
        : listingOf(request),
    );

    const plan = body(await connector.sharedWithMe.open(KEY, null));

    expect(plan).toEqual({
      share_key: KEY,
      host_id: HOST,
      link: SHELL_LINK,
      redeem_url: REDEEM,
      status: "invited",
    });
    expect(lines().sort()).toEqual(
      [
        `GET ${through("/shares/shared-with-me")}`,
        `GET ${through("/sync/documents/shared_with_me")}`,
        `POST /ui/api/shared-with-me/handoff?account=${ACCOUNT_ID}`,
        `PUT ${through(`/shares/shared-with-me/${HOST}/response`)}`,
        // The listing as it stands once the acceptance landed.
        `GET ${through("/shares/shared-with-me")}`,
        // The backend reads its own copy again, for the frame's rows and the gate.
        `POST /ui/api/shared-with-me/refresh?account=${ACCOUNT_ID}`,
      ].sort(),
    );
    const handoff = sent.find((each) => each.url.includes("/handoff"));
    expect(handoff).toMatchObject({
      body: { link: SHELL_LINK },
      credentials: "same-origin",
      isPassthrough: false,
    });
    expect(
      sent
        .filter((each) => each.url.startsWith(through("/")))
        .every((each) => each.isPassthrough),
    ).toBe(true);
  });

  it("opens without a sign-in address when the backend could mint none, or did not answer", async () => {
    for (const handoff of [
      () => jsonResponse({ redeem_url: null }),
      () => jsonResponse({ error: "Not authenticated" }, 401),
    ]) {
      const { connector } = client((request) =>
        request.url.includes("/handoff") ? handoff() : listingOf(request),
      );

      expect(body(await connector.sharedWithMe.open(KEY, null))).toMatchObject({
        link: SHELL_LINK,
        redeem_url: null,
      });
    }
  });

  it("has the backend check a pasted link's address, which the page cannot ask itself", async () => {
    const pasted = "https://notes-7f3a9c1e.zz9.b2.us1.example.com/";
    const checked = client((request) =>
      request.url.includes("/link-check")
        ? jsonResponse({ is_share: true })
        : listingOf(request),
    );

    expect(
      body(await checked.connector.sharedWithMe.addLink(`${pasted}chat`, "")),
    ).toMatchObject({ row: { is_manual: true } });
    expect(
      checked.sent.find((each) => each.url.includes("/link-check")),
    ).toMatchObject({
      url: `/ui/api/shared-with-me/link-check?account=${ACCOUNT_ID}`,
      method: "POST",
      body: { link: pasted },
    });

    for (const refused of [
      () => jsonResponse({ is_share: false }),
      () => jsonResponse({ error: "This app cannot check pasted links" }, 503),
    ]) {
      const { connector, lines } = client((request) =>
        request.url.includes("/link-check") ? refused() : listingOf(request),
      );

      const failed = await connector.sharedWithMe.addLink(pasted, "");

      expect(failed).toMatchObject({
        ok: false,
        body: { code: "not_a_share" },
      });
      expect(lines().filter((line) => line.startsWith("PUT "))).toEqual([]);
    }
  });

  it("tells the backend after a change, and answers the change when the backend cannot be told", async () => {
    const { connector, lines } = client((request) =>
      request.url.includes("/refresh")
        ? jsonResponse(
            { error: "Could not fetch what is shared with you" },
            502,
          )
        : listingOf(request),
    );

    const declined = await connector.sharedWithMe.decline(KEY);

    expect(declined.ok).toBe(true);
    expect(lines().at(-1)).toBe(
      `POST /ui/api/shared-with-me/refresh?account=${ACCOUNT_ID}`,
    );
  });
});

describe("the shares the account holds, on the desktop", () => {
  const WORKSPACE = "agent-" + "b".repeat(32);
  const SHARE = {
    host_id: HOST,
    workspace_id: WORKSPACE,
    workspace_domain: DOMAIN,
    state: "active",
    created_at: "2026-11-04 09:00:00+00:00",
    last_seen_at: null,
  };
  const RECORD = {
    agent_id: WORKSPACE,
    host_id: HOST,
    display_name: "Alpha",
    device_label: "laptop",
    state: "active",
  };
  const HOSTED = `/api/v1/account-shares/${ACCOUNT_ID}/hosted`;
  const STOP = `/api/v1/account-shares/${ACCOUNT_ID}/${HOST}`;

  function connectorOf(request: Sent): Response | null {
    if (request.url === through("/shares"))
      return forwardedResponse({ shares: [SHARE] });
    if (request.url === through("/sync/records"))
      return forwardedResponse({ records: [RECORD], shared_agent_ids: [] });
    if (request.url === through(`/shares/${HOST}/status`))
      return forwardedResponse(SHARE);
    return null;
  }

  it("lists from the connector, under the account and with the workspaces the backend says this computer runs", async () => {
    const { connector, lines } = client((request) =>
      request.url === HOSTED
        ? jsonResponse({
            account_id: ACCOUNT_ID,
            email: "me@example.com",
            workspace_ids: [WORKSPACE],
          })
        : connectorOf(request),
    );

    const listed = body(await connector.shares.list());

    expect(listed).toMatchObject({
      account_id: ACCOUNT_ID,
      email: "me@example.com",
      rows: [
        {
          host_id: HOST,
          account_email: "me@example.com",
          display_name: "Alpha",
          device_label: "This device",
          is_hosted_here: true,
        },
      ],
    });
    expect(lines().sort()).toEqual(
      [
        `GET ${HOSTED}`,
        `GET ${through("/shares")}`,
        `GET ${through("/sync/records")}`,
      ].sort(),
    );
  });

  it("lists nothing it cannot be sure of: the backend's refusal is the answer, and an answer it cannot read is one", async () => {
    const refused = client((request) =>
      request.url === HOSTED
        ? jsonResponse(
            {
              error: "This account is not signed in.",
              reason: "NOT_SIGNED_IN",
            },
            404,
          )
        : connectorOf(request),
    );

    expect(await refused.connector.shares.list()).toMatchObject({
      ok: false,
      status: 404,
      body: { reason: "NOT_SIGNED_IN" },
    });
    expect(refused.lines()).toEqual([`GET ${HOSTED}`]);

    const unreadable = client((request) =>
      request.url === HOSTED ? jsonResponse({}) : connectorOf(request),
    );

    expect((await unreadable.connector.shares.list()).ok).toBe(false);
    expect(unreadable.lines()).toEqual([`GET ${HOSTED}`]);
  });

  it("has the backend stop the share of a workspace this computer runs, and removes nothing itself", async () => {
    const { connector, lines } = client((request) =>
      request.url === STOP
        ? jsonResponse({ host_id: HOST, outcome: "stopped_sharing" })
        : connectorOf(request),
    );

    expect(body(await connector.shares.remove(HOST))).toEqual({
      host_id: HOST,
      outcome: "stopped_sharing",
    });
    expect(lines()).toEqual([`DELETE ${STOP}`]);
  });

  it("removes at the connector the share of a workspace the backend says this computer does not run", async () => {
    const { connector, lines } = client((request) =>
      request.url === STOP
        ? jsonResponse(
            {
              error:
                "This device runs no workspace on that host for this account.",
              reason: "NOT_HOSTED_HERE",
            },
            404,
          )
        : connectorOf(request),
    );

    expect(body(await connector.shares.remove(HOST))).toEqual({
      host_id: HOST,
      outcome: "removed",
    });
    expect(lines()).toEqual([
      `DELETE ${STOP}`,
      `GET ${through(`/shares/${HOST}/status`)}`,
      `DELETE ${through(`/shares/${HOST}`)}`,
    ]);
  });
});
