// The shares the account holds: the rows the shared-workspaces page reads,
// built from the connector's list and the account's records, a removal that
// frees the slot at the connector, and what a platform with the user's
// computer adds to both.

import { afterEach, describe, expect, it, vi } from "vitest";
import { SharedWorkspacesModel } from "../../models/sharedWorkspaces";
import type { SharedWorkspaceRow } from "../../models/sharedWorkspaces";
import { forwardedResponse, platformOverFetch } from "../../testing";
import type { PlatformAdapter } from "../adapter";
import type { UiAccountEntry } from "../feed/messages";
import type { Fetcher, RequestResult } from "../result";
import {
  buildSharedWorkspaceRows,
  createShares,
  describeLastSeen,
  NOT_HOSTED_HERE_REASON,
  NOT_HOSTED_HERE_STATUS,
  parseConnectorTimestamp,
} from "./shares";
import type { ConnectorShares, SharesOptions, SharesRecord } from "./shares";

const ACCOUNT = { userId: "user-me", email: "me@example.com" };
const NOW_MS = Date.parse("2026-11-25T12:00:00Z");

const HOST = "host-" + "a".repeat(32);
const WORKSPACE = "agent-" + "a".repeat(32);
const DOMAIN = "k3j9.a1b2.us1.example.com";

const LIST = "GET /shares";
const RECORDS = "GET /sync/records";
const NO_HOSTED: ReadonlySet<string> = new Set();
const STATUS = `GET /shares/${HOST}/status`;
const REMOVE = `DELETE /shares/${HOST}`;

function shareRecord(overrides: Record<string, unknown> = {}) {
  return {
    host_id: HOST,
    user_id: "a1b2",
    region: "us1",
    workspace_domain: DOMAIN,
    state: "active",
    created_at: "2026-11-04 09:00:00.123456+00:00",
    updated_at: "2026-11-04 09:00:00.123456+00:00",
    last_tunnel_login_at: null,
    entry_label: "shell-1",
    workspace_id: WORKSPACE,
    share_label: "k3j9",
    media_port: null,
    last_seen_at: "2026-11-25 11:50:00+00:00",
    listing_version: 3,
    needs_reshare: false,
    ...overrides,
  };
}

function record(overrides: Partial<SharesRecord> = {}): SharesRecord {
  return {
    agent_id: WORKSPACE,
    host_id: HOST,
    display_name: "Alpha",
    device_label: "laptop",
    state: "active",
    ...overrides,
  };
}

interface Harness {
  shares: ConnectorShares;
  /** What was sent to the connector, the read of the records left out. */
  sent: string[];
  recordReads: () => number;
}

interface HarnessOptions {
  /** The account's records as the connector answers them; null for a
   * connector that cannot. */
  records?: readonly SharesRecord[] | null;
  hosted?: ReadonlySet<string>;
  stopSharing?: SharesOptions["stopSharing"];
}

function harness(
  answer: (line: string) => Response | Promise<Response>,
  options: HarnessOptions = {},
): Harness {
  const records = options.records === undefined ? [record()] : options.records;
  const sent: string[] = [];
  let recordReads = 0;
  const fetcher: Fetcher = async (path, init) => {
    const line = `${init?.method ?? "GET"} ${path}`;
    if (line === RECORDS) {
      recordReads += 1;
      return records === null
        ? forwardedResponse({ detail: "The record store is down" }, 503)
        : forwardedResponse({ records, shared_agent_ids: [] });
    }
    sent.push(line);
    return answer(line);
  };
  const shares = createShares(fetcher, {
    now: () => NOW_MS,
    stopSharing: options.stopSharing,
  });
  return {
    shares: {
      list: () => shares.list(ACCOUNT, options.hosted),
      remove: shares.remove,
    },
    sent,
    recordReads: () => recordReads,
  };
}

function rowsOf(result: RequestResult): SharedWorkspaceRow[] {
  if (!result.ok)
    throw new Error(`expected rows, got ${JSON.stringify(result)}`);
  return (result.body as { rows: SharedWorkspaceRow[] }).rows;
}

