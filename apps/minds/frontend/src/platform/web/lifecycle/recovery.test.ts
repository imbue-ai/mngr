// What is wrong with a workspace that does not answer, on the web, and the
// operation that tries to fix it: over a fake connector and a workspace whose
// answers the test sets.

import { describe, expect, it } from "vitest";
import { operationEnd } from "../../lifecycle/operation";
import type { FakeMachine } from "../fakeConnector.testing";
import { MACHINE_POLL_INTERVAL_MS } from "./context";
import { after, begun, refusalOf, stepsOf, World } from "./fakes.testing";
import type { Tab } from "./fakes.testing";

function worldWith(overrides: Partial<FakeMachine> = {}) {
  const world = new World();
  const machine = world.connector.addMachine("garden", overrides);
  world.connector.writeRecord(machine.agent_id, { device_label: "web" });
  const tab = world.openTab();
  const count = (action: string) =>
    world.connector
      .lines()
      .filter(
        (each) => each === `POST /workspaces/${machine.host_db_id}/${action}`,
      ).length;
  return { world, machine, tab, id: machine.agent_id, count };
}

async function stateOf(tab: Tab, id: string) {
  const read = await tab.lifecycle.recovery.state(id);
  if (!read.ok) throw new Error(`the state was not read: ${read.status}`);
  return read.body as Record<string, unknown>;
}

describe("the state of a workspace that may not answer", () => {
  it("is healthy for a machine that runs with a workspace that answers its owner", async () => {
    const { tab, id } = worldWith();

    expect(await stateOf(tab, id)).toEqual({
      agent_id: id,
      workspace_name: "garden",
      health: "healthy",
      health_error: "",
      recovery_kind: null,
      recovery_failure_cause: null,
      ssh_command: "",
      is_host_offline: false,
      device_environment: "NONE",
      is_backend_unreachable: false,
      provider_label: "",
      unreachable_reason: "",
      unreachable_remediation: "",
      is_access_rejected: false,
      is_device_cannot_connect: false,
      device_error_detail: "",
    });
  });

  it("says a stopped machine is offline, without asking the workspace anything", async () => {
    const { tab, id } = worldWith({ status: "stopped" });

    expect(await stateOf(tab, id)).toMatchObject({
      health: "healthy",
      is_host_offline: true,
      is_backend_unreachable: false,
    });
    expect(tab.reach.asked).toEqual([]);
  });

  it("says a machine that runs with a workspace that does not answer is stuck", async () => {
    const { tab, id } = worldWith();
    tab.reach.states.set(id, "NOT_ANSWERING");

    expect(await stateOf(tab, id)).toMatchObject({
      health: "stuck",
      is_host_offline: false,
      is_backend_unreachable: false,
    });
  });

  it.each(["NO_WEB_ACCESS", "BROWSER_UNSUPPORTED", "NOT_OWNER"] as const)(
    "says a workspace that is %s cannot be acted on from here, with why",
    async (state) => {
      const { tab, id } = worldWith();
      tab.reach.states.set(id, state);

      expect(await stateOf(tab, id)).toMatchObject({
        health: "stuck",
        is_backend_unreachable: true,
        is_access_rejected: true,
        unreachable_reason: `the workspace is ${state}`,
      });
    },
  );

  it("is found by the machine's own id too, and names the workspace as the page does", async () => {
    const world = new World();
    const machine = world.connector.addMachine("garden");
    const names = new Map([[machine.agent_id, "Kitchen garden"]]);
    const tab = world.openTab(undefined, (id) => names.get(id) ?? null);

    expect(await stateOf(tab, machine.host_id)).toMatchObject({
      agent_id: machine.agent_id,
      workspace_name: "Kitchen garden",
    });
  });

  it("says a workspace a desktop runs itself that does not answer runs elsewhere, and goes on asking", async () => {
    const { world, tab, id } = worldWith();
    // A desktop's own workspace has a record, and no machine at the connector.
    world.connector.machines.length = 0;
    world.connector.writeRecord(id, {
      provider_kind: "docker",
      device_label: "Ada's MacBook",
    });
    tab.reach.states.set(id, "NOT_ANSWERING");

    expect(await stateOf(tab, id)).toMatchObject({
      agent_id: id,
      workspace_name: "garden",
      health: "stuck",
      is_host_offline: false,
      is_backend_unreachable: true,
      is_access_rejected: false,
      unreachable_reason:
        "This workspace runs on Ada's MacBook, which is not answering. Make sure that computer is on and Imbue Studio is running on it.",
    });
  });

  it("says a workspace on a cloud account of the user's own that does not answer runs there, and where it is started", async () => {
    const { world, tab, id } = worldWith();
    world.connector.machines.length = 0;
    world.connector.writeRecord(id, {
      provider_kind: "aws_0123456789abcdef0123456789abcdef",
      device_label: "ip-172-31-13-53",
    });
    tab.reach.states.set(id, "NOT_ANSWERING");

    expect(await stateOf(tab, id)).toMatchObject({
      health: "stuck",
      is_backend_unreachable: true,
      is_access_rejected: false,
      unreachable_reason:
        "This workspace runs on your AWS account and is not answering. If it is stopped, start it from the Imbue Studio desktop app.",
    });
  });

  it("is healthy for a workspace a desktop runs itself that answers its owner", async () => {
    const { world, tab, id } = worldWith();
    world.connector.machines.length = 0;
    world.connector.writeRecord(id, { provider_kind: "docker" });

    expect(await stateOf(tab, id)).toMatchObject({
      agent_id: id,
      health: "healthy",
      is_backend_unreachable: false,
    });
  });

  it("says why a workspace a desktop runs itself cannot be acted on from this browser", async () => {
    const { world, tab, id } = worldWith();
    world.connector.machines.length = 0;
    world.connector.writeRecord(id, { provider_kind: "docker" });
    tab.reach.states.set(id, "NOT_OWNER");

    expect(await stateOf(tab, id)).toMatchObject({
      health: "stuck",
      is_backend_unreachable: true,
      is_access_rejected: true,
      unreachable_reason: "the workspace is NOT_OWNER",
    });
  });

  it("is refused for an Imbue Cloud workspace whose machine is gone", async () => {
    const { world, tab, id } = worldWith();
    world.connector.machines.length = 0;

    expect(refusalOf(await tab.lifecycle.recovery.state(id))).toMatchObject({
      status: 404,
    });
    expect(tab.reach.asked).toEqual([]);
  });

  it("is refused for a workspace the account holds no machine for", async () => {
    const { tab } = worldWith();

    expect(
      refusalOf(await tab.lifecycle.recovery.state("agent-unknown")),
    ).toMatchObject({ status: 404 });
  });

  it("answers the failure when the connector cannot be asked", async () => {
    const { world, tab, id } = worldWith();
    world.connector.answerNext("GET /workspaces", 502, {
      detail: "Bad gateway",
    });

    expect(refusalOf(await tab.lifecycle.recovery.state(id)).status).toBe(502);
  });

  it("says a machine another client is starting is recovering", async () => {
    const { tab, id } = worldWith({ status: "starting" });

    expect(await stateOf(tab, id)).toMatchObject({
      health: "recovering",
      recovery_kind: "start",
      is_host_offline: false,
    });
  });
});

