// A machine the connector holds and what it says the machine may be resized
// to, for a test of what is read of a machine's size.

import type { Machine, MachineSizeOptions } from "./machines";

/** The id the connector's machine routes name the listed machine by. */
export const LISTED_MACHINE_ID = "5f0c7d5e-7c1e-4a52-9d0b-0d6e1b7f3a11";
/** The host id a workspace's record names that machine by. */
export const LISTED_MACHINE_HOST_ID = "host-0123456789abcdef0123456789abcdef";

/** A running machine of 8 units with a 28 GB disk, as the connector lists it. */
export function listedMachine(overrides: Partial<Machine> = {}): Machine {
  return {
    agent_id: "agent-0123456789abcdef0123456789abcdef",
    attributes: {},
    box_generation: 2,
    container_ssh_port: 2222,
    disk_gb: 28,
    host_db_id: LISTED_MACHINE_ID,
    host_id: LISTED_MACHINE_HOST_ID,
    host_name: "garden",
    leased_at: "2026-11-25T09:00:00+00:00",
    memory_units: 8,
    ssh_port: 22,
    ssh_user: "root",
    status: "running",
    vps_address: "203.0.113.7",
    ...overrides,
  };
}

/** What the connector says that machine may be resized to, on an account of
 * `planName` that may hold 80 units and 1400 GB of disk, with one other
 * running 8-unit machine and 28 GB of other disk counted. */
export function machineSizeOptions(planName: string): MachineSizeOptions {
  return {
    host_db_id: LISTED_MACHINE_ID,
    plan_name: planName,
    memory_units_choices: [8, 16, 24, 32, 40, 48, 56, 64, 72],
    is_memory_units_capped_by_plan: true,
    max_active_machine_units: 80,
    other_machines_active_units: 8,
    max_disk_gb: 1372,
    max_total_machine_disk_gb: 1400,
    other_machines_disk_gb: 28,
  };
}