function failure(result: RequestResult) {
  if (result.ok) throw new Error("expected a failure");
  return result;
}

function noAnswer(): never {
  throw new TypeError("Failed to fetch");
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("parseConnectorTimestamp", () => {
  it("reads a time as the connector's database prints it", () => {
    expect(parseConnectorTimestamp("2026-11-04 09:00:00.123456+00:00")).toEqual(
      { date: "2026-11-04", ms: Date.parse("2026-11-04T09:00:00.123Z") },
    );
    expect(parseConnectorTimestamp("2026-11-04T23:30:00-05:00")).toEqual({
      date: "2026-11-04",
      ms: Date.parse("2026-11-05T04:30:00Z"),
    });
    expect(parseConnectorTimestamp("2026-11-04T09:00:00Z")?.ms).toBe(
      Date.parse("2026-11-04T09:00:00Z"),
    );
    expect(parseConnectorTimestamp("2026-11-04 09:00:00.5+0100")?.ms).toBe(
      Date.parse("2026-11-04T08:00:00.500Z"),
    );
  });

  it("takes a time with no offset as UTC", () => {
    expect(parseConnectorTimestamp("2026-11-04 09:00:00")?.ms).toBe(
      Date.parse("2026-11-04T09:00:00Z"),
    );
  });

  it("answers null for none and for what is not a time", () => {
    expect(parseConnectorTimestamp(null)).toBeNull();
    expect(parseConnectorTimestamp("")).toBeNull();
    expect(parseConnectorTimestamp("yesterday")).toBeNull();
    expect(parseConnectorTimestamp("2026-13-45 09:00:00")).toBeNull();
  });
});

describe("describeLastSeen", () => {
  const seen = (iso: string) => describeLastSeen(iso, NOW_MS);

  it("words when the share's tunnel was last alive", () => {
    expect(describeLastSeen(null, NOW_MS)).toBe("Never connected");
    expect(seen("not a time")).toBe("Never connected");
    expect(seen("2026-11-25 11:41:00+00:00")).toBe("Connected now");
    expect(seen("2026-11-25 11:40:00+00:00")).toBe("Last connected 1 hour ago");
    expect(seen("2026-11-25 10:59:00+00:00")).toBe("Last connected 1 hour ago");
    expect(seen("2026-11-25 09:00:00+00:00")).toBe(
      "Last connected 3 hours ago",
    );
    expect(seen("2026-11-24 12:00:00+00:00")).toBe("Last connected 1 day ago");
    expect(seen("2026-11-20 12:00:00+00:00")).toBe("Last connected 5 days ago");
  });

  it("reads a stamp ahead of this browser's clock as connected now", () => {
    expect(seen("2026-11-25 12:05:00+00:00")).toBe("Connected now");
  });
});

describe("buildSharedWorkspaceRows", () => {
  it("joins a share to the record of its workspace", () => {
    const rows = buildSharedWorkspaceRows(
      [shareRecord()],
      [record()],
      ACCOUNT.email,
      NO_HOSTED,
      NOW_MS,
    );

    expect(rows).toEqual([
      {
        host_id: HOST,
        workspace_id: WORKSPACE,
        account_email: "me@example.com",
        display_name: "Alpha",
        workspace_domain: DOMAIN,
        device_label: "laptop",
        share_state: "active",
        record_state: "active",
        created_display: "2026-11-04",
        last_seen_display: "Connected now",
        is_likely_leaked: false,
        is_hosted_here: false,
      },
    ]);
  });

  it("lists the shares that take a slot, in the connector's order", () => {
    const rows = buildSharedWorkspaceRows(
      [
        shareRecord({
          host_id: "host-2",
          workspace_id: "agent-2",
          state: "suspended",
        }),
        shareRecord({
          host_id: "host-3",
          workspace_id: "agent-3",
          state: "inactive",
        }),
        shareRecord({ host_id: "host-1", workspace_id: "agent-1" }),
      ],
      [],
      ACCOUNT.email,
      NO_HOSTED,
      NOW_MS,
    );

    expect(rows.map((row) => [row.host_id, row.share_state])).toEqual([
      ["host-2", "suspended"],
      ["host-1", "active"],
    ]);
  });

  it("reads a share whose workspace is destroyed, or unknown, as likely leaked", () => {
    const rows = buildSharedWorkspaceRows(
      [
        shareRecord(),
        shareRecord({
          host_id: "host-2",
          workspace_id: "agent-2",
          created_at: null,
          last_seen_at: null,
        }),
      ],
      [record({ state: "destroyed", display_name: "", device_label: "" })],
      ACCOUNT.email,
      NO_HOSTED,
      NOW_MS,
    );

    expect(rows[0]).toMatchObject({
      record_state: "destroyed",
      is_likely_leaked: true,
      display_name: DOMAIN,
      device_label: "Unknown device",
    });
    expect(rows[1]).toMatchObject({
      workspace_id: "agent-2",
      record_state: "missing",
      is_likely_leaked: true,
      display_name: DOMAIN,
      device_label: "Unknown device",
      created_display: "",
      last_seen_display: "Never connected",
    });
  });

  it("pairs a share that names no workspace through its machine, the active record first", () => {
    const rows = buildSharedWorkspaceRows(
      [shareRecord({ workspace_id: null })],
      [
        record({
          agent_id: "agent-old",
          state: "destroyed",
          display_name: "Old",
        }),
        record({ agent_id: "agent-new", display_name: "New" }),
        record({ agent_id: "agent-elsewhere", host_id: "host-other" }),
      ],
      ACCOUNT.email,
      NO_HOSTED,
      NOW_MS,
    );

    expect(rows[0]).toMatchObject({
      workspace_id: "agent-new",
      display_name: "New",
      record_state: "active",
    });

    const onlyDestroyed = buildSharedWorkspaceRows(
      [shareRecord({ workspace_id: null })],
      [record({ agent_id: "agent-old", state: "destroyed" })],
      ACCOUNT.email,
      NO_HOSTED,
      NOW_MS,
    );

    expect(onlyDestroyed[0]).toMatchObject({
      workspace_id: "agent-old",
      record_state: "destroyed",
    });

    const unpaired = buildSharedWorkspaceRows(
      [shareRecord({ workspace_id: null })],
      [],
      ACCOUNT.email,
      NO_HOSTED,
      NOW_MS,
    );

    expect(unpaired[0]).toMatchObject({
      workspace_id: null,
      record_state: "missing",
    });
  });

  it("does not pair a share that names a workspace through a machine another workspace now has", () => {
    const rows = buildSharedWorkspaceRows(
      [shareRecord({ workspace_id: "agent-gone" })],
      [record()],
      ACCOUNT.email,
      NO_HOSTED,
      NOW_MS,
    );

    expect(rows[0]).toMatchObject({
      workspace_id: "agent-gone",
      record_state: "missing",
    });
  });

  it("skips an entry it cannot read", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);

    const rows = buildSharedWorkspaceRows(
      ["x", { host_id: HOST }, shareRecord()],
      [record()],
      ACCOUNT.email,
      NO_HOSTED,
      NOW_MS,
    );

    expect(rows).toHaveLength(1);
    expect(warn).toHaveBeenCalledTimes(2);
  });
});

