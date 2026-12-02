// The size of a machine the connector holds, as the settings page reads it.
// The same code on every platform: the connector lists the machine with its
// size, and says itself what the machine may be resized to, so nothing here
// knows which sizes there are or how a plan's quota is counted.

import {
  MACHINE_RUNNING,
  MACHINE_STARTING,
  MACHINE_STOPPING,
  machineOf,
} from "../connector/machines";
import type {
  ConnectorMachines,
  Machine,
  MachineSizeOptions,
} from "../connector/machines";
import type { JsonObject } from "../result";

/** The plans whose accounts are offered the size controls. The connector
 * holds every account to its quotas whatever its plan, so this decides only
 * who sees the controls. */
// CLEANUP: drop the gate (offer the controls to every plan) once Imbue Cloud
// machine resizing is opened up beyond the ally plan.
const RESIZE_PLAN_NAMES: ReadonlySet<string> = new Set(["ally"]);

/** The statuses under which the page holds a resize back: the connector
 * refuses one while a machine starts, and one made while it stops would race
 * the start that applies it. */
const TRANSITIONING_STATUSES: ReadonlySet<string> = new Set([
  MACHINE_STOPPING,
  MACHINE_STARTING,
]);

/** A machine's size as the settings page reads it. `options` is what the
 * connector says the machine may be resized to, when the page asked whether
 * it may change the size and that could be read; without it the size is shown
 * and not offered for changing. */
export function machineSizeOf(
  machine: Machine,
  isResizeOfferIncluded: boolean,
  options: MachineSizeOptions | null,
  isRestartInProgress: boolean,
): JsonObject {
  const targetMemoryUnits = machine.target_memory_units ?? null;
  const targetDiskGb = machine.target_disk_gb ?? null;
  // One unit of the connector's size is one GB of RAM.
  const size = {
    is_available: true,
    cpu_count: null,
    memory_gb: machine.memory_units,
    disk_gb: machine.disk_gb,
    target_memory_gb: targetMemoryUnits,
    target_disk_gb: targetDiskGb,
    is_restart_needed_to_apply:
      targetMemoryUnits !== null || targetDiskGb !== null,
    is_running: machine.status === MACHINE_RUNNING,
    is_transitioning: TRANSITIONING_STATUSES.has(machine.status),
    is_restart_in_progress: isRestartInProgress,
    is_resizable: false,
    is_disk_resizable: false,
  };
  if (!isResizeOfferIncluded) return { ...size, is_resize_offer_pending: true };
  if (options === null || !RESIZE_PLAN_NAMES.has(options.plan_name))
    return size;
  return {
    ...size,
    is_resizable: true,
    is_disk_resizable: true,
    memory_choices_gb: options.memory_units_choices,
    is_memory_capped_by_plan: options.is_memory_units_capped_by_plan,
    plan_memory_limit_gb: options.max_active_machine_units,
    other_machines_memory_gb: options.other_machines_active_units,
    max_disk_gb: options.max_disk_gb,
    plan_disk_limit_gb: options.max_total_machine_disk_gb,
    other_machines_disk_gb: options.other_machines_disk_gb,
  };
}

/** The size of the machine a workspace runs on, read from the connector as
 * the account that holds it; with `isResizeOfferIncluded`, also what the
 * account may change it to. `workspaceId` may be the machine's host id. */
export async function readMachineSize(
  machines: ConnectorMachines,
  workspaceId: string,
  isResizeOfferIncluded: boolean,
  isRestartInProgress: boolean,
): Promise<JsonObject> {
  const listed = await machines.list();
  // Every machine has a size, so a list that could not be read is a size
  // that could not be. A workspace the list names no machine for runs
  // somewhere the connector holds no machine, and has no size to show here.
  if (!listed.ok) return { is_available: false, is_read_failed: true };
  const machine = machineOf(listed.body, workspaceId);
  if (machine === null) return { is_available: false, is_read_failed: false };
  const options = isResizeOfferIncluded
    ? await machines.sizeOptions(machine.host_db_id)
    : null;
  return machineSizeOf(
    machine,
    isResizeOfferIncluded,
    options !== null && options.ok ? options.body : null,
    isRestartInProgress,
  );
}
