// What others have shared with the account, over a connector that keeps the
// real one's rules for a recipient's responses and for an account's
// documents: what each method sends, what it answers the pages, what the
// account keeps at the connector, how a platform's own sign-in and link check
// are used, and how a connector that refuses or does not answer reads.

import { afterEach, describe, expect, it, vi } from "vitest";
import { forwardedResponse } from "../../testing";
import type { RequestResult } from "../result";
import {
  createSharedWithMe,
  RECHECK_AFTER_MS,
  SHARE_ORIGIN_ASK_LIMIT_MS,
} from "./sharedWithMe";
import type { SharedWithMe, SharedWithMeOptions } from "./sharedWithMe";
import { FakeSharingConnector } from "./sharedWithMe.testing";
import type { ListedShare } from "./sharedWithMe.testing";
import { LIVENESS_REREAD_INTERVAL_MS } from "./sharedWithMeListing";

const ACCOUNT = { userId: "user-me", email: "me@example.com" };
const START_MS = Date.parse("2026-11-04T12:00:00Z");

const HOST = "host-" + "a".repeat(32);
const KEY = "agent-" + "a".repeat(32);
const DOMAIN = "k3j9.a1b2.us1.example.com";
const SHELL_LINK = `https://shell-1.${DOMAIN}/`;
const NOTES_LINK = `https://notes-1.${DOMAIN}/`;
const PASTED_LINK = "https://notes-7f3a9c1e.zz9.b2.us1.example.com/";
// The first forty characters of the pasted link's SHA-256.
const PASTED_KEY = "03e3352f9c4b63b64df244b22bd3d075327e4d92";

const MATCHES = "GET /shares/shared-with-me/matches";
const LISTING = "GET /shares/shared-with-me";
const ENTRIES = "GET /sync/documents/shared_with_me";
const entryPut = (key: string): string =>
  `PUT /sync/documents/shared_with_me/${key}`;
const RESPONSE = `/shares/shared-with-me/${HOST}/response`;

function listedShare(overrides: Partial<ListedShare> = {}): ListedShare {
  return {
    host_id: HOST,
    workspace_id: KEY,
    share_key: KEY,
    workspace_domain: DOMAIN,
    workspace_name: "alpha",
    owner: {
      user_id: "user-owner",
      email: "owner@example.com",
      display_name: "Olive",
      profile_picture_url: null,
    },
    status: "invited",
    granted_via: "user",
    last_seen_at: "2026-11-04T11:45:00Z",
    latest_grant_at: "2026-11-04T09:00:00Z",
    first_visited_at: null,
    last_visited_at: null,
    targets: [
      {
        app: "system_interface",
        display_name: "alpha",
        link: SHELL_LINK,
        granted_via: "user",
        is_granted_as_app: false,
      },
      {
        app: "notes",
        display_name: "Notes",
        link: NOTES_LINK,
        granted_via: "user",
        is_granted_as_app: true,
      },
      {
        app: "draw",
        display_name: "Draw",
        link: null,
        granted_via: "user",
        is_granted_as_app: true,
      },
    ],
    ...overrides,
  };
}

interface World {
  connector: FakeSharingConnector;
  shared: SharedWithMe;
  /** The addresses a pasted link's check was sent to. */
  probed: { url: string; init: RequestInit }[];
  changedCount: () => number;
  advance: (ms: number) => void;
  /** The account's entries as the connector holds them, by key. */
  kept: () => Record<string, unknown>;
}

/** The signal every check of a pasted link is sent with, unless a test
 * hands a limit of its own. */
const ASK_LIMIT_SIGNAL = new AbortController().signal;

interface WorldOptions extends Partial<SharedWithMeOptions> {
  /** The connector of an account another window already opened. */
  connector?: FakeSharingConnector;
}

function world(
  shares: ListedShare[] = [listedShare()],
  { connector: opened, ...options }: WorldOptions = {},
): World {
  const connector = opened ?? new FakeSharingConnector(...shares);
  const probed: World["probed"] = [];
  let nowMs = START_MS;
  let changes = 0;
  const shared = createSharedWithMe(connector.fetcher, ACCOUNT.userId, {
    now: () => nowMs,
    onChanged: () => {
      changes += 1;
    },
    fetchShareOrigin: async (url, init) => {
      probed.push({ url, init });
      return new Response(null, { status: 204 });
    },
    askLimit: () => ASK_LIMIT_SIGNAL,
    ...options,
  });
  return {
    connector,
    shared,
    probed,
    changedCount: () => changes,
    advance: (ms) => {
      nowMs += ms;
    },
    kept: () =>
      Object.fromEntries(
        [...connector.documents.values()]
          .filter((document) => document.state === "active")
          .map((document) => [document.doc_id, document.metadata]),
      ),
  };
}

function answer<T = Record<string, unknown>>(result: RequestResult): T {
  if (!result.ok)
    throw new Error(`expected an answer, got ${JSON.stringify(result)}`);
  return result.body as T;
}

function failure(result: RequestResult) {
  if (result.ok) throw new Error("expected a failure");
  return result;
}

function noAnswer(): never {
  throw new TypeError("Failed to fetch");
}

/** Let what is queued run until `isSo` holds. A turn of the event loop
 * costs no time, and comes after every promise that was ready has run. */
