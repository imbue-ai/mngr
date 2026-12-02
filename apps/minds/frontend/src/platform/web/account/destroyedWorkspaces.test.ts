// The backups kept of destroyed workspaces as the tab lists them and deletes
// one, against the connector the page is served by.

import { describe, expect, it } from "vitest";
import { REPOSITORY_DELETE_WAIT_MS } from "../../connector/backupRepositories";
import { FakeClock, FakeConnector } from "../fakeConnector.testing";
import {
  DOWNLOAD_ELSEWHERE_HINT,
  createWebDestroyedWorkspaces,
} from "./destroyedWorkspaces";

const NOW = Date.parse("2026-11-28T00:00:00Z");

function world() {
  const connector = new FakeConnector(new FakeClock());
  return {
    connector,
    destroyed: createWebDestroyedWorkspaces(connector.fetcher, () => NOW),
  };
}

interface ListedRow {
  agent_id: string;
  display_name: string;
  destroyed_at_display: string;
  days_left_display: string;
  can_download: boolean;
  can_delete: boolean;
  download_hint: string;
}

async function listed(
  destroyed: ReturnType<typeof world>["destroyed"],
): Promise<{ retention_days: number; rows: ListedRow[] }> {
  const result = await destroyed.list();
  if (!result.ok) throw new Error(`the list failed: ${result.status}`);
  return result.body as { retention_days: number; rows: ListedRow[] };
}

/** A workspace that was destroyed at `destroyedAt` and whose backup is kept. */
function addDestroyed(
  connector: FakeConnector,
  name: string,
  destroyedAt: string,
): string {
  const id = connector.addMachine(name).agent_id;
  connector.writeRecord(id, { state: "destroyed", destroyed_at: destroyedAt });
  connector.repositories.push(id);
  return id;
}

const DELETING = (): Response =>
  new Response(JSON.stringify({ status: "deleting", remaining: true }), {
    status: 202,
  });
const STORE_UNREACHABLE = (): Response =>
  new Response(JSON.stringify({ detail: { code: "store_unreachable" } }), {
    status: 502,
  });

/** A connector whose delete of a repository answers each of `early` in turn
 * before it deletes, with each delete sent and each wait before one
 * recorded. A wait ends at once. */
function worldOfSlowDeletes(...early: Array<() => Response>) {
  const connector = new FakeConnector(new FakeClock());
  const deletes: string[] = [];
  const waitDelays: number[] = [];
  const destroyed = createWebDestroyedWorkspaces(
    (path, init) => {
      if (init?.method !== "DELETE") return connector.fetcher(path, init);
      deletes.push(path);
      const answer = early.shift();
      return answer === undefined
        ? connector.fetcher(path, init)
        : Promise.resolve(answer());
    },
    () => NOW,
    (callback, delayMs) => {
      waitDelays.push(delayMs);
      callback();
    },
  );
  return { connector, destroyed, deletes, waitDelays };
}

describe("deleting a destroyed workspace's backup", () => {
  it("deletes that workspace's repository at the connector", async () => {
    const { connector, destroyed } = world();
    const gone = addDestroyed(connector, "gone", "2026-11-01T00:00:00Z");

    expect(await destroyed.deleteBackup(gone)).toMatchObject({ ok: true });
    expect(connector.repositories).toEqual([]);
  });

  it("sends the delete again until the connector says nothing of the backup remains", async () => {
    const { connector, destroyed, deletes, waitDelays } = worldOfSlowDeletes(
      DELETING,
      DELETING,
    );
    const gone = addDestroyed(connector, "gone", "2026-11-01T00:00:00Z");

    expect(await destroyed.deleteBackup(gone)).toMatchObject({
      ok: true,
      status: 200,
    });
    expect(deletes).toEqual(Array(3).fill(`/backups/repositories/${gone}`));
    expect(waitDelays).toEqual([
      REPOSITORY_DELETE_WAIT_MS,
      REPOSITORY_DELETE_WAIT_MS,
    ]);
    expect(connector.repositories).toEqual([]);
  });

  it("answers the failure that ended a deletion, and sends nothing after it", async () => {
    const { connector, destroyed, deletes } = worldOfSlowDeletes(
      DELETING,
      STORE_UNREACHABLE,
    );
    const kept = addDestroyed(connector, "kept", "2026-11-01T00:00:00Z");

    expect(await destroyed.deleteBackup(kept)).toMatchObject({
      ok: false,
      status: 502,
    });
    expect(deletes).toHaveLength(2);
    expect(connector.repositories).toEqual([kept]);
  });
});

describe("the list of destroyed workspaces", () => {
  it("lists each destroyed workspace whose backup is kept, newest destroyed first, with the days it has left", async () => {
    const { connector, destroyed } = world();
    const older = addDestroyed(
      connector,
      "older",
      "2026-11-01 00:00:00.123456",
    );
    const newer = addDestroyed(connector, "newer", "2026-11-20T00:00:00Z");

    const { retention_days, rows } = await listed(destroyed);

    // The fake connector publishes no retention, so the days are counted
    // against what the connector keeps backups for today.
    expect(retention_days).toBe(30);
    expect(rows.map((row) => row.agent_id)).toEqual([newer, older]);
    expect(rows[0]).toMatchObject({
      display_name: "newer",
      destroyed_at_display: "2026-11-20",
      days_left_display: "22 day(s) until deletion",
      can_download: false,
      can_delete: true,
      download_hint: DOWNLOAD_ELSEWHERE_HINT,
    });
    expect(rows[1].days_left_display).toBe("3 day(s) until deletion");
  });

  it("leaves out a workspace that is still in use, and a destroyed one whose backup is gone", async () => {
    const { connector, destroyed } = world();
    const inUse = connector.addMachine("in-use").agent_id;
    connector.repositories.push(inUse);
    const gone = addDestroyed(connector, "gone", "2026-11-20T00:00:00Z");
    connector.repositories.splice(connector.repositories.indexOf(gone), 1);
    const kept = addDestroyed(connector, "kept", "2026-11-21T00:00:00Z");

    const { rows } = await listed(destroyed);

    expect(rows.map((row) => row.agent_id)).toEqual([kept]);
  });

  it("says a backup past its retention is deleting soon", async () => {
    const { connector, destroyed } = world();
    addDestroyed(connector, "old", "2026-10-01T00:00:00Z");

    const { rows } = await listed(destroyed);

    expect(rows[0].days_left_display).toBe("deleting soon");
  });

  it("counts the days against the retention the connector publishes", async () => {
    const { connector } = world();
    addDestroyed(connector, "newer", "2026-11-20T00:00:00Z");
    const destroyed = createWebDestroyedWorkspaces(
      (path, init) =>
        path === "/policies/destroyed-workspace-backups"
          ? Promise.resolve(
              new Response(JSON.stringify({ retention_seconds: 10 * 86_400 })),
            )
          : connector.fetcher(path, init),
      () => NOW,
    );

    const { retention_days, rows } = await listed(destroyed);

    expect(retention_days).toBe(10);
    expect(rows[0].days_left_display).toBe("2 day(s) until deletion");
  });

  it("answers the connector's failure when the repositories cannot be listed", async () => {
    const { connector } = world();
    addDestroyed(connector, "newer", "2026-11-20T00:00:00Z");
    const destroyed = createWebDestroyedWorkspaces(
      (path, init) =>
        path === "/backups/repositories"
          ? Promise.resolve(new Response("{}", { status: 503 }))
          : connector.fetcher(path, init),
      () => NOW,
    );

    expect(await destroyed.list()).toMatchObject({ ok: false, status: 503 });
  });
});