describe("the rows of a platform with the user's computer", () => {
  it("joins each share to its record, marks the one this computer runs, and flags the leaked ones", () => {
    const shares = [
      shareRecord({ host_id: "host-live", workspace_id: "agent-live" }),
      shareRecord({
        host_id: "host-gone",
        workspace_id: "agent-gone",
        last_seen_at: "2026-10-26 12:00:00+00:00",
      }),
      shareRecord({
        host_id: "host-orphan",
        workspace_id: "agent-orphan",
        workspace_domain: "orphan.example",
        last_seen_at: null,
      }),
      shareRecord({ host_id: "host-legacy", workspace_id: null }),
      shareRecord({
        host_id: "host-inactive",
        workspace_id: "agent-old",
        state: "inactive",
      }),
    ];
    const records = [
      record({ host_id: "host-live", agent_id: "agent-live" }),
      record({
        host_id: "host-gone",
        agent_id: "agent-gone",
        display_name: "Beta",
        device_label: null,
        state: "destroyed",
      }),
      record({
        host_id: "host-legacy",
        agent_id: "agent-legacy",
        display_name: "Gamma",
        device_label: "desk",
      }),
    ];

    const rows = buildSharedWorkspaceRows(
      shares,
      records,
      ACCOUNT.email,
      new Set(["agent-live"]),
      NOW_MS,
    );

    expect(rows.map((row) => row.host_id)).toEqual([
      "host-live",
      "host-gone",
      "host-orphan",
      "host-legacy",
    ]);
    const [live, gone, orphan, legacy] = rows;
    expect(live).toMatchObject({
      display_name: "Alpha",
      device_label: "This device",
      record_state: "active",
      is_hosted_here: true,
      is_likely_leaked: false,
      last_seen_display: "Connected now",
      created_display: "2026-11-04",
    });
    expect(gone).toMatchObject({
      record_state: "destroyed",
      is_likely_leaked: true,
      is_hosted_here: false,
      last_seen_display: "Last connected 30 days ago",
      device_label: "Unknown device",
    });
    expect(orphan).toMatchObject({
      record_state: "missing",
      display_name: "orphan.example",
      is_likely_leaked: true,
      last_seen_display: "Never connected",
    });
    // A share that names no workspace is this computer's through the record
    // its machine pairs it with.
    expect(legacy).toMatchObject({
      workspace_id: "agent-legacy",
      display_name: "Gamma",
      device_label: "desk",
      record_state: "active",
      is_hosted_here: false,
    });
    expect(
      buildSharedWorkspaceRows(
        [shares[3]],
        records,
        ACCOUNT.email,
        new Set(["agent-legacy"]),
        NOW_MS,
      )[0],
    ).toMatchObject({ device_label: "This device", is_hosted_here: true });
  });

  it("lists the shares with the workspaces the computer runs marked", async () => {
    const { shares } = harness(
      () => forwardedResponse({ shares: [shareRecord()] }),
      { hosted: new Set([WORKSPACE]) },
    );

    expect(rowsOf(await shares.list())).toEqual([
      expect.objectContaining({
        host_id: HOST,
        device_label: "This device",
        is_hosted_here: true,
      }),
    ]);
  });

  it("leaves the removal of a share to the computer that runs its workspace", async () => {
    const stopped: string[] = [];
    const { shares, sent } = harness(() => forwardedResponse(shareRecord()), {
      stopSharing: async (hostId) => {
        stopped.push(hostId);
        return {
          ok: true,
          status: 200,
          body: { host_id: hostId, outcome: "stopped_sharing" },
        };
      },
    });

    const result = await shares.remove(HOST);

    expect(stopped).toEqual([HOST]);
    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { host_id: HOST, outcome: "stopped_sharing" },
    });
    // The computer deleted the share once the workspace held nothing of it.
    expect(sent).toEqual([]);
  });

  it("removes a share at the connector when the computer says it runs no such workspace", async () => {
    const { shares, sent } = harness(
      (line) =>
        line === STATUS
          ? forwardedResponse(shareRecord())
          : forwardedResponse({ host_id: HOST, state: "inactive" }),
      {
        stopSharing: async () => ({
          ok: false,
          status: NOT_HOSTED_HERE_STATUS,
          body: {
            error:
              "This device runs no workspace on that host for this account.",
            reason: NOT_HOSTED_HERE_REASON,
          },
        }),
      },
    );

    const result = await shares.remove(HOST);

    expect(sent).toEqual([STATUS, REMOVE]);
    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { host_id: HOST, outcome: "removed" },
    });
  });

  it("removes nothing at the connector when the computer could not stop the share", async () => {
    const refusals: RequestResult[] = [
      {
        ok: false,
        status: 502,
        body: { error: "Imbue Cloud is down", reason: "CONNECTOR_FAILED" },
      },
      // Another 404 of the backend's: the account is not signed in there.
      {
        ok: false,
        status: 404,
        body: {
          error: "This account is not signed in.",
          reason: "NOT_SIGNED_IN",
        },
      },
      { ok: false, status: 0, body: null, answeredBy: "nobody" },
    ];
    for (const refused of refusals) {
      const { shares, sent } = harness(() => forwardedResponse(shareRecord()), {
        stopSharing: async () => refused,
      });

      expect(await shares.remove(HOST)).toEqual(refused);
      expect(sent).toEqual([]);
    }
  });
});