async function turnsUntil(isSo: () => boolean): Promise<void> {
  for (let turn = 0; turn < 100 && !isSo(); turn += 1)
    await new Promise<void>((resolve) => setImmediate(resolve));
  if (!isSo()) throw new Error("what the test waited for did not come about");
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("the rows of the home page", () => {
  it("asks for the match set, reads the listing once, and answers a row for each share", async () => {
    const { connector, shared, changedCount } = world([
      listedShare(),
      listedShare({
        host_id: "host-b",
        share_key: "agent-b",
        workspace_domain: "b.example",
        status: "declined",
      }),
    ]);

    const rows = answer<{ id: string; is_owned: boolean }[]>(
      await shared.rows(ACCOUNT.email),
    );

    expect(connector.lines()).toEqual([MATCHES, LISTING]);
    expect(connector.documentLines()).toEqual([ENTRIES]);
    expect(rows.map((row) => [row.id, row.is_owned])).toEqual([
      [KEY, false],
      ["agent-b", false],
    ]);
    expect(changedCount()).toBe(0);
  });

  it("answers the row the desktop's backend sends, under the account the tab is signed in to", async () => {
    const { shared } = world();

    const [row] = answer<Record<string, unknown>[]>(
      await shared.rows(ACCOUNT.email),
    );

    expect(row).toMatchObject({
      id: KEY,
      name: "alpha",
      accent: "#6b7280",
      host_id: HOST,
      account: "me@example.com",
      account_user_id: "user-me",
      is_owned: false,
      is_network_dependent: true,
      share: {
        share_key: KEY,
        host_id: HOST,
        workspace_domain: DOMAIN,
        status: "invited",
        verdict: null,
        verdict_at: null,
        is_manual: false,
      },
    });
  });

  it("reads the listing again only when the match set moved or its liveness may have", async () => {
    const { connector, shared, advance } = world();
    await shared.rows(ACCOUNT.email);
    connector.sent.length = 0;

    await shared.rows(ACCOUNT.email);
    expect(connector.lines()).toEqual([MATCHES]);

    connector.move();
    await shared.rows(ACCOUNT.email);
    expect(connector.lines()).toEqual([MATCHES, MATCHES, LISTING]);

    connector.sent.length = 0;
    advance(LIVENESS_REREAD_INTERVAL_MS);
    await shared.rows(ACCOUNT.email);
    expect(connector.lines()).toEqual([MATCHES, LISTING]);
  });

  it("shows a share that came and one that went on the next poll", async () => {
    const { connector, shared } = world();
    await shared.rows(ACCOUNT.email);

    connector.shares = [
      listedShare({
        host_id: "host-c",
        share_key: "agent-c",
        workspace_domain: "c.example",
      }),
    ];
    const rows = answer<{ id: string }[]>(await shared.rows(ACCOUNT.email));

    expect(rows.map((row) => row.id)).toEqual(["agent-c"]);
  });

  it("lists a pasted link after the shares, and a verdict on the share it was learned of", async () => {
    const { shared } = world();
    await shared.addLink(PASTED_LINK, "");
    await shared.recordVerdict(KEY, "refused");

    const rows = answer<{ id: string; share: Record<string, unknown> }[]>(
      await shared.rows(ACCOUNT.email),
    );

    expect(rows.map((row) => row.id)).toEqual([KEY, PASTED_KEY]);
    expect(rows[0].share).toMatchObject({
      verdict: "refused",
      verdict_at: "2026-11-04T12:00:00.000Z",
    });
    expect(rows[1].share).toMatchObject({
      is_manual: true,
      status: "accepted",
      targets: [{ app: "system_interface", link: PASTED_LINK }],
    });
  });

  it("hands on the connector's own refusal, and a connector that does not answer", async () => {
    const refused = world();
    refused.connector.intercept = () =>
      forwardedResponse({ detail: "Missing Bearer credentials" }, 401);

    expect(failure(await refused.shared.rows(ACCOUNT.email))).toEqual({
      ok: false,
      status: 401,
      body: { detail: "Missing Bearer credentials" },
      answeredBy: "upstream",
    });

    const silent = world();
    silent.connector.intercept = noAnswer;

    expect(failure(await silent.shared.rows(ACCOUNT.email))).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
  });

  it("fails when the listing cannot be read, and reads it on the next poll", async () => {
    const { connector, shared } = world();
    connector.intercept = (line) =>
      line === LISTING ? forwardedResponse({ detail: "boom" }, 500) : null;

    expect(failure(await shared.rows(ACCOUNT.email)).status).toBe(500);

    connector.intercept = () => null;
    expect(answer<unknown[]>(await shared.rows(ACCOUNT.email))).toHaveLength(1);
  });

  it("fails on a match set or a listing it cannot read, and never reads either as nothing shared", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const oddMatches = world();
    oddMatches.connector.intercept = (line) =>
      line === MATCHES ? forwardedResponse({ matches: "none" }) : null;

    expect(failure(await oddMatches.shared.rows(ACCOUNT.email)).status).toBe(
      502,
    );

    const oddListing = world();
    oddListing.connector.intercept = (line) =>
      line === LISTING ? forwardedResponse({ shares: [] }) : null;

    expect(failure(await oddListing.shared.rows(ACCOUNT.email)).status).toBe(
      502,
    );
  });
});

describe("refreshing the listing", () => {
  it("reads the listing whatever the match set says, and answers its rows", async () => {
    const { connector, shared, changedCount } = world();
    await shared.rows(ACCOUNT.email);
    connector.sent.length = 0;

    const refreshed = answer(await shared.refresh());

    expect(connector.lines()).toEqual([LISTING]);
    expect(refreshed).toMatchObject({
      account_id: "user-me",
      fetched_at: "2026-11-04T12:00:00.000Z",
      shares: [{ share_key: KEY, host_id: HOST, status: "invited" }],
    });
    expect(changedCount()).toBe(1);
  });

  it("says the last listing is kept when the connector refuses, and keeps it", async () => {
    const { connector, shared, changedCount } = world();
    await shared.rows(ACCOUNT.email);
    connector.intercept = (line) =>
      line === LISTING
        ? forwardedResponse({ detail: "Service Unavailable" }, 503)
        : null;

    expect(failure(await shared.refresh())).toEqual({
      ok: false,
      status: 503,
      body: {
        error:
          "Could not fetch what is shared with you; the last listing is kept",
      },
      answeredBy: "upstream",
    });
    expect(changedCount()).toBe(0);

    connector.intercept = (line) => (line === LISTING ? noAnswer() : null);
    expect(failure(await shared.refresh())).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
    expect(answer<unknown[]>(await shared.rows(ACCOUNT.email))).toHaveLength(1);
  });

  it("follows a read already running with one of its own, so a change made meanwhile is seen", async () => {
    const { connector, shared } = world();
    const release: (() => void)[] = [];
    connector.intercept = (line) => {
      if (line !== LISTING) return null;
      const shares = [...connector.shares];
      return new Promise<Response>((resolve) => {
        release.push(() => resolve(forwardedResponse({ matches: [], shares })));
      });
    };

    const polled = shared.rows(ACCOUNT.email);
    await turnsUntil(() => release.length === 1);
    connector.shares = [];
    const refreshed = shared.refresh();
    const refreshedAgain = shared.refresh();
    release[0]();
    await turnsUntil(() => release.length === 2);
    release[1]();

    expect(answer<unknown[]>(await polled)).toHaveLength(1);
    expect(answer<{ shares: unknown[] }>(await refreshed).shares).toEqual([]);
    expect(answer<{ shares: unknown[] }>(await refreshedAgain).shares).toEqual(
      [],
    );
    expect(connector.lines().filter((line) => line === LISTING)).toHaveLength(
      2,
    );
  });
});

