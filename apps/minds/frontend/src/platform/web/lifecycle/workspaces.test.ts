// A workspace's machine on the web, over a fake connector that takes a start
// from stopped alone: a stop, a start, a restart that waits for the stop's
// upload, a destroy, and what is recorded about a workspace.

import { describe, expect, it } from "vitest";
import {
  MAX_CONSECUTIVE_POLL_FAILURES,
  operationEnd,
} from "../../lifecycle/operation";
import { decryptRecordSecrets } from "../account/recordSecrets";
import type { FakeMachine } from "../fakeConnector.testing";
import {
  MACHINE_POLL_INTERVAL_MS,
  MACHINE_TRANSITION_LIMIT_MS,
  READY_LIMIT_MS,
  RUNS_ELSEWHERE_SENTENCE,
} from "./context";
import {
  after,
  begun,
  DATA_KEY,
  PRIVATE_KEY_PEM,
  refusalOf,
  stepsOf,
  World,
} from "./fakes.testing";
import {
  BEING_CREATED_SENTENCE,
  DESTROY_CONFIRM_LIMIT_MS,
  NOT_ANSWERING_AFTER_START_SENTENCE,
} from "./workspaces";

/** A world with one workspace whose record a client has written. */
function worldWith(overrides: Partial<FakeMachine> = {}) {
  const world = new World();
  const machine = world.connector.addMachine("garden", overrides);
  world.connector.writeRecord(machine.agent_id, { device_label: "web" });
  const tab = world.openTab();
  const line = (action: string) =>
    `POST /workspaces/${machine.host_db_id}/${action}`;
  const count = (wanted: string) =>
    world.connector.lines().filter((each) => each === wanted).length;
  return { world, machine, tab, id: machine.agent_id, line, count };
}

const QUOTA_REFUSAL = {
  detail: {
    code: "quota_exceeded",
    message: "Your plan allows 2 running workspaces.",
    entitlement: "max_remote_workspaces",
    limit: 2,
    current: 2,
  },
};

