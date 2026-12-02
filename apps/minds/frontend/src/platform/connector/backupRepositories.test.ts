import { describe, expect, it } from "vitest";
import { forwardedResponse, settle } from "../../testing";
import { createConnectorApi } from "./api";
import {
  REPOSITORY_DELETE_MAX_CALLS,
  REPOSITORY_DELETE_WAIT_MS,
  createBackupRepositories,
  momentOfStamp,
  isBackupRoomRefusal,
} from "./backupRepositories";
import { connectorFailureOf } from "./failure";

const LIST_REPOSITORIES = "GET /backups/repositories";
const LIST_RECORDS = "GET /sync/records";

/** No workspace's backup is being read. */
const NONE: ReadonlySet<string> = new Set();

function repository(workspaceId: string) {
  return {
    workspace_id: workspaceId,
    repository_url: `rest:https://backups.example.com/user/${workspaceId}/`,
    used_bytes: 10,
    created_at: "2026-01-01T00:00:00Z",
  };
}

function record(agentId: string, state: string, destroyedAt: string | null) {
  return { agent_id: agentId, state, destroyed_at: destroyedAt };
}

/** The account's repositories over a connector that answers by
 * "METHOD path", with every request recorded. A wait between two requests
 * ends at once unless the test takes the waits in hand with `holdWaits`. */
function harness(answers: Record<string, () => Response>) {
  const sent: string[] = [];
  const waitDelays: number[] = [];
  let heldWaits: Array<() => void> | null = null;
  const repositories = createBackupRepositories(
    createConnectorApi(async (path, init) => {
      const line = `${init?.method ?? "GET"} ${path}`;
      sent.push(line);
      const answer = answers[line];
      if (answer === undefined) throw new TypeError("Failed to fetch");
      return answer();
    }),
    (callback, delayMs) => {
      waitDelays.push(delayMs);
      if (heldWaits === null) callback();
      else heldWaits.push(callback);
    },
  );
  return {
    repositories,
    sent,
    waitDelays,
    holdWaits: () => {
      heldWaits = [];
    },
    /** End the waits held so far, then let what they started settle. */
    endWaits: async () => {
      for (const callback of heldWaits?.splice(0) ?? []) callback();
      await settle();
    },
  };
}

/** Each of `answers` in turn, and then the last. */
function inTurn(...answers: Array<() => Response>): () => Response {
  const queue = [...answers];
  return () => {
    const next = queue.length > 1 ? queue.shift() : queue[0];
    if (next === undefined) throw new TypeError("Failed to fetch");
    return next();
  };
}

const DELETING = (): Response =>
  forwardedResponse({ status: "deleting", remaining: true }, 202);
const DELETED = (): Response => forwardedResponse({ status: "deleted" });
const STORE_UNREACHABLE = (): Response =>
  forwardedResponse({ detail: { code: "store_unreachable" } }, 502);

function records(...entries: ReturnType<typeof record>[]): () => Response {
  return () =>
    forwardedResponse({
      records: entries,
      shared_agent_ids: [],
      shared_with_me_matches: null,
    });
}

describe("the moment a record's stamp names", () => {
  it.each([
    ["2026-02-01T05:00:00Z", "2026-02-01T05:00:00.000Z"],
    ["2026-02-01 05:00:00.123456+00:00", "2026-02-01T05:00:00.123Z"],
    ["2026-02-01 05:00:00+05:00", "2026-02-01T00:00:00.000Z"],
    // No offset is UTC, whatever zone this computer is in.
    ["2026-02-01T05:00:00", "2026-02-01T05:00:00.000Z"],
    ["2026-02-01 05:00:00.5", "2026-02-01T05:00:00.500Z"],
  ])("reads %s", (stamp, moment) => {
    expect(new Date(momentOfStamp(stamp)).toISOString()).toBe(moment);
  });

  it.each(["", "soon", "2026-13-45 99:00:00"])("reads none in %j", (stamp) => {
    expect(Number.isNaN(momentOfStamp(stamp))).toBe(true);
  });
});