describe("opening a share", () => {
  it("accepts an invitation, and answers the shell's link with no sign-in address to go through", async () => {
    const { connector, shared, changedCount } = world();

    const plan = answer(await shared.open(KEY, null));

    expect(plan).toEqual({
      share_key: KEY,
      host_id: HOST,
      link: SHELL_LINK,
      redeem_url: null,
      is_confirmed_in_frame: true,
      status: "accepted",
    });
    expect(connector.sent).toEqual([
      { line: LISTING, body: null },
      { line: `PUT ${RESPONSE}`, body: { response: "accepted" } },
      { line: LISTING, body: null },
    ]);
    expect(changedCount()).toBe(1);
  });

  it("answers the link of the app that was asked for", async () => {
    const { shared } = world();

    expect(answer(await shared.open(KEY, "notes")).link).toBe(NOTES_LINK);
  });

  it.each(["accepted", "declined"])(
    "leaves a share that is %s as it stands, and sends the connector nothing",
    async (status) => {
      const { connector, shared, changedCount } = world([
        listedShare({ status }),
      ]);
      await shared.rows(ACCOUNT.email);
      connector.sent.length = 0;

      const plan = answer(await shared.open(KEY, null));

      expect(plan).toMatchObject({ link: SHELL_LINK, status });
      expect(connector.sent).toEqual([]);
      expect(changedCount()).toBe(0);
    },
  );

  it("refuses an app the workspace has registered no address for", async () => {
    const { connector, shared } = world();

    for (const app of ["draw", "absent"])
      expect(failure(await shared.open(KEY, app))).toEqual({
        ok: false,
        status: 409,
        body: {
          error: "The workspace has not registered that address yet",
          code: "no_link",
        },
      });
    expect(connector.lines()).toEqual([LISTING]);
  });

  it("refuses a key nothing is shared under", async () => {
    const { shared } = world();

    expect(failure(await shared.open("agent-other", null))).toEqual({
      ok: false,
      status: 404,
      body: {
        error: "Nothing with that key is shared with this account",
        code: "not_shared",
      },
    });
  });

  it("says the listing could not be read, not that nothing is shared, in a tab that never read it", async () => {
    const { connector, shared } = world();
    connector.intercept = noAnswer;

    expect(failure(await shared.open(KEY, null))).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
  });

  it("refuses the open when the connector refuses the acceptance, in the connector's words", async () => {
    const { connector, shared } = world();
    await shared.rows(ACCOUNT.email);
    connector.intercept = (line) =>
      line.startsWith("PUT")
        ? forwardedResponse({ detail: "The share store is down" }, 503)
        : null;

    expect(failure(await shared.open(KEY, null))).toEqual({
      ok: false,
      status: 503,
      body: {
        error: `Could not record the response to ${KEY}: The share store is down`,
      },
      answeredBy: "upstream",
    });
  });

  it("refuses the open of a share that no longer names the account, and reads the stale listing again", async () => {
    const { connector, shared, changedCount } = world();
    await shared.rows(ACCOUNT.email);
    connector.shares = [];
    connector.sent.length = 0;

    expect(failure(await shared.open(KEY, null))).toEqual({
      ok: false,
      status: 404,
      body: {
        error: `No share found for host '${HOST}'`,
        code: "share_not_found",
      },
      answeredBy: "upstream",
    });
    expect(connector.lines()).toEqual([`PUT ${RESPONSE}`, LISTING]);
    expect(changedCount()).toBe(1);
    expect(failure(await shared.open(KEY, null)).status).toBe(404);
  });

  it("opens a pasted link without asking the connector anything about it", async () => {
    const { connector, shared } = world([]);
    await shared.addLink(PASTED_LINK, "");
    connector.sent.length = 0;

    const plan = answer(await shared.open(PASTED_KEY, null));

    expect(plan).toEqual({
      share_key: PASTED_KEY,
      host_id: "",
      link: PASTED_LINK,
      redeem_url: null,
      is_confirmed_in_frame: true,
      status: "accepted",
    });
    expect(connector.sent).toEqual([]);
  });

  it("opens a pasted link it holds while the connector does not answer", async () => {
    const { connector, shared, advance } = world([]);
    await shared.addLink(PASTED_LINK, "");
    connector.intercept = noAnswer;
    advance(RECHECK_AFTER_MS);

    expect(answer(await shared.open(PASTED_KEY, null)).link).toBe(PASTED_LINK);
  });

  it("cannot open a pasted link in a window that never read the account's entries", async () => {
    const first = world([]);
    await first.shared.addLink(PASTED_LINK, "");
    const reloaded = world([], { connector: first.connector });
    reloaded.connector.intercept = (line) =>
      line === ENTRIES ? noAnswer() : null;

    expect(failure(await reloaded.shared.open(PASTED_KEY, null)).status).toBe(
      0,
    );
  });
});