describe("listing the account's shares", () => {
  it("asks the connector for the shares and answers the page's rows", async () => {
    const { shares, sent, recordReads } = harness(() =>
      forwardedResponse({ shares: [shareRecord()] }),
    );

    const result = await shares.list();

    expect(sent).toEqual([LIST]);
    expect(recordReads()).toBe(1);
    expect(result).toEqual({
      ok: true,
      status: 200,
      body: {
        account_id: "user-me",
        email: "me@example.com",
        rows: [
          expect.objectContaining({
            host_id: HOST,
            display_name: "Alpha",
            record_state: "active",
            is_hosted_here: false,
          }),
        ],
      },
    });
  });

  it("answers no rows for an account that shares nothing", async () => {
    const { shares } = harness(() => forwardedResponse({ shares: [] }), {
      records: [],
    });

    expect(rowsOf(await shares.list())).toEqual([]);
  });

  it("answers a sharing failure when the connector refuses", async () => {
    const { shares } = harness(() =>
      forwardedResponse({ detail: "The share store is down" }, 503),
    );

    expect(failure(await shares.list())).toEqual({
      ok: false,
      status: 502,
      body: {
        error: "Could not list this account's shares: The share store is down",
        reason: "CONNECTOR_FAILED",
      },
    });
  });

  it("names a lapsed session as one, so the page offers the sign-in", async () => {
    const { shares } = harness(() =>
      forwardedResponse({ detail: "Missing Bearer credentials" }, 401),
    );

    expect(failure(await shares.list()).body).toMatchObject({
      reason: "SIGN_IN_EXPIRED",
    });
  });

  it("leaves a connector that does not answer as nobody's answer", async () => {
    const { shares } = harness(noAnswer);

    expect(failure(await shares.list())).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
  });

  it("fails without the account's records, and never calls a share leaked for want of them", async () => {
    const { shares } = harness(
      () => forwardedResponse({ shares: [shareRecord()] }),
      { records: null },
    );

    const failed = failure(await shares.list());

    expect(failed.status).toBe(502);
    expect(failed.body).toMatchObject({ reason: "CONNECTOR_FAILED" });
  });

  it("fails on an answer it cannot read", async () => {
    const { shares } = harness(() => forwardedResponse({ shares: "none" }));

    expect(failure(await shares.list()).body).toMatchObject({
      reason: "CONNECTOR_FAILED",
    });
  });
});