describe("freeing room for a backup", () => {
  it("deletes the repository of the account's oldest destroyed workspace", async () => {
    const { repositories, sent } = harness({
      [LIST_REPOSITORIES]: () =>
        forwardedResponse([
          repository("agent-live"),
          repository("agent-newer"),
          repository("agent-oldest"),
          repository("agent-unstamped"),
        ]),
      [LIST_RECORDS]: records(
        record("agent-live", "active", null),
        // Stamps written in two offsets order by the moment, not the text.
        record("agent-newer", "destroyed", "2026-02-01T01:00:00Z"),
        // As the connector writes one: a space, and microseconds.
        record("agent-oldest", "destroyed", "2026-02-01 05:00:00.123456+05:00"),
        // A record that does not say when it was destroyed is no candidate.
        record("agent-unstamped", "destroyed", null),
      ),
      "DELETE /backups/repositories/agent-oldest": DELETED,
    });

    expect(await repositories.freeRoom(NONE)).toEqual({
      ok: true,
      status: 200,
      body: { is_freed: true },
    });
    expect(sent.at(-1)).toBe("DELETE /backups/repositories/agent-oldest");
    expect(sent.slice(0, 2).sort()).toEqual([LIST_REPOSITORIES, LIST_RECORDS]);
  });

  it("passes over a workspace whose backup is being read, for the next oldest", async () => {
    const { repositories, sent } = harness({
      [LIST_REPOSITORIES]: () =>
        forwardedResponse([
          repository("agent-oldest"),
          repository("agent-older"),
          repository("agent-newer"),
        ]),
      [LIST_RECORDS]: records(
        record("agent-newer", "destroyed", "2026-03-01T00:00:00Z"),
        record("agent-older", "destroyed", "2026-02-01T00:00:00Z"),
        record("agent-oldest", "destroyed", "2026-01-01T00:00:00Z"),
      ),
      "DELETE /backups/repositories/agent-older": DELETED,
    });

    expect(await repositories.freeRoom(new Set(["agent-oldest"]))).toEqual({
      ok: true,
      status: 200,
      body: { is_freed: true },
    });
    expect(sent.filter((line) => line.startsWith("DELETE"))).toEqual([
      "DELETE /backups/repositories/agent-older",
    ]);
  });

  it("frees nothing when every destroyed workspace's backup is being read", async () => {
    const { repositories, sent } = harness({
      [LIST_REPOSITORIES]: () => forwardedResponse([repository("agent-read")]),
      [LIST_RECORDS]: records(
        record("agent-read", "destroyed", "2026-02-01T00:00:00Z"),
      ),
    });

    expect(await repositories.freeRoom(new Set(["agent-read"]))).toEqual({
      ok: true,
      status: 200,
      body: { is_freed: false },
    });
    expect(sent.filter((line) => line.startsWith("DELETE"))).toEqual([]);
  });

  it("sends the same delete until the repository is gone, and deletes no other", async () => {
    const { repositories, sent, waitDelays, holdWaits, endWaits } = harness({
      [LIST_REPOSITORIES]: () =>
        forwardedResponse([repository("agent-gone"), repository("agent-next")]),
      [LIST_RECORDS]: records(
        record("agent-gone", "destroyed", "2026-02-01T00:00:00Z"),
        record("agent-next", "destroyed", "2026-03-01T00:00:00Z"),
      ),
      "DELETE /backups/repositories/agent-gone": inTurn(
        DELETING,
        DELETING,
        DELETED,
      ),
    });
    holdWaits();
    const deletes = (): string[] =>
      sent.filter((line) => line.startsWith("DELETE"));
    let freed: unknown = null;

    void repositories.freeRoom(NONE).then((result) => {
      freed = result;
    });
    await settle();

    // A delete with more to do has freed nothing yet: the next one waits.
    expect(deletes()).toHaveLength(1);
    expect(freed).toBeNull();
    await endWaits();
    expect(deletes()).toHaveLength(2);
    expect(freed).toBeNull();
    await endWaits();
    expect(freed).toEqual({ ok: true, status: 200, body: { is_freed: true } });
    expect(deletes()).toEqual(
      Array(3).fill("DELETE /backups/repositories/agent-gone"),
    );
    expect(waitDelays).toEqual([
      REPOSITORY_DELETE_WAIT_MS,
      REPOSITORY_DELETE_WAIT_MS,
    ]);
  });

  it("goes on with a deletion one of whose requests the server failed or nothing answered", async () => {
    const { repositories, sent, waitDelays } = harness({
      [LIST_REPOSITORIES]: () =>
        forwardedResponse([repository("agent-gone"), repository("agent-next")]),
      [LIST_RECORDS]: records(
        record("agent-gone", "destroyed", "2026-02-01T00:00:00Z"),
        record("agent-next", "destroyed", "2026-03-01T00:00:00Z"),
      ),
      "DELETE /backups/repositories/agent-gone": inTurn(
        DELETING,
        STORE_UNREACHABLE,
        () => {
          throw new TypeError("Failed to fetch");
        },
        DELETED,
      ),
    });

    expect(await repositories.freeRoom(NONE)).toEqual({
      ok: true,
      status: 200,
      body: { is_freed: true },
    });
    // The deletion under way is the one asked after: no other backup goes.
    expect(sent.filter((line) => line.startsWith("DELETE"))).toEqual(
      Array(4).fill("DELETE /backups/repositories/agent-gone"),
    );
    expect(waitDelays).toEqual(Array(3).fill(REPOSITORY_DELETE_WAIT_MS));
  });

  it.each([
    ["never ends", DELETING],
    ["the server fails every time", STORE_UNREACHABLE],
  ])("gives up on a deletion that %s, as a failure and not as room freed", async (_name, answer) => {
    const { repositories, sent } = harness({
      [LIST_REPOSITORIES]: () => forwardedResponse([repository("agent-gone")]),
      [LIST_RECORDS]: records(
        record("agent-gone", "destroyed", "2026-02-01T00:00:00Z"),
      ),
      "DELETE /backups/repositories/agent-gone": answer,
    });

    const unfinished = await repositories.freeRoom(NONE);

    if (unfinished.ok) throw new Error("expected a failure");
    expect(connectorFailureOf(unfinished).code).toBe(
      "repository_delete_unfinished",
    );
    expect(isBackupRoomRefusal(unfinished)).toBe(false);
    expect(sent.filter((line) => line.startsWith("DELETE"))).toHaveLength(
      REPOSITORY_DELETE_MAX_CALLS,
    );
  });

  it.each([
    [
      "only workspaces in use have a repository",
      [repository("agent-live")],
      [record("agent-live", "active", null)],
    ],
    [
      "the one destroyed workspace with a repository does not say when it was destroyed",
      [repository("agent-unstamped")],
      [record("agent-unstamped", "destroyed", null)],
    ],
    [
      "no destroyed workspace has a repository left",
      [repository("agent-live")],
      [
        record("agent-live", "active", null),
        record("agent-gone", "destroyed", "2026-02-01T00:00:00Z"),
      ],
    ],
  ])("frees nothing, and deletes nothing, when %s", async (_name, kept, known) => {
    const { repositories, sent } = harness({
      [LIST_REPOSITORIES]: () => forwardedResponse(kept),
      [LIST_RECORDS]: records(...known),
    });

    expect(await repositories.freeRoom(NONE)).toEqual({
      ok: true,
      status: 200,
      body: { is_freed: false },
    });
    expect(sent.filter((line) => line.startsWith("DELETE"))).toEqual([]);
  });

  it("answers the failure of a listing, or a refusal of the delete", async () => {
    const unlisted = harness({
      [LIST_REPOSITORIES]: STORE_UNREACHABLE,
      [LIST_RECORDS]: records(),
    });
    expect(await unlisted.repositories.freeRoom(NONE)).toMatchObject({
      ok: false,
      status: 502,
    });

    const undeletable = harness({
      [LIST_REPOSITORIES]: () => forwardedResponse([repository("agent-gone")]),
      [LIST_RECORDS]: records(
        record("agent-gone", "destroyed", "2026-02-01T00:00:00Z"),
      ),
      "DELETE /backups/repositories/agent-gone": () =>
        forwardedResponse({ detail: { code: "workspace_active" } }, 409),
    });
    expect(await undeletable.repositories.freeRoom(NONE)).toMatchObject({
      ok: false,
      status: 409,
    });

    const refusedMidway = harness({
      [LIST_REPOSITORIES]: () => forwardedResponse([repository("agent-gone")]),
      [LIST_RECORDS]: records(
        record("agent-gone", "destroyed", "2026-02-01T00:00:00Z"),
      ),
      "DELETE /backups/repositories/agent-gone": inTurn(DELETING, () =>
        forwardedResponse({ detail: { code: "workspace_active" } }, 409),
      ),
    });
    expect(await refusedMidway.repositories.freeRoom(NONE)).toMatchObject({
      ok: false,
      status: 409,
    });
    expect(
      refusedMidway.sent.filter((line) => line.startsWith("DELETE")),
    ).toHaveLength(2);
  });
});

describe("a refusal for want of room", () => {
  it("is the connector's quota refusal, and no other failure", async () => {
    const { repositories } = harness({
      "POST /backups/repositories": () =>
        forwardedResponse(
          { detail: { code: "quota_exceeded", message: "no room" } },
          403,
        ),
    });
    const refused = await repositories.create("agent-new");
    if (refused.ok) throw new Error("expected a refusal");

    expect(isBackupRoomRefusal(refused)).toBe(true);
    expect(
      isBackupRoomRefusal({ status: 0, body: null, answeredBy: "nobody" }),
    ).toBe(false);
  });
});