describe("answering a share", () => {
  it("declines it, and answers the row as the connector then lists it", async () => {
    const { connector, shared, changedCount } = world();
    await shared.rows(ACCOUNT.email);
    connector.sent.length = 0;

    const declined = answer(await shared.decline(KEY));

    expect(declined).toMatchObject({
      share_key: KEY,
      response: "declined",
      row: { share_key: KEY, status: "declined", is_manual: false },
    });
    expect(connector.sent).toEqual([
      { line: `PUT ${RESPONSE}`, body: { response: "declined" } },
      { line: LISTING, body: null },
    ]);
    expect(changedCount()).toBe(1);
  });

  it("takes a decline back", async () => {
    const { connector, shared, changedCount } = world([
      listedShare({ status: "declined" }),
    ]);
    await shared.rows(ACCOUNT.email);
    connector.sent.length = 0;

    const undone = answer(await shared.undoDecline(KEY));

    expect(undone).toMatchObject({
      share_key: KEY,
      response: null,
      row: { share_key: KEY, status: "invited" },
    });
    expect(connector.sent).toEqual([
      { line: `DELETE ${RESPONSE}`, body: null },
      { line: LISTING, body: null },
    ]);
    expect(changedCount()).toBe(1);
  });

  it("reports it, after which it has no row", async () => {
    const { shared, changedCount } = world();

    const reported = answer(await shared.report(KEY));

    expect(reported).toEqual({
      share_key: KEY,
      response: "reported",
      row: null,
    });
    expect(changedCount()).toBe(1);
    expect(answer<unknown[]>(await shared.rows(ACCOUNT.email))).toEqual([]);
  });

  it("removes a listed share by declining it", async () => {
    const { connector, shared } = world();

    const removed = answer(await shared.remove(KEY));

    expect(removed).toMatchObject({
      share_key: KEY,
      outcome: "declined",
      row: { status: "declined" },
    });
    expect(connector.sent[1]).toEqual({
      line: `PUT ${RESPONSE}`,
      body: { response: "declined" },
    });
  });

  it("keeps what was recorded when the listing cannot be read again afterwards", async () => {
    const { connector, shared } = world();
    await shared.rows(ACCOUNT.email);
    connector.intercept = (line) => (line === LISTING ? noAnswer() : null);

    const declined = answer<{ row: { status: string } }>(
      await shared.decline(KEY),
    );
    expect(declined.row.status).toBe("declined");

    const undone = answer<{ row: { status: string } }>(
      await shared.undoDecline(KEY),
    );
    expect(undone.row.status).toBe("invited");

    answer(await shared.report(KEY));
    connector.intercept = (line) =>
      line === LISTING ? forwardedResponse({ detail: "boom" }, 500) : null;
    // The reported share has no row to open, and the read made for one fails.
    expect(failure(await shared.open(KEY, null)).status).toBe(500);
  });

  it("words the connector's stated refusals by their code", async () => {
    const { connector, shared, changedCount } = world();
    await shared.rows(ACCOUNT.email);
    connector.intercept = (line) =>
      line.startsWith("PUT")
        ? forwardedResponse(
            {
              detail: {
                code: "rate_limited",
                limit: 5,
                message: "Too many reports today",
              },
            },
            429,
          )
        : null;

    expect(failure(await shared.report(KEY))).toEqual({
      ok: false,
      status: 429,
      body: { error: "Too many reports today", code: "rate_limited" },
      answeredBy: "upstream",
    });

    connector.intercept = (line) =>
      line.startsWith("DELETE")
        ? forwardedResponse(
            {
              detail: { code: "already_reported", message: "Already reported" },
            },
            409,
          )
        : null;

    expect(failure(await shared.undoDecline(KEY))).toEqual({
      ok: false,
      status: 409,
      body: { error: "Already reported", code: "already_reported" },
      answeredBy: "upstream",
    });
    expect(changedCount()).toBe(0);
  });

  it("answers a connector that does not take the response as nobody's answer", async () => {
    const { connector, shared, changedCount } = world();
    await shared.rows(ACCOUNT.email);
    connector.intercept = (line) =>
      line === MATCHES || line === LISTING ? null : noAnswer();

    for (const act of [
      () => shared.decline(KEY),
      () => shared.report(KEY),
      () => shared.remove(KEY),
      () => shared.undoDecline(KEY),
    ])
      expect(failure(await act())).toEqual({
        ok: false,
        status: 0,
        body: null,
        answeredBy: "nobody",
      });
    expect(changedCount()).toBe(0);
    expect(
      answer<{ share: { status: string } }[]>(
        await shared.rows(ACCOUNT.email),
      )[0].share.status,
    ).toBe("invited");
  });

  it("refuses a response to a pasted link, which has no owner to tell", async () => {
    const { connector, shared } = world([]);
    await shared.addLink(PASTED_LINK, "");
    connector.sent.length = 0;

    for (const act of [
      () => shared.decline(PASTED_KEY),
      () => shared.report(PASTED_KEY),
      () => shared.undoDecline(PASTED_KEY),
    ]) {
      const refused = failure(await act());
      expect(refused.status).toBe(409);
      expect(refused.body).toMatchObject({ code: "manual" });
    }
    expect(connector.sent).toEqual([]);
  });

  it("refuses every action on a key nothing is shared under", async () => {
    const { shared } = world();

    for (const act of [
      () => shared.decline("agent-other"),
      () => shared.undoDecline("agent-other"),
      () => shared.report("agent-other"),
      () => shared.retry("agent-other"),
      () => shared.remove("agent-other"),
      () => shared.recordVerdict("agent-other", "admitted"),
    ]) {
      const refused = failure(await act());
      expect(refused.status).toBe(404);
      expect(refused.body).toMatchObject({ code: "not_shared" });
    }
  });
});