describe("a start", () => {
  it("asks the connector, follows the machine until it runs, and waits for the workspace to answer", async () => {
    const { world, tab, id, machine, line } = worldWith({ status: "stopped" });

    const started = await tab.lifecycle.workspaces.start(id);
    const operation = begun(started);
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS * 3);

    expect(started.status).toBe(202);
    expect(operation.id).toBe(id);
    expect(stepsOf(operation)).toEqual(["running"]);
    expect(world.connector.lines().slice(0, 2)).toEqual([
      "GET /workspaces",
      line("start"),
    ]);
    expect(tab.reach.asked).toEqual([]);

    world.connector.finishStart(id);
    const end = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(operation),
    );

    expect(end).toEqual({ ok: true, status: 200, body: null });
    expect(stepsOf(operation)).toEqual(["running", "done"]);
    expect(tab.reach.asked).toEqual([id]);
    expect(tab.changes).toEqual([`started ${id}`]);
    expect(
      world.connector
        .lines()
        .filter((each) => each === `GET /workspaces/${machine.host_db_id}`),
    ).toHaveLength(5);
  });

  it("is refused in the connector's own sentence when the connector will not begin it", async () => {
    const { world, tab, id, line } = worldWith({ status: "stopped" });
    world.connector.answerNext(line("start"), 403, QUOTA_REFUSAL);

    const refusal = refusalOf(await tab.lifecycle.workspaces.start(id));

    expect(refusal).toMatchObject({
      status: 403,
      answeredBy: "upstream",
      body: {
        error: "Your plan allows 2 running workspaces.",
        code: "quota_exceeded",
      },
    });
    expect(world.clock.pendingWaitCount).toBe(0);
  });

  it("fails with the connector's reason when the machine falls back to stopped", async () => {
    const { world, tab, id } = worldWith({ status: "stopped" });
    const operation = begun(await tab.lifecycle.workspaces.start(id));
    world.connector.failStart(id, "No box in the region has room for it.");

    const end = refusalOf(
      await after(
        world.clock,
        MACHINE_POLL_INTERVAL_MS,
        operationEnd(operation),
      ),
    );

    expect(end.body).toEqual({
      error: "No box in the region has room for it.",
    });
    expect(stepsOf(operation)).toEqual(["running", "failed"]);
    expect(tab.changes).toEqual([]);
  });

  it("says the workspace is not answering when the machine runs and it stays silent", async () => {
    const { world, tab, id } = worldWith({ status: "stopped" });
    tab.reach.states.set(id, "NOT_ANSWERING");
    const operation = begun(await tab.lifecycle.workspaces.start(id));
    world.connector.finishStart(id);
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS);

    await world.clock.advance(READY_LIMIT_MS - 1);
    expect(stepsOf(operation)).toEqual(["running"]);
    const end = refusalOf(await after(world.clock, 1, operationEnd(operation)));

    expect(end.body).toEqual({ error: NOT_ANSWERING_AFTER_START_SENTENCE });
    // The machine did start, which whoever keeps the page's state is told.
    expect(tab.changes).toEqual([`started ${id}`]);
  });

  it("is done once the machine runs for a workspace that cannot be asked from here", async () => {
    const { world, tab, id } = worldWith({ status: "stopped" });
    tab.reach.states.set(id, "NO_WEB_ACCESS");
    const operation = begun(await tab.lifecycle.workspaces.start(id));
    world.connector.finishStart(id);

    const end = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(operation),
    );

    expect(end.ok).toBe(true);
    expect(tab.reach.asked).toEqual([id]);
  });

  it("is refused for a workspace the account holds no machine for", async () => {
    const { world, tab } = worldWith();

    expect(
      refusalOf(await tab.lifecycle.workspaces.start("agent-unknown")),
    ).toMatchObject({ status: 404 });
    expect(world.connector.lines()).toEqual(["GET /workspaces"]);
  });

  it("stops following a machine the connector no longer answers about", async () => {
    const { world, tab, id, machine } = worldWith({ status: "stopped" });
    const operation = begun(await tab.lifecycle.workspaces.start(id));
    for (let read = 0; read < MAX_CONSECUTIVE_POLL_FAILURES; read += 1)
      world.connector.answerNext(`GET /workspaces/${machine.host_db_id}`, 502, {
        detail: "Bad gateway",
      });

    const end = refusalOf(
      await after(
        world.clock,
        MACHINE_POLL_INTERVAL_MS * MAX_CONSECUTIVE_POLL_FAILURES,
        operationEnd(operation),
      ),
    );

    expect(end.status).toBe(502);
    expect(stepsOf(operation)).toEqual(["running", "failed"]);
  });
});

describe("a machine whose claim is still running", () => {
  it("is not started, stopped, restarted, resized, renamed, recoloured or destroyed, and nothing is sent for it", async () => {
    const { world, tab, id } = worldWith({ is_claim_running: true });
    const { workspaces } = tab.lifecycle;
    const refusal = {
      status: 409,
      body: { error: BEING_CREATED_SENTENCE },
    };

    expect(refusalOf(await workspaces.start(id))).toMatchObject(refusal);
    expect(refusalOf(await workspaces.stop(id))).toMatchObject(refusal);
    expect(refusalOf(await workspaces.restart(id))).toMatchObject(refusal);
    expect(refusalOf(await workspaces.destroy(id))).toMatchObject(refusal);
    expect(
      refusalOf(await workspaces.resize(id, { memory_gb: 16 })),
    ).toMatchObject(refusal);
    expect(
      refusalOf(await workspaces.rename(id, "Kitchen garden")),
    ).toMatchObject(refusal);
    expect(refusalOf(await workspaces.recolour(id, "#9fbbd3"))).toMatchObject(
      refusal,
    );

    expect(new Set(world.connector.lines())).toEqual(
      new Set(["GET /workspaces"]),
    );
    expect(world.clock.pendingWaitCount).toBe(0);
  });
});

