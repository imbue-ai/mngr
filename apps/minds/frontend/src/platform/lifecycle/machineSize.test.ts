// What the settings page is answered about a machine the connector holds.
// Which sizes a machine may be given is the connector's to work out
// (machines_test.py holds those cases); these are how its answer is read.

import { describe, expect, it } from "vitest";
import type {
  ConnectorMachines,
  Machine,
  MachineSizeOptions,
} from "../connector/machines";
import {
  listedMachine,
  machineSizeOptions,
} from "../connector/machines.testing";
import type { ClientResult } from "../result";
import { machineSizeOf, readMachineSize } from "./machineSize";

const UNANSWERED = { ok: false, status: 0, body: null } as const;

/** The connector's machine calls, answering what the test hands them and
 * keeping which machines were asked about. */
function connectorMachines(
  listed: ClientResult<readonly Machine[]>,
  sizeOptions: ClientResult<MachineSizeOptions> = UNANSWERED,
): ConnectorMachines & { readonly asked: string[] } {
  const asked: string[] = [];
  return {
    asked,
    list: async () => listed,
    sizeOptions: async (machineId) => {
      asked.push(machineId);
      return sizeOptions;
    },
  };
}

function answered<T>(body: T): ClientResult<T> {
  return { ok: true, status: 200, body };
}

describe("machineSizeOf", () => {
  it("shows the size and says the offer is still to be asked for", () => {
    expect(machineSizeOf(listedMachine(), false, null, false)).toMatchObject({
      is_available: true,
      cpu_count: null,
      memory_gb: 8,
      disk_gb: 28,
      target_memory_gb: null,
      target_disk_gb: null,
      is_restart_needed_to_apply: false,
      is_running: true,
      is_transitioning: false,
      is_resize_offer_pending: true,
      is_resizable: false,
    });
  });

  it("offers the size controls to the plan that has them, with what the connector says the machine may be given", () => {
    const size = machineSizeOf(
      listedMachine(),
      true,
      machineSizeOptions("ally"),
      false,
    );

    expect(size).toMatchObject({
      is_resizable: true,
      is_disk_resizable: true,
      memory_choices_gb: [8, 16, 24, 32, 40, 48, 56, 64, 72],
      is_memory_capped_by_plan: true,
      plan_memory_limit_gb: 80,
      other_machines_memory_gb: 8,
      max_disk_gb: 1372,
      plan_disk_limit_gb: 1400,
      other_machines_disk_gb: 28,
    });
    expect(size).not.toHaveProperty("is_resize_offer_pending");
  });

  it("shows the size read-only on any other plan, and when the connector did not say what it may be given", () => {
    for (const read of [
      machineSizeOptions("explorer"),
      machineSizeOptions("free"),
      machineSizeOptions("guest"),
      null,
    ]) {
      const size = machineSizeOf(listedMachine(), true, read, false);
      expect(size).toMatchObject({ is_available: true, is_resizable: false });
      expect(size).not.toHaveProperty("memory_choices_gb");
    }
  });

  it.each([
    ["running", false, true],
    ["stopped", false, false],
    ["stopping", true, false],
    ["starting", true, false],
    ["crashed", false, false],
    ["unknown", false, false],
  ])(
    "reads a %s machine as one a resize waits out (%s), and one a restart applies a size to now (%s)",
    (status, isTransitioning, isRunning) => {
      expect(
        machineSizeOf(listedMachine({ status }), false, null, false),
      ).toMatchObject({
        is_transitioning: isTransitioning,
        is_running: isRunning,
      });
    },
  );

  it("says a pending size waits for the machine's next start", () => {
    const size = machineSizeOf(
      listedMachine({ status: "stopping", target_memory_units: 16 }),
      false,
      null,
      true,
    );

    expect(size).toMatchObject({
      target_memory_gb: 16,
      is_restart_needed_to_apply: true,
      is_running: false,
      is_transitioning: true,
      is_restart_in_progress: true,
    });
  });
});

describe("readMachineSize", () => {
  it("reads the size from the account's machines, and asks nothing more until the offer is asked for", async () => {
    const machines = connectorMachines(answered([listedMachine()]));

    const size = await readMachineSize(
      machines,
      "agent-0123456789abcdef0123456789abcdef",
      false,
      false,
    );

    expect(size).toMatchObject({
      memory_gb: 8,
      disk_gb: 28,
      is_resize_offer_pending: true,
    });
    expect(machines.asked).toEqual([]);
  });

  it("asks the connector what the machine may be given, and finds the machine by its host id too", async () => {
    const machines = connectorMachines(
      answered([listedMachine()]),
      answered(machineSizeOptions("ally")),
    );

    const size = await readMachineSize(
      machines,
      "host-0123456789abcdef0123456789abcdef",
      true,
      false,
    );

    expect(machines.asked).toEqual(["5f0c7d5e-7c1e-4a52-9d0b-0d6e1b7f3a11"]);
    expect(size).toMatchObject({
      is_resizable: true,
      memory_choices_gb: [8, 16, 24, 32, 40, 48, 56, 64, 72],
      max_disk_gb: 1372,
    });
  });

  it("shows the size read-only when the connector does not say what the machine may be given", async () => {
    const machines = connectorMachines(answered([listedMachine()]), {
      ok: false,
      status: 502,
      body: { detail: "Bad gateway" },
      answeredBy: "upstream",
    });

    const size = await readMachineSize(
      machines,
      "agent-0123456789abcdef0123456789abcdef",
      true,
      false,
    );

    expect(size).toMatchObject({ is_available: true, is_resizable: false });
    expect(size).not.toHaveProperty("is_resize_offer_pending");
  });

  it("says the size could not be read when the machines could not be listed", async () => {
    expect(
      await readMachineSize(
        connectorMachines(UNANSWERED),
        "agent-1",
        true,
        false,
      ),
    ).toEqual({ is_available: false, is_read_failed: true });
  });

  it("says there is no size to show for a workspace the connector holds no machine for", async () => {
    const machines = connectorMachines(answered([listedMachine()]));

    expect(
      await readMachineSize(machines, "agent-elsewhere", true, false),
    ).toEqual({ is_available: false, is_read_failed: false });
    expect(machines.asked).toEqual([]);
  });
});