describe("the verdict of a share's last open", () => {
  it("is kept at the connector under the account, with the link it was learned at", async () => {
    const { connector, shared, kept, changedCount } = world();
    await shared.rows(ACCOUNT.email);
    connector.sent.length = 0;

    const recorded = answer(await shared.recordVerdict(KEY, "refused"));

    expect(recorded).toMatchObject({
      share_key: KEY,
      row: { verdict: "refused", verdict_at: "2026-11-04T12:00:00.000Z" },
    });
    expect(kept()).toEqual({
      [KEY]: {
        kind: "listed",
        link: SHELL_LINK,
        last_verdict: "refused",
        last_verdict_at: "2026-11-04T12:00:00.000Z",
        label: "",
      },
    });
    expect(connector.sent).toEqual([]);
    // One document of the account's, as the desktop's backend reads it.
    expect(connector.documentsSent).toEqual([
      { line: ENTRIES, body: null },
      {
        line: entryPut(KEY),
        body: expect.objectContaining({
          kind: "shared_with_me",
          doc_id: KEY,
          document_format: 1,
          revision: 1,
          state: "active",
        }),
      },
    ]);
    expect(connector.documentsSent[1].body).not.toHaveProperty(
      "encrypted_payload",
    );
    expect(changedCount()).toBe(1);
  });

  it("is written once however often the frame reports it, and again when it changes", async () => {
    const { connector, shared, advance, kept, changedCount } = world();
    await shared.recordVerdict(KEY, "admitted");
    advance(60_000);

    const again = answer(await shared.recordVerdict(KEY, "admitted"));

    expect(again).toMatchObject({
      row: { verdict: "admitted", verdict_at: "2026-11-04T12:00:00.000Z" },
    });
    expect(changedCount()).toBe(1);
    expect(
      connector.documentLines().filter((line) => line === entryPut(KEY)),
    ).toHaveLength(1);

    await shared.recordVerdict(KEY, "offline");

    expect(kept()[KEY]).toMatchObject({
      last_verdict: "offline",
      last_verdict_at: "2026-11-04T12:01:00.000Z",
    });
    expect(changedCount()).toBe(2);
  });

  it("is forgotten by a retry, which leaves a share with no verdict alone", async () => {
    const { shared, kept, changedCount } = world();

    expect(answer(await shared.retry(KEY))).toMatchObject({
      share_key: KEY,
      row: { verdict: null },
    });
    expect(changedCount()).toBe(0);

    await shared.recordVerdict(KEY, "sign_in_failed");
    const retried = answer(await shared.retry(KEY));

    expect(retried).toMatchObject({
      share_key: KEY,
      row: { verdict: null, verdict_at: null },
    });
    // The entry stays, with no verdict, as the desktop's backend left it.
    expect(kept()).toEqual({
      [KEY]: {
        kind: "listed",
        link: SHELL_LINK,
        last_verdict: null,
        last_verdict_at: null,
        label: "",
      },
    });
    expect(changedCount()).toBe(2);
  });

  it("is kept on a pasted link's entry, which a retry leaves in place", async () => {
    const { shared, kept } = world([]);
    await shared.addLink(PASTED_LINK, "Notes");

    await shared.recordVerdict(PASTED_KEY, "misconfigured");
    expect(kept()[PASTED_KEY]).toMatchObject({
      kind: "manual",
      link: PASTED_LINK,
      last_verdict: "misconfigured",
      label: "Notes",
    });

    await shared.retry(PASTED_KEY);
    expect(kept()[PASTED_KEY]).toEqual({
      kind: "manual",
      link: PASTED_LINK,
      last_verdict: null,
      last_verdict_at: null,
      label: "Notes",
    });
  });

  it("follows the account to another window, whichever device it is on", async () => {
    const first = world();
    await first.shared.recordVerdict(KEY, "refused");
    await first.shared.addLink(PASTED_LINK, "Notes");

    const elsewhere = world([], { connector: first.connector });
    const rows = answer<{ id: string; share: { verdict: unknown } }[]>(
      await elsewhere.shared.rows(ACCOUNT.email),
    );

    expect(rows.map((row) => [row.id, row.share.verdict])).toEqual([
      [KEY, "refused"],
      [PASTED_KEY, null],
    ]);
  });

  it("is read as a desktop from before the page wrote the entries stored it", async () => {
    const { connector, shared } = world();
    connector.store(KEY, {
      kind: "listed",
      link: SHELL_LINK,
      last_verdict: "offline",
      last_verdict_at: "2026-11-04T10:00:00.123456+00:00",
      label: "",
    });
    // A document that names no kind is a listed share's entry.
    connector.store("agent-b", { last_verdict: "refused" });
    connector.shares.push(
      listedShare({
        host_id: "host-b",
        share_key: "agent-b",
        workspace_domain: "b.example",
      }),
    );

    const rows = answer<{ share: Record<string, unknown> }[]>(
      await shared.rows(ACCOUNT.email),
    );

    expect(
      rows.map((row) => [row.share.verdict, row.share.verdict_at]),
    ).toEqual([
      ["offline", "2026-11-04T10:00:00.123456+00:00"],
      ["refused", null],
    ]);
  });

  it("is seen within a minute of another window recording it", async () => {
    const { connector, shared, advance } = world();
    await shared.rows(ACCOUNT.email);
    connector.store(KEY, {
      kind: "listed",
      link: SHELL_LINK,
      last_verdict: "refused",
      last_verdict_at: "2026-11-04T12:00:10.000Z",
      label: "",
    });
    const verdictOf = async (): Promise<unknown> =>
      answer<{ share: { verdict: unknown } }[]>(
        await shared.rows(ACCOUNT.email),
      )[0].share.verdict;

    advance(RECHECK_AFTER_MS - 1);
    expect(await verdictOf()).toBeNull();
    advance(1);
    expect(await verdictOf()).toBe("refused");
  });

  it("is written on the entry another window changed meanwhile", async () => {
    const mine = world();
    await mine.shared.rows(ACCOUNT.email);
    const theirs = world([], { connector: mine.connector });
    await theirs.shared.recordVerdict(KEY, "offline");
    await theirs.shared.recordVerdict(KEY, "admitted");

    const recorded = answer(await mine.shared.recordVerdict(KEY, "refused"));

    expect(recorded).toMatchObject({ row: { verdict: "refused" } });
    expect(mine.connector.documents.get(KEY)).toMatchObject({
      revision: 3,
      metadata: { last_verdict: "refused" },
    });
  });

  it("is not written again when another window already recorded the same one", async () => {
    const mine = world();
    await mine.shared.recordVerdict(KEY, "offline");
    const theirs = world([], { connector: mine.connector });
    await theirs.shared.recordVerdict(KEY, "refused");

    await mine.shared.recordVerdict(KEY, "refused");

    expect(mine.connector.documents.get(KEY)?.revision).toBe(2);
  });

  it("keeps what another client wrote into the entry that this build does not know", async () => {
    const { connector, shared } = world();
    connector.store(KEY, {
      kind: "listed",
      link: SHELL_LINK,
      last_verdict: null,
      last_verdict_at: null,
      label: "",
      seen_count: 4,
    });

    await shared.recordVerdict(KEY, "admitted");

    expect(connector.documents.get(KEY)?.metadata).toMatchObject({
      last_verdict: "admitted",
      seen_count: 4,
    });
  });

  it("is refused, with a retry and a removal, on an entry a newer app wrote", async () => {
    const { connector, shared, changedCount } = world();
    connector.store(
      KEY,
      {
        kind: "listed",
        link: SHELL_LINK,
        last_verdict: "offline",
        last_verdict_at: "2026-11-04T10:00:00+00:00",
        label: "",
      },
      { document_format: 2 },
    );
    connector.store(
      PASTED_KEY,
      { kind: "manual", link: PASTED_LINK, label: "Nine" },
      { document_format: 2 },
    );

    for (const act of [
      () => shared.recordVerdict(KEY, "admitted"),
      () => shared.retry(KEY),
      () => shared.remove(PASTED_KEY),
    ])
      expect(failure(await act())).toEqual({
        ok: false,
        status: 409,
        body: {
          error:
            "This shared-workspace entry was written by a newer version of Imbue Studio and can only be changed there.",
          code: "too_new",
        },
      });
    // Both are still read and listed.
    const rows = answer<{ id: string; share: { verdict: unknown } }[]>(
      await shared.rows(ACCOUNT.email),
    );
    expect(rows.map((row) => [row.id, row.share.verdict])).toEqual([
      [KEY, "offline"],
      [PASTED_KEY, null],
    ]);
    expect(
      connector.documentLines().filter((line) => line !== ENTRIES),
    ).toEqual([]);
    expect(changedCount()).toBe(0);
  });

  it("is not put back on a pasted link another window removed", async () => {
    const mine = world([]);
    await mine.shared.addLink(PASTED_LINK, "");
    const theirs = world([], { connector: mine.connector });
    await theirs.shared.remove(PASTED_KEY);

    await mine.shared.recordVerdict(PASTED_KEY, "admitted");

    expect(mine.kept()).toEqual({});
    expect(mine.connector.documents.get(PASTED_KEY)).toMatchObject({
      state: "deleted",
      revision: 2,
    });
  });

  it("says so when the connector does not take it, and tells nobody of a change", async () => {
    const { connector, shared, changedCount } = world();
    await shared.rows(ACCOUNT.email);
    connector.intercept = (line) =>
      line === entryPut(KEY)
        ? forwardedResponse({ detail: "The document store is down" }, 503)
        : null;

    expect(failure(await shared.recordVerdict(KEY, "refused"))).toEqual({
      ok: false,
      status: 503,
      body: {
        error:
          "Could not save the change to what is shared with you: The document store is down",
      },
      answeredBy: "upstream",
    });

    connector.intercept = (line) =>
      line === entryPut(KEY) ? noAnswer() : null;

    expect(failure(await shared.recordVerdict(KEY, "refused"))).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
    expect(changedCount()).toBe(0);
  });
});