describe("a stop", () => {
  it("asks the connector and follows the machine until its disks are uploaded", async () => {
    const { world, tab, id, line } = worldWith();

    const operation = begun(await tab.lifecycle.workspaces.stop(id));
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS * 4);

    expect(world.connector.lines().slice(0, 2)).toEqual([
      "GET /workspaces",
      line("stop"),
    ]);
    expect(stepsOf(operation)).toEqual(["running"]);
    expect(tab.changes).toEqual([]);

    world.connector.finishStop(id);
    const end = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(operation),
    );

    expect(end).toEqual({ ok: true, status: 200, body: null });
    expect(stepsOf(operation)).toEqual(["running", "done"]);
    // The stop's end is what the page's state is told of.
    expect(tab.changes).toEqual([`stopped ${id}`]);
    expect(tab.reach.asked).toEqual([]);
  });

  it("is refused in the connector's own sentence", async () => {
    const { tab, id } = worldWith({ status: "starting" });

    expect(refusalOf(await tab.lifecycle.workspaces.stop(id))).toMatchObject({
      status: 409,
      body: {
        error: "Workspace is starting and cannot be stopped right now",
      },
    });
  });

  it.each(["stop", "start"] as const)(
    "ends a %s at once for a machine its operator gave up on meanwhile",
    async (kind) => {
      const { world, tab, id, machine, count } = worldWith({
        status: kind === "stop" ? "running" : "stopped",
      });
      const operation = begun(await tab.lifecycle.workspaces[kind](id));
      world.connector.machineOf(id).status = "crashed";

      const end = refusalOf(
        await after(
          world.clock,
          MACHINE_POLL_INTERVAL_MS,
          operationEnd(operation),
        ),
      );

      expect(end.body).toMatchObject({
        error: expect.stringContaining("has failed and will not run again"),
      });
      expect(
        count(`GET /workspaces/${machine.host_db_id}`),
      ).toBeLessThanOrEqual(2);
      expect(tab.changes).toEqual([]);
    },
  );

  it("fails when the machine has not stopped in the time a stop is given", async () => {
    const { world, tab, id } = worldWith();
    const operation = begun(await tab.lifecycle.workspaces.stop(id));

    const end = refusalOf(
      await after(
        world.clock,
        MACHINE_TRANSITION_LIMIT_MS,
        operationEnd(operation),
      ),
    );

    expect(end.body).toMatchObject({
      error: expect.stringContaining("has not finished stopping"),
    });
  });
});

describe("a restart", () => {
  it("stops the machine, waits for the stop's upload, and only then starts it", async () => {
    const { world, tab, id, line, count } = worldWith();

    const started = await tab.lifecycle.workspaces.restart(id);
    const operation = begun(started);
    // The machine powers down and uploads its disks for a while.
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS * 10);

    expect(started.status).toBe(202);
    expect(count(line("stop"))).toBe(1);
    expect(count(line("start"))).toBe(0);
    expect(stepsOf(operation)).toEqual(["running"]);

    world.connector.finishStop(id);
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS);

    expect(count(line("start"))).toBe(1);
    expect(tab.changes).toEqual([`stopped-to-restart ${id}`]);
    expect(world.connector.machineOf(id).status).toBe("starting");
    expect(stepsOf(operation)).toEqual(["running"]);

    world.connector.finishStart(id);
    const end = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(operation),
    );

    expect(end).toEqual({ ok: true, status: 200, body: { outcome: "done" } });
    expect(stepsOf(operation)).toEqual(["running", "done"]);
    expect(tab.changes).toEqual([`stopped-to-restart ${id}`, `started ${id}`]);
    expect(tab.reach.asked).toEqual([id]);
    expect(count(line("stop"))).toBe(1);
    expect(count(line("start"))).toBe(1);
  });

  it("only starts a machine that is already stopped", async () => {
    const { world, tab, id, line, count } = worldWith({ status: "stopped" });

    const operation = begun(await tab.lifecycle.workspaces.restart(id));
    await world.clock.advance(0);
    world.connector.finishStart(id);
    const end = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(operation),
    );

    expect(end).toMatchObject({ body: { outcome: "done" } });
    expect(count(line("stop"))).toBe(0);
    expect(count(line("start"))).toBe(1);
  });

  it("waits out a stop that is already under way without asking for another", async () => {
    const { world, tab, id, line, count } = worldWith({ status: "stopping" });

    const operation = begun(await tab.lifecycle.workspaces.restart(id));
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS * 2);
    expect(count(line("start"))).toBe(0);
    world.connector.finishStop(id);
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS);
    world.connector.finishStart(id);
    const end = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(operation),
    );

    expect(end).toMatchObject({ body: { outcome: "done" } });
    expect(count(line("stop"))).toBe(0);
    expect(count(line("start"))).toBe(1);
  });

  it("is refused when the connector will not stop the machine", async () => {
    const { world, tab, id, line } = worldWith();
    world.connector.answerNext(line("stop"), 503, {
      detail: "Storage is not configured on this tier.",
    });

    expect(refusalOf(await tab.lifecycle.workspaces.restart(id))).toMatchObject(
      {
        status: 503,
        body: { error: "Storage is not configured on this tier." },
      },
    );
    expect(world.clock.pendingWaitCount).toBe(0);
  });

  it("ends as failed, with the connector's sentence, when the start is refused after the stop", async () => {
    const { world, tab, id, line } = worldWith();
    const operation = begun(await tab.lifecycle.workspaces.restart(id));
    world.connector.finishStop(id);
    world.connector.answerNext(line("start"), 403, QUOTA_REFUSAL);

    const end = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(operation),
    );

    expect(end).toEqual({
      ok: true,
      status: 200,
      body: {
        outcome: "failed",
        error: "Your plan allows 2 running workspaces.",
      },
    });
    expect(stepsOf(operation)).toEqual(["running", "failed"]);
  });
});