describe("removing a share", () => {
  it("removes a share that takes a slot at the connector", async () => {
    const { shares, sent } = harness((line) =>
      line === STATUS
        ? forwardedResponse(shareRecord())
        : forwardedResponse({ host_id: HOST, state: "inactive" }),
    );

    const result = await shares.remove(HOST);

    expect(sent).toEqual([STATUS, REMOVE]);
    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { host_id: HOST, outcome: "removed" },
    });
  });

  it("removes a suspended share too", async () => {
    const { shares, sent } = harness((line) =>
      line === STATUS
        ? forwardedResponse(shareRecord({ state: "suspended" }))
        : forwardedResponse({ host_id: HOST, state: "inactive" }),
    );

    await shares.remove(HOST);

    expect(sent).toEqual([STATUS, REMOVE]);
  });

  it("sends nothing more for a share that is already gone", async () => {
    const unknown = harness(() =>
      forwardedResponse({ detail: `No share found for host '${HOST}'` }, 404),
    );

    expect((await unknown.shares.remove(HOST)).ok).toBe(true);
    expect(unknown.sent).toEqual([STATUS]);

    const inactive = harness(() =>
      forwardedResponse(shareRecord({ state: "inactive" })),
    );

    expect((await inactive.shares.remove(HOST)).ok).toBe(true);
    expect(inactive.sent).toEqual([STATUS]);
  });

  it("takes a share that went between the two requests as removed", async () => {
    const { shares } = harness((line) =>
      line === STATUS
        ? forwardedResponse(shareRecord())
        : forwardedResponse({ detail: "No share found" }, 404),
    );

    expect(await shares.remove(HOST)).toEqual({
      ok: true,
      status: 200,
      body: { host_id: HOST, outcome: "removed" },
    });
  });

  it("answers a sharing failure when the status cannot be read, and removes nothing", async () => {
    const { shares, sent } = harness(() =>
      forwardedResponse({ detail: "boom" }, 500),
    );

    expect(failure(await shares.remove(HOST))).toEqual({
      ok: false,
      status: 502,
      body: {
        error: "Could not read this share's status: boom",
        reason: "CONNECTOR_FAILED",
      },
    });
    expect(sent).toEqual([STATUS]);
  });

  it("answers a sharing failure when the connector refuses the removal", async () => {
    const { shares } = harness((line) =>
      line === STATUS
        ? forwardedResponse(shareRecord())
        : forwardedResponse({ detail: "boom" }, 500),
    );

    expect(failure(await shares.remove(HOST)).body).toEqual({
      error: "Could not remove this share: boom",
      reason: "CONNECTOR_FAILED",
    });
  });

  it("leaves a connector that does not answer as nobody's answer", async () => {
    const silentStatus = harness(noAnswer);

    expect(failure(await silentStatus.shares.remove(HOST)).status).toBe(0);

    const silentRemoval = harness((line) =>
      line === STATUS ? forwardedResponse(shareRecord()) : noAnswer(),
    );

    expect(failure(await silentRemoval.shares.remove(HOST))).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
  });
});