describe("a pasted link", () => {
  it("is checked at its own address, kept as its origin, and answered as a row", async () => {
    const { shared, probed, kept, changedCount } = world([]);

    const added = answer(
      await shared.addLink(` ${PASTED_LINK}chat?tab=2 `, " Notes "),
    );

    expect(probed).toEqual([
      {
        url: `${PASTED_LINK}_health`,
        init: { credentials: "omit", mode: "cors", signal: ASK_LIMIT_SIGNAL },
      },
    ]);
    expect(added).toMatchObject({
      row: {
        share_key: PASTED_KEY,
        host_id: "",
        workspace_domain: "notes-7f3a9c1e.zz9.b2.us1.example.com",
        workspace_name: "Notes",
        owner: null,
        status: "accepted",
        is_manual: true,
      },
    });
    expect(kept()).toEqual({
      [PASTED_KEY]: {
        kind: "manual",
        link: PASTED_LINK,
        last_verdict: null,
        last_verdict_at: null,
        label: "Notes",
      },
    });
    expect(changedCount()).toBe(1);
  });

  it("is refused when it is not the https address of a host", async () => {
    const { shared, probed, kept } = world([]);

    expect(failure(await shared.addLink("http://plain.example/", ""))).toEqual({
      ok: false,
      status: 400,
      body: {
        error: "Paste the https link of a shared workspace",
        code: "not_a_link",
      },
    });
    expect(probed).toEqual([]);
    expect(kept()).toEqual({});
  });

  it.each<[string, () => Promise<Response>]>([
    [
      "answers as no share gateway does",
      async () => new Response("hi", { status: 203 }),
    ],
    ["answers a refusal", async () => new Response(null, { status: 404 })],
    ["does not answer", async () => noAnswer()],
  ])("is refused when its address %s", async (_name, fetchShareOrigin) => {
    const { shared, kept, changedCount } = world([], { fetchShareOrigin });

    expect(failure(await shared.addLink(PASTED_LINK, ""))).toEqual({
      ok: false,
      status: 409,
      body: {
        error:
          "That address is not a shared workspace, or it is not reachable right now",
        code: "not_a_share",
      },
    });
    expect(kept()).toEqual({});
    expect(changedCount()).toBe(0);
  });

  it("is refused when its address takes the request and never answers it, once the time the check is given is up", async () => {
    const limits: number[] = [];
    const { shared, kept } = world([], {
      // The request ends when its time is up, which here it already is.
      fetchShareOrigin: (_url, init) =>
        init.signal?.aborted === true
          ? Promise.reject(new DOMException("timed out", "TimeoutError"))
          : Promise.resolve(new Response(null, { status: 204 })),
      askLimit: (milliseconds) => {
        limits.push(milliseconds);
        return AbortSignal.abort();
      },
    });

    expect(failure(await shared.addLink(PASTED_LINK, ""))).toMatchObject({
      status: 409,
      body: { code: "not_a_share" },
    });
    expect(limits).toEqual([SHARE_ORIGIN_ASK_LIMIT_MS]);
    expect(kept()).toEqual({});
  });

  it("is taken from a gateway that answers a browser with a session there", async () => {
    const { shared } = world([], {
      fetchShareOrigin: async () => new Response("{}", { status: 200 }),
    });

    expect(answer(await shared.addLink(PASTED_LINK, ""))).toMatchObject({
      row: { share_key: PASTED_KEY },
    });
  });

  it("under a listed share's domain is that share, and nothing more is kept", async () => {
    const { shared, kept, changedCount } = world();

    const added = answer(await shared.addLink(NOTES_LINK, ""));

    expect(added).toMatchObject({ row: { share_key: KEY, is_manual: false } });
    expect(kept()).toEqual({});
    expect(changedCount()).toBe(0);
  });

  it("pasted a second time is the row it already has", async () => {
    const { shared, kept } = world([]);
    await shared.addLink(PASTED_LINK, "Notes");

    const again = answer(await shared.addLink(PASTED_LINK, "Other name"));

    expect(again).toMatchObject({
      row: { share_key: PASTED_KEY, workspace_name: "Notes" },
    });
    expect(Object.keys(kept())).toEqual([PASTED_KEY]);
  });

  it("is not kept while the connector does not answer, and says so", async () => {
    const { connector, shared, changedCount } = world([]);
    connector.intercept = noAnswer;

    expect(failure(await shared.addLink(PASTED_LINK, "")).status).toBe(0);
    expect(changedCount()).toBe(0);
  });

  it("is checked by the platform where the page cannot ask the address itself", async () => {
    const asked: string[] = [];
    const { shared, probed, kept } = world([], {
      isShareOrigin: async (link) => {
        asked.push(link);
        return link === PASTED_LINK;
      },
    });

    expect(answer(await shared.addLink(`${PASTED_LINK}x`, ""))).toMatchObject({
      row: { share_key: PASTED_KEY },
    });
    expect(
      failure(await shared.addLink("https://other.example/", "")).body,
    ).toMatchObject({ code: "not_a_share" });
    expect(asked).toEqual([PASTED_LINK, "https://other.example/"]);
    expect(probed).toEqual([]);
    expect(Object.keys(kept())).toEqual([PASTED_KEY]);
  });

  it("pasted again after it was removed is listed again", async () => {
    const { connector, shared, kept } = world([]);
    await shared.addLink(PASTED_LINK, "Notes");
    await shared.remove(PASTED_KEY);

    const added = answer(await shared.addLink(PASTED_LINK, "Again"));

    expect(added).toMatchObject({
      row: { share_key: PASTED_KEY, workspace_name: "Again" },
    });
    expect(kept()).toEqual({
      [PASTED_KEY]: expect.objectContaining({ label: "Again" }),
    });
    expect(connector.documents.get(PASTED_KEY)).toMatchObject({
      state: "active",
      revision: 3,
    });
  });

  it("is removed outright, with no response sent to anyone", async () => {
    const { connector, shared, kept, changedCount } = world([]);
    await shared.addLink(PASTED_LINK, "");
    connector.sent.length = 0;

    const removed = answer(await shared.remove(PASTED_KEY));

    expect(removed).toEqual({
      share_key: PASTED_KEY,
      outcome: "removed",
      row: null,
    });
    expect(kept()).toEqual({});
    expect(connector.sent).toEqual([]);
    // Its document is marked deleted, so every other window drops it too.
    expect(connector.documents.get(PASTED_KEY)).toMatchObject({
      state: "deleted",
      revision: 2,
    });
    expect(changedCount()).toBe(2);
    expect(answer<unknown[]>(await shared.rows(ACCOUNT.email))).toEqual([]);
  });
});