describe("a destroy", () => {
  it("releases the machine, and writes nothing to a record the connector retired with it", async () => {
    const { world, tab, id, machine } = worldWith();

    const started = await tab.lifecycle.workspaces.destroy(id);
    const operation = begun(started);
    expect(tab.lifecycle.workspaces.destroyUnderWay(id)).toBe(operation);
    const end = await operationEnd(operation);

    expect(started.status).toBe(202);
    expect(end).toEqual({ ok: true, status: 200, body: { outcome: "done" } });
    expect(stepsOf(operation)).toEqual(["running", "confirming", "done"]);
    expect(world.connector.lines()).toEqual([
      "GET /workspaces",
      `POST /hosts/${machine.host_db_id}/release`,
      "GET /sync/records",
    ]);
    expect(world.connector.records.get(id)?.["state"]).toBe("destroyed");
    expect(tab.reach.forgotten).toEqual([id]);
    expect(tab.changes).toEqual([`destroyed ${id}`]);
  });

  it("writes the record destroyed itself when it still finds it active afterwards", async () => {
    const { world, tab, id } = worldWith();
    // The machine is already gone, and its record was left as it was.
    world.connector.machines.length = 0;

    const end = await operationEnd(
      begun(await tab.lifecycle.workspaces.destroy(id)),
    );

    expect(end).toMatchObject({ body: { outcome: "done" } });
    expect(world.connector.lines()).toEqual([
      "GET /workspaces",
      "GET /sync/records",
      "GET /sync/records",
      "GET /sync/records",
      `PUT /sync/records/by-workspace/${id}`,
    ]);
    expect(world.connector.records.get(id)).toMatchObject({
      state: "destroyed",
      display_name: "garden",
      revision: 3,
    });
  });

  it("is refused for a workspace a desktop runs itself, and leaves its record active", async () => {
    const { world, tab, id } = worldWith();
    // A desktop's own workspace has a record, and no machine at the connector.
    world.connector.machines.length = 0;
    world.connector.writeRecord(id, { provider_kind: "docker" });

    const refused = refusalOf(await tab.lifecycle.workspaces.destroy(id));

    expect(refused).toMatchObject({
      status: 409,
      body: { error: RUNS_ELSEWHERE_SENTENCE, code: "MANAGED_FROM_DESKTOP" },
    });
    expect(
      world.connector.lines().filter((line) => line.startsWith("PUT ")),
    ).toEqual([]);
    expect(world.connector.records.get(id)?.["state"]).toBe("active");
    expect(tab.changes).toEqual([]);
  });

  it("is refused for a workspace on a cloud account of the user's own in the words of that account, and of no computer", async () => {
    const { world, tab, id } = worldWith();
    world.connector.machines.length = 0;
    world.connector.writeRecord(id, {
      provider_kind: "aws_0123456789abcdef0123456789abcdef",
      device_label: "ip-172-31-13-53",
    });

    const refused = refusalOf(await tab.lifecycle.workspaces.destroy(id));

    expect(refused).toMatchObject({
      status: 409,
      body: {
        error:
          "This workspace runs on your AWS account, so it is destroyed from the Imbue Studio desktop app.",
        code: "MANAGED_FROM_DESKTOP",
      },
    });
    expect(world.connector.records.get(id)?.["state"]).toBe("active");
  });

  it("is not confirmed, from a page that did not start it, for a workspace a desktop runs itself", async () => {
    const { world, tab, id } = worldWith();
    world.connector.machines.length = 0;
    world.connector.writeRecord(id, { provider_kind: "docker" });

    const operation = tab.lifecycle.workspaces.destroyUnderWay(id);
    const end = refusalOf(await operationEnd(operation));

    expect(end.body).toMatchObject({ error: RUNS_ELSEWHERE_SENTENCE });
    expect(stepsOf(operation)).toEqual(["running", "failed"]);
    expect(world.connector.records.get(id)?.["state"]).toBe("active");
    expect(tab.changes).toEqual([]);
  });

  it("fails when the connector does not release the machine, and leaves the record active", async () => {
    const { world, tab, id, machine } = worldWith();
    world.connector.answerNext(
      `POST /hosts/${machine.host_db_id}/release`,
      500,
      {
        detail: { code: "internal_error", message: "The teardown failed." },
      },
    );

    const operation = begun(await tab.lifecycle.workspaces.destroy(id));
    const end = refusalOf(await operationEnd(operation));

    expect(end).toMatchObject({
      status: 500,
      body: { error: "The teardown failed." },
    });
    expect(stepsOf(operation)).toEqual(["running", "failed"]);
    expect(world.connector.records.get(id)?.["state"]).toBe("active");
    expect(tab.changes).toEqual([]);
  });

  it("sends the release again when one that failed after the connector began it is tried again", async () => {
    const { world, tab, id, machine } = worldWith();
    const release = `POST /hosts/${machine.host_db_id}/release`;
    world.connector.answerNext(release, 500, {
      detail: { code: "internal_error", message: "The teardown failed." },
    });
    refusalOf(
      await operationEnd(begun(await tab.lifecycle.workspaces.destroy(id))),
    );
    // The connector had begun the release before its teardown failed: the
    // machine is off its list and the record is retired.
    world.connector.machines.length = 0;
    world.connector.writeRecord(id, { state: "destroyed" });

    const again = begun(await tab.lifecycle.workspaces.destroy(id));

    expect(await operationEnd(again)).toMatchObject({
      ok: true,
      body: { outcome: "done" },
    });
    expect(
      world.connector.lines().filter((line) => line === release),
    ).toHaveLength(2);
    // A release that succeeded leaves nothing to send again.
    await operationEnd(begun(await tab.lifecycle.workspaces.destroy(id)));
    expect(
      world.connector.lines().filter((line) => line === release),
    ).toHaveLength(2);
  });

  it("is followed from a page that did not start it, until the machine is gone", async () => {
    const { world, id } = worldWith();
    const other = world.openTab();

    const operation = other.lifecycle.workspaces.destroyUnderWay(id);
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS * 3);
    expect(stepsOf(operation)).toEqual(["running"]);

    // The release another tab sent finishes, and left the record as it was.
    world.connector.machines.length = 0;
    const end = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(operation),
    );

    expect(end).toMatchObject({ body: { outcome: "done" } });
    expect(stepsOf(operation)).toEqual(["running", "confirming", "done"]);
    expect(world.connector.records.get(id)?.["state"]).toBe("destroyed");
    expect(
      world.connector.lines().filter((line) => line.includes("/release")),
    ).toEqual([]);
  });

  it("is given up on when the machine is still there after a minute, so the page may ask again", async () => {
    const { world, tab, id } = worldWith();

    const operation = tab.lifecycle.workspaces.destroyUnderWay(id);
    const end = refusalOf(
      await after(
        world.clock,
        DESTROY_CONFIRM_LIMIT_MS,
        operationEnd(operation),
      ),
    );

    expect(end.body).toEqual({
      error: "The workspace's machine is still there. Destroy it again.",
    });
    expect(stepsOf(operation)).toEqual(["running", "failed"]);
  });
});

