// Deleting a destroyed workspace's backup from the tab, against the connector
// the page is served by.

import { describe, expect, it } from "vitest";
import { FakeClock, FakeConnector } from "../fakeConnector.testing";
import { createWebDestroyedWorkspaces } from "./destroyedWorkspaces";

function world() {
  const connector = new FakeConnector(new FakeClock());
  return {
    connector,
    destroyed: createWebDestroyedWorkspaces(connector.fetcher),
  };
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

describe("deleting a destroyed workspace's backup", () => {
  it("deletes that workspace's repository at the connector", async () => {
    const { connector, destroyed } = world();
    const gone = addDestroyed(connector, "gone", "2026-11-01T00:00:00Z");

    expect(await destroyed.deleteBackup(gone)).toMatchObject({ ok: true });
    expect(connector.repositories).toEqual([]);
  });
});

describe("the list of destroyed workspaces", () => {
  it("is not one the web has: it answers what a request nobody answered does, and sends nothing", async () => {
    const { connector, destroyed } = world();

    expect(await destroyed.list()).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
    expect(connector.sent).toEqual([]);
  });
});