describe("a platform whose page tells the connector which account a share opens as", () => {
  it("tells it of the link the frame loads, beside the acceptance, and leaves the share's sign-in to the frame", async () => {
    const order: string[] = [];
    const { connector, shared } = world([listedShare()], {
      confirmAccountFor: async (link) => {
        order.push(`confirmed ${link}`);
      },
    });
    await shared.rows(ACCOUNT.email);
    connector.intercept = (line) => {
      if (line === `PUT ${RESPONSE}`) order.push("acceptance answered");
      return null;
    };

    const plan = answer(await shared.open(KEY, "notes"));

    expect(plan).toMatchObject({
      link: NOTES_LINK,
      redeem_url: null,
      is_confirmed_in_frame: true,
    });
    expect(order).toEqual([`confirmed ${NOTES_LINK}`, "acceptance answered"]);
  });
});

describe("a platform that signs the frame in on the way to a share", () => {
  const REDEEM = "https://accounts.example/accounts/session?code=c0de";

  it("asks for the sign-in beside the acceptance, and answers the address the frame loads first", async () => {
    const order: string[] = [];
    const { connector, shared } = world([listedShare()], {
      redeemUrlFor: async (link) => {
        order.push(`sign-in ${link}`);
        return REDEEM;
      },
    });
    await shared.rows(ACCOUNT.email);
    connector.intercept = (line) => {
      if (line === `PUT ${RESPONSE}`) order.push("acceptance answered");
      return null;
    };

    const plan = answer(await shared.open(KEY, null));

    // The share's own sign-in has nothing left to ask in the frame.
    expect(plan).toEqual({
      share_key: KEY,
      host_id: HOST,
      link: SHELL_LINK,
      redeem_url: REDEEM,
      status: "accepted",
    });
    // The frame waits on the sign-in, so it is not left until after the
    // acceptance and the read that follows it.
    expect(order).toEqual([`sign-in ${SHELL_LINK}`, "acceptance answered"]);
  });

  it("signs the frame in to the app that was asked for, and to a share that needs no acceptance", async () => {
    const asked: string[] = [];
    const { connector, shared } = world([listedShare({ status: "declined" })], {
      redeemUrlFor: async (link) => {
        asked.push(link);
        return REDEEM;
      },
    });

    const plan = answer(await shared.open(KEY, "notes"));

    expect(plan).toMatchObject({
      link: NOTES_LINK,
      redeem_url: REDEEM,
      status: "declined",
    });
    expect(asked).toEqual([NOTES_LINK]);
    expect(connector.lines()).toEqual([LISTING]);
  });

  it("signs the frame in to a pasted link, and records no response to it", async () => {
    const { connector, shared } = world([], {
      redeemUrlFor: async () => REDEEM,
    });
    await shared.addLink(PASTED_LINK, "");
    connector.sent.length = 0;

    const plan = answer(await shared.open(PASTED_KEY, null));

    expect(plan).toEqual({
      share_key: PASTED_KEY,
      host_id: "",
      link: PASTED_LINK,
      redeem_url: REDEEM,
      status: "accepted",
    });
    expect(connector.sent).toEqual([]);
  });

  it("still answers the link when no sign-in address could be had", async () => {
    const { shared } = world([listedShare()], {
      redeemUrlFor: async () => null,
    });

    const plan = answer(await shared.open(KEY, null));

    expect(plan).toEqual({
      share_key: KEY,
      host_id: HOST,
      link: SHELL_LINK,
      redeem_url: null,
      status: "accepted",
    });
  });

  it("asks for no sign-in for a target with no address, and refuses the open the connector refuses", async () => {
    const asked: string[] = [];
    const { connector, shared } = world([listedShare()], {
      redeemUrlFor: async (link) => {
        asked.push(link);
        return REDEEM;
      },
    });

    expect(failure(await shared.open(KEY, "draw")).body).toMatchObject({
      code: "no_link",
    });
    expect(asked).toEqual([]);

    connector.intercept = (line) =>
      line === `PUT ${RESPONSE}`
        ? forwardedResponse(
            { detail: { code: "already_reported", message: "reported" } },
            409,
          )
        : null;

    expect(failure(await shared.open(KEY, null)).body).toMatchObject({
      code: "already_reported",
    });
  });
});

describe("telling the platform of a change", () => {
  /** A platform that takes its time to hear of a change. */
  function slowListener(): {
    onChanged: () => Promise<void>;
    heard: () => number;
    /** Settles once the platform has been told for the first time. */
    firstHeard: Promise<void>;
    finish: () => void;
  } {
    let heard = 0;
    const waiting: (() => void)[] = [];
    let noteFirst: () => void = () => undefined;
    const firstHeard = new Promise<void>((resolve) => {
      noteFirst = resolve;
    });
    return {
      onChanged: () => {
        heard += 1;
        noteFirst();
        return new Promise<void>((resolve) => waiting.push(resolve));
      },
      heard: () => heard,
      firstHeard,
      finish: () => waiting.splice(0).forEach((resolve) => resolve()),
    };
  }

  it("waits for it after a change to a row the page is looking at", async () => {
    for (const act of [
      (shared: SharedWithMe) => shared.decline(KEY),
      (shared: SharedWithMe) => shared.report(KEY),
      (shared: SharedWithMe) => shared.remove(KEY),
      (shared: SharedWithMe) => shared.addLink(PASTED_LINK, ""),
      (shared: SharedWithMe) => shared.refresh(),
    ]) {
      const listener = slowListener();
      const { shared } = world([listedShare()], {
        onChanged: listener.onChanged,
      });
      let isAnswered = false;
      const acting = act(shared).then((result) => {
        isAnswered = true;
        return result;
      });

      await listener.firstHeard;
      // Whatever was ready to run has run, and the action has not answered.
      await new Promise<void>((resolve) => setImmediate(resolve));
      expect(isAnswered).toBe(false);
      listener.finish();

      expect((await acting).ok).toBe(true);
    }
  });

  it("does not hold an open, a retry or a verdict for it", async () => {
    const listener = slowListener();
    const { shared } = world([listedShare()], {
      onChanged: listener.onChanged,
    });

    expect((await shared.open(KEY, null)).ok).toBe(true);
    expect((await shared.recordVerdict(KEY, "refused")).ok).toBe(true);
    expect((await shared.retry(KEY)).ok).toBe(true);

    expect(listener.heard()).toBe(3);
  });
});