describe("what is recorded about a workspace", () => {
  it("renames it by a change to the record that names the name alone", async () => {
    const { world, tab, id } = worldWith();
    const secrets = { ssh_private_key: PRIVATE_KEY_PEM };
    await world.records.applyChange(id, {
      secrets: [{ action: "SET_SSH_KEY", ...secrets }],
    });
    world.connector.sent.length = 0;

    const renamed = await tab.lifecycle.workspaces.rename(
      id,
      "  Kitchen garden ",
    );

    expect(renamed).toEqual({ ok: true, status: 200, body: {} });
    const write = world.connector.sent.find((sent) => sent.method === "PUT");
    expect(write?.body).toMatchObject({ display_name: "Kitchen garden" });
    expect(write?.body).not.toHaveProperty("color");
    expect(write?.body).not.toHaveProperty("encrypted_secrets");
    const stored = world.connector.records.get(id);
    expect(stored).toMatchObject({
      display_name: "Kitchen garden",
      revision: 4,
    });
    expect(
      await decryptRecordSecrets(
        DATA_KEY,
        stored?.["encrypted_secrets"] as string,
      ),
    ).toMatchObject(secrets);
    expect(tab.changes).toEqual([`renamed ${id}`]);
  });

  it("refuses an empty name before anything is sent", async () => {
    const { world, tab, id } = worldWith();

    expect(
      refusalOf(await tab.lifecycle.workspaces.rename(id, "  ")),
    ).toMatchObject({
      status: 400,
      body: { field: "name", error: "A workspace name is required." },
    });
    expect(world.connector.sent).toEqual([]);
  });

  it("refuses a name with no letter or digit before anything is sent, as the desktop does", async () => {
    const { world, tab, id } = worldWith();

    expect(
      refusalOf(await tab.lifecycle.workspaces.rename(id, " \u{1F331} !! ")),
    ).toMatchObject({
      status: 400,
      body: {
        field: "name",
        error: "Workspace name must include at least one letter or number.",
      },
    });
    expect(world.connector.sent).toEqual([]);
  });

  it("refuses a name another active workspace of the account has, or whose host name another machine has, in any case of letters", async () => {
    const { world, tab, id } = worldWith();
    const other = world.connector.addMachine("kitchen-garden");
    world.connector.writeRecord(other.agent_id, {
      display_name: "Allotment",
      device_label: "web",
    });
    const writesBefore = world.connector
      .lines()
      .filter((line) => line.startsWith("PUT ")).length;

    for (const taken of ["ALLOTMENT", "Kitchen Garden"])
      expect(
        refusalOf(await tab.lifecycle.workspaces.rename(id, taken)),
      ).toMatchObject({
        status: 409,
        body: { field: "name", code: "NAME_TAKEN" },
      });

    expect(
      world.connector.lines().filter((line) => line.startsWith("PUT ")),
    ).toHaveLength(writesBefore);
    expect(tab.changes).toEqual([]);
  });

  it("keeps a workspace's own name, in another case, and takes a name only a destroyed workspace had", async () => {
    const { world, tab, id } = worldWith();
    const gone = world.connector.addMachine("old-plot");
    world.connector.writeRecord(gone.agent_id, {
      display_name: "Old plot",
      state: "destroyed",
    });
    world.connector.machines.pop();

    expect((await tab.lifecycle.workspaces.rename(id, "GARDEN")).ok).toBe(true);
    expect((await tab.lifecycle.workspaces.rename(id, "Old plot")).ok).toBe(
      true,
    );
    expect(world.connector.records.get(id)?.["display_name"]).toBe("Old plot");
  });

  it("recolours it by a change to the record, from a locked tab too", async () => {
    const { world, tab, id } = worldWith();
    tab.isUnlocked = false;

    const recoloured = await tab.lifecycle.workspaces.recolour(id, "#9fbbd3");

    expect(recoloured.ok).toBe(true);
    expect(world.connector.records.get(id)).toMatchObject({
      color: "#9fbbd3",
      display_name: "garden",
    });
    expect(tab.changes).toEqual([`recoloured ${id}`]);
  });

  it("answers the failure of a record that could not be written", async () => {
    const { world, tab, id } = worldWith();
    world.connector.answerNext(`PUT /sync/records/by-workspace/${id}`, 409, {
      detail: {
        code: "record_format_too_new",
        message: "This record was written by a newer client",
      },
    });

    expect(
      refusalOf(await tab.lifecycle.workspaces.rename(id, "Kitchen garden")),
    ).toMatchObject({ status: 409, body: { reason: "RECORD_TOO_NEW" } });
    expect(tab.changes).toEqual([]);
  });
});