describe("the shared-workspaces page over a platform with no computer", () => {
  /** The adapter the page's model is handed, with these shares in place of
   * the desktop's. */
  function platformWith(shares: ConnectorShares): PlatformAdapter {
    const desktop = platformOverFetch(async () => noAnswer());
    return Object.create(desktop, {
      connector: {
        value: (accountId: string) => {
          const connector = desktop.connector(accountId);
          return connector === null ? null : { ...connector, shares };
        },
      },
    }) as PlatformAdapter;
  }

  const accounts: UiAccountEntry[] = [
    {
      user_id: ACCOUNT.userId,
      email: ACCOUNT.email,
      workspace_count: 1,
    },
  ];

  it("draws its rows, and reads them again after a removal", async () => {
    let held = [shareRecord()];
    const { shares, sent } = harness((line) => {
      if (line === LIST) return forwardedResponse({ shares: held });
      if (line === STATUS) return forwardedResponse(held[0]);
      held = [];
      return forwardedResponse({ host_id: HOST, state: "inactive" });
    });
    const model = new SharedWorkspacesModel({
      platform: platformWith(shares),
      redraw: () => undefined,
    });

    await model.load(accounts);

    expect(model.sections[0].failure).toBeNull();
    expect(model.sections[0].rows?.map((row) => row.display_name)).toEqual([
      "Alpha",
    ]);
    expect(model.leakedCount).toBe(0);

    await model.remove(model.sections[0], HOST);

    expect(model.removeFailure).toBeNull();
    expect(model.sections[0].rows).toEqual([]);
    expect(sent).toEqual([LIST, STATUS, REMOVE, LIST]);
  });

  it("words a failed read as one of Imbue Cloud's, with a way to read again", async () => {
    const { shares } = harness(() =>
      forwardedResponse({ detail: "The share store is down" }, 503),
    );
    const model = new SharedWorkspacesModel({
      platform: platformWith(shares),
      redraw: () => undefined,
    });

    await model.load(accounts);

    expect(model.sections[0].rows).toBeNull();
    expect(model.sections[0].failure?.error.message).toContain(
      "Couldn't read this account's shared workspaces from Imbue Cloud",
    );
    expect(model.sections[0].failure?.remedies).toEqual(["retry"]);
  });
});