describe("a window whose rows come from elsewhere", () => {
  it("reads the listing again for a share that came after its last read", async () => {
    const { connector, shared } = world();
    await shared.retry(KEY);
    connector.shares.push(
      listedShare({
        host_id: "host-c",
        share_key: "agent-c",
        workspace_domain: "c.example",
      }),
    );
    connector.sent.length = 0;

    const declined = answer(await shared.decline("agent-c"));

    expect(declined).toMatchObject({ response: "declined" });
    expect(connector.lines()).toEqual([
      LISTING,
      "PUT /shares/shared-with-me/host-c/response",
      LISTING,
    ]);
  });

  it("reads the entries again for a link another window pasted after its last read", async () => {
    const mine = world([]);
    await mine.shared.refresh();
    const theirs = world([], { connector: mine.connector });
    await theirs.shared.addLink(PASTED_LINK, "");

    expect(answer(await mine.shared.open(PASTED_KEY, null)).link).toBe(
      PASTED_LINK,
    );
  });

  it("reads the listing again for a share that came after its last read when it has never read the account's entries", async () => {
    const { connector, shared } = world([listedShare({ status: "accepted" })]);
    connector.intercept = (line) => (line === ENTRIES ? noAnswer() : null);
    expect(answer(await shared.open(KEY, null)).link).toBe(SHELL_LINK);
    connector.intercept = () => null;
    connector.shares.push(
      listedShare({
        host_id: "host-c",
        share_key: "agent-c",
        workspace_domain: "c.example",
      }),
    );
    connector.sent.length = 0;

    const declined = answer(await shared.decline("agent-c"));

    expect(declined).toMatchObject({ response: "declined" });
    expect(connector.lines()).toEqual([
      LISTING,
      "PUT /shares/shared-with-me/host-c/response",
      LISTING,
    ]);
  });

  it("reads the entries again for a link another window pasted after a paste of its own read them", async () => {
    const mine = world([]);
    await mine.shared.refresh();
    mine.advance(RECHECK_AFTER_MS);
    await mine.shared.addLink(
      "https://notes-1b2c3d4e.zz8.b2.us1.example.com/",
      "",
    );
    const theirs = world([], { connector: mine.connector });
    await theirs.shared.addLink(PASTED_LINK, "");

    expect(answer(await mine.shared.open(PASTED_KEY, null)).link).toBe(
      PASTED_LINK,
    );
  });

  it("reads the entries again for a link another window pasted after its last read when its read of the listing failed", async () => {
    const mine = world([]);
    mine.connector.intercept = (line) => (line === LISTING ? noAnswer() : null);
    failure(await mine.shared.open(PASTED_KEY, null));
    mine.connector.intercept = () => null;
    const theirs = world([], { connector: mine.connector });
    await theirs.shared.addLink(PASTED_LINK, "");

    expect(answer(await mine.shared.open(PASTED_KEY, null)).link).toBe(
      PASTED_LINK,
    );
  });

  it("checks a listing it has held for a minute before it acts on a row of it", async () => {
    const { connector, shared, advance } = world();
    await shared.retry(KEY);
    const moved = `https://shell-2.${DOMAIN}/`;
    connector.shares[0].targets = [
      {
        app: "system_interface",
        display_name: "alpha",
        link: moved,
        granted_via: "user",
        is_granted_as_app: false,
      },
    ];
    connector.move();
    connector.sent.length = 0;

    advance(RECHECK_AFTER_MS - 1);
    expect(answer(await shared.retry(KEY))).toBeDefined();
    expect(connector.lines()).toEqual([]);

    advance(1);
    const plan = answer(await shared.open(KEY, null));

    expect(plan.link).toBe(moved);
    expect(connector.lines().slice(0, 2)).toEqual([MATCHES, LISTING]);
  });

  it("checks a listing it has held for a minute when it has never read the account's entries", async () => {
    const { connector, shared, advance } = world([
      listedShare({ status: "accepted" }),
    ]);
    connector.intercept = (line) => (line === ENTRIES ? noAnswer() : null);
    expect(answer(await shared.open(KEY, null)).link).toBe(SHELL_LINK);
    const moved = `https://shell-2.${DOMAIN}/`;
    connector.shares[0].targets = [
      {
        app: "system_interface",
        display_name: "alpha",
        link: moved,
        granted_via: "user",
        is_granted_as_app: false,
      },
    ];
    connector.move();
    connector.intercept = () => null;
    connector.sent.length = 0;

    advance(RECHECK_AFTER_MS);
    const plan = answer(await shared.open(KEY, null));

    expect(plan.link).toBe(moved);
    expect(connector.lines()).toEqual([MATCHES, LISTING]);
  });

  it("acts on the row it holds when the check cannot be made", async () => {
    const { connector, shared, advance } = world([
      listedShare({ status: "accepted" }),
    ]);
    await shared.retry(KEY);
    advance(RECHECK_AFTER_MS);
    connector.intercept = noAnswer;

    expect(answer(await shared.open(KEY, null)).link).toBe(SHELL_LINK);
  });

  it("says the listing could not be read, not that nothing is shared, of a key it does not hold when the read for it fails", async () => {
    const { connector, shared, advance } = world();
    await shared.retry(KEY);
    const unread = {
      status: 502,
      body: {
        error:
          "Could not fetch what is shared with you; the last listing is kept",
      },
    };

    // What is held is current, so the key is read for again.
    connector.intercept = () =>
      forwardedResponse({ detail: "Bad gateway" }, 502);
    expect(failure(await shared.decline("agent-c"))).toMatchObject(unread);
    // What is held has gone a minute unchecked, and the check fails.
    advance(RECHECK_AFTER_MS);
    expect(failure(await shared.decline("agent-c"))).toMatchObject(unread);

    connector.intercept = () => null;
    expect(failure(await shared.decline("agent-c"))).toMatchObject({
      status: 404,
      body: { code: "not_shared" },
    });
  });
});