describe("a recovery", () => {
  it("starts a stopped machine, and reads as recovering until the workspace answers", async () => {
    const { world, tab, id, count } = worldWith({ status: "stopped" });

    const started = await tab.lifecycle.recovery.recover(id, "start");
    const operation = begun(started);
    await world.clock.advance(0);

    expect(started.status).toBe(202);
    expect(count("start")).toBe(1);
    expect(count("stop")).toBe(0);
    expect(await stateOf(tab, id)).toMatchObject({
      health: "recovering",
      recovery_kind: "start",
    });

    world.connector.finishStart(id);
    const end = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(operation),
    );

    expect(end).toEqual({ ok: true, status: 200, body: { outcome: "done" } });
    expect(stepsOf(operation)).toEqual(["running", "done"]);
    expect(await stateOf(tab, id)).toMatchObject({
      health: "healthy",
      is_host_offline: false,
    });
  });

  it("restarts a machine whose workspace does not answer, waiting for the stop", async () => {
    const { world, tab, id, count } = worldWith();
    tab.reach.states.set(id, "NOT_ANSWERING");

    const operation = begun(
      await tab.lifecycle.recovery.recover(id, "restart"),
    );
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS * 3);

    expect(count("stop")).toBe(1);
    expect(count("start")).toBe(0);
    expect(await stateOf(tab, id)).toMatchObject({
      health: "recovering",
      recovery_kind: "restart",
      is_host_offline: true,
    });

    world.connector.finishStop(id);
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS);
    world.connector.finishStart(id);
    tab.reach.states.delete(id);
    const end = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(operation),
    );

    expect(end).toMatchObject({ body: { outcome: "done" } });
    expect(count("start")).toBe(1);
  });

  it("is found by a page that did not start it", async () => {
    const { tab, id } = worldWith({ status: "stopped" });
    const operation = begun(await tab.lifecycle.recovery.recover(id, "start"));

    const found = tab.lifecycle.recovery.recoveryUnderWay(id);

    expect(found.id).toBe(operation.id);
    expect(stepsOf(found)).toEqual(["running"]);
  });

  it("is found while it is still stopping the machine, when the connector's reading names no start to follow", async () => {
    const { world, tab, id } = worldWith();
    const operation = begun(
      await tab.lifecycle.recovery.recover(id, "restart"),
    );

    const found = tab.lifecycle.recovery.recoveryUnderWay(id);
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS * 2);

    // A recovery made afresh from a machine that is stopping would have
    // ended by now, as one there is nothing to follow of.
    expect(stepsOf(found)).toEqual(["running"]);

    world.connector.finishStop(id);
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS);
    world.connector.finishStart(id);
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS);

    expect(await operationEnd(found)).toEqual(await operationEnd(operation));
    expect(await operationEnd(found)).toMatchObject({
      body: { outcome: "done" },
    });
  });

  it("follows a start another client asked for, until the workspace answers", async () => {
    const { world, tab, id, count } = worldWith({ status: "starting" });

    const found = tab.lifecycle.recovery.recoveryUnderWay(id);
    await world.clock.advance(MACHINE_POLL_INTERVAL_MS * 2);
    expect(stepsOf(found)).toEqual(["running"]);

    world.connector.finishStart(id);
    const end = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(found),
    );

    expect(end).toMatchObject({ ok: true, body: { outcome: "done" } });
    expect(tab.reach.asked).toEqual([id]);
    // It asked the connector for nothing but the machine's state.
    expect(count("start")).toBe(0);
  });

  it("has none to follow for a machine nothing is bringing up", async () => {
    const { tab, id } = worldWith({ status: "stopped" });

    const found = tab.lifecycle.recovery.recoveryUnderWay(id);

    expect(await operationEnd(found)).toEqual({
      ok: true,
      status: 200,
      body: {
        outcome: "declined",
        reason: "No recovery is running on this workspace.",
      },
    });
    expect(stepsOf(found)).toEqual(["running", "declined"]);
  });

  it("is refused when the connector will not begin it", async () => {
    const { world, tab, id, machine } = worldWith({ status: "stopped" });
    world.connector.answerNext(
      `POST /workspaces/${machine.host_db_id}/start`,
      409,
      {
        detail: {
          code: "workspace_under_maintenance",
          message:
            "This workspace is undergoing maintenance and will be back shortly.",
        },
      },
    );

    expect(
      refusalOf(await tab.lifecycle.recovery.recover(id, "start")),
    ).toMatchObject({
      status: 409,
      body: {
        error:
          "This workspace is undergoing maintenance and will be back shortly.",
        code: "workspace_under_maintenance",
      },
    });
    expect(await stateOf(tab, id)).toMatchObject({ health: "healthy" });
  });

  it("that failed is what the state says, with why, until one succeeds", async () => {
    const { world, tab, id } = worldWith({ status: "stopped" });
    const failing = begun(await tab.lifecycle.recovery.recover(id, "start"));
    world.connector.failStart(id, "No box in the region has room for it.");
    const failed = await after(
      world.clock,
      MACHINE_POLL_INTERVAL_MS,
      operationEnd(failing),
    );

    expect(failed).toMatchObject({
      ok: true,
      body: {
        outcome: "failed",
        error: "No box in the region has room for it.",
      },
    });
    expect(await stateOf(tab, id)).toMatchObject({
      health: "recovery_failed",
      health_error: "No box in the region has room for it.",
      recovery_kind: "start",
      is_host_offline: true,
    });

    const again = begun(await tab.lifecycle.recovery.recover(id, "start"));
    world.connector.finishStart(id);
    await after(world.clock, MACHINE_POLL_INTERVAL_MS, operationEnd(again));

    expect(await stateOf(tab, id)).toMatchObject({
      health: "healthy",
      health_error: "",
      recovery_kind: null,
    });
  });
});