describe("a machine's size", () => {
  it("is recorded for the machine's next start, and nothing is restarted", async () => {
    const { world, tab, id, machine } = worldWith();

    const resized = await tab.lifecycle.workspaces.resize(id, {
      memory_gb: 16,
      disk_gb: 56,
    });

    expect(resized).toEqual({
      ok: true,
      status: 200,
      body: { is_restart_dispatched: false, operation_id: null },
    });
    const sent = world.connector.sent.at(-1);
    expect(sent?.path).toBe(`/machines/${machine.host_db_id}/resize`);
    expect(sent?.body).toEqual({ target_memory_units: 16, target_disk_gb: 56 });
    expect(tab.changes).toEqual([`resized ${id}`]);
    // The page is told the new size waits for a start.
    expect(await tab.lifecycle.workspaces.machineSize(id, false)).toMatchObject(
      {
        body: {
          memory_gb: 8,
          target_memory_gb: 16,
          target_disk_gb: 56,
          is_restart_needed_to_apply: true,
          is_resize_offer_pending: true,
        },
      },
    );
    expect(world.clock.pendingWaitCount).toBe(0);
  });

  it("sends only the dimension that was changed", async () => {
    const { world, tab, id } = worldWith();

    await tab.lifecycle.workspaces.resize(id, { disk_gb: 56 });

    expect(world.connector.sent.at(-1)?.body).toEqual({ target_disk_gb: 56 });
  });

  it("words the connector's refusals by their reason", async () => {
    const { world, tab, id, machine } = worldWith();
    world.connector.answerNext(
      `POST /machines/${machine.host_db_id}/resize`,
      403,
      {
        detail: {
          code: "quota_exceeded",
          message: "This plan allows 80 units across running machines.",
          entitlement: "max_active_machine_units",
          limit: 80,
          current: 72,
        },
      },
    );

    expect(
      refusalOf(await tab.lifecycle.workspaces.resize(id, { memory_gb: 96 })),
    ).toMatchObject({
      status: 409,
      body: {
        reason: "PLAN_LIMIT",
        detail: "This plan allows 80 units across running machines.",
      },
    });
    expect(tab.changes).toEqual([]);
  });

  it("is offered for changing to an account on the plan that has it, within its quotas", async () => {
    const { world, tab, id } = worldWith();

    expect(await tab.lifecycle.workspaces.machineSize(id, true)).toMatchObject({
      ok: true,
      body: {
        is_available: true,
        is_resizable: true,
        memory_choices_gb: [8, 16, 24, 32, 40, 48, 56, 64, 72, 80],
        max_disk_gb: 1400,
      },
    });

    world.connector.planName = "explorer";
    expect(await tab.lifecycle.workspaces.machineSize(id, true)).toMatchObject({
      body: { is_available: true, is_resizable: false },
    });
  });

  it("is shown as one that could not be read when the connector does not say", async () => {
    const { world, tab, id } = worldWith();
    world.connector.answerNext("GET /workspaces", 502, {
      detail: "Bad gateway",
    });

    expect(await tab.lifecycle.workspaces.machineSize(id, false)).toEqual({
      ok: true,
      status: 200,
      body: { is_available: false, is_read_failed: true },
    });
  });

  it("is not one that could not be read for a workspace a desktop runs itself, which has no machine here", async () => {
    const { world, tab, id } = worldWith();
    world.connector.machines.length = 0;
    world.connector.writeRecord(id, { provider_kind: "docker" });

    expect(await tab.lifecycle.workspaces.machineSize(id, true)).toEqual({
      ok: true,
      status: 200,
      body: { is_available: false, is_read_failed: false },
    });
  });

  it("says a restart is in progress while this tab runs one", async () => {
    const { tab, id } = worldWith();
    begun(await tab.lifecycle.workspaces.restart(id));

    expect(await tab.lifecycle.workspaces.machineSize(id, false)).toMatchObject(
      {
        body: { is_restart_in_progress: true, is_transitioning: true },
      },
    );
  });
});
