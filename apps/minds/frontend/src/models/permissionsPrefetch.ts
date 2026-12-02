// Warms a machine's state before its Permissions pane is opened.
//
// The pane reads on its first mount, so the read started when the panel
// opened and "Loading permissions..." was however long that read took.
// Pointing at the key that opens the pane starts it instead, so the click
// usually lands on an answer that is already here. For a remote machine the
// read is a round trip to that machine (it is answered by asking the machine
// itself what it holds), so the head start is worth more than it used to be.
//
// Deliberately NOT warmed on entering a machine, for the same reason: a
// machine is entered far more often than its permissions are read, and every
// read costs that machine a command.

import type { PlatformAdapter } from "../platform/adapter";
import type { ClientResult } from "../platform/result";
import { readMachineState } from "./machineState";
import type { MachineState } from "./machineState";

/**
 * How long a warm may answer for. The gap it covers is pointing at the key and
 * clicking it, so this only has to outlive a hand; past that the pane is better
 * off reading for itself, since what it shows (a grant, a pending request)
 * changes underneath.
 */
const WARM_TTL_MS = 15_000;

/** One machine's warm: a window shows one panel, so a second warm replaces it. */
let warmed: { agentId: string; startedAt: number; pending: Promise<ClientResult<MachineState>> } | null = null;

/** Start reading `agentId`'s machine unless a live warm already covers it. */
export function warmPermissionsOverview(agentId: string, platform: PlatformAdapter): void {
  if (warmed !== null && warmed.agentId === agentId && !isExpired(warmed.startedAt)) return;
  warmed = {
    agentId,
    startedAt: Date.now(),
    // A warm has no surface of its own: a failure is carried in the result and
    // reported by the pane that spends it, exactly as its own read would be.
    pending: readMachineState(platform.machine, agentId),
  };
}

/** The warm for `agentId`, or null when there is none live for it. */
export function readWarmedPermissionsOverview(agentId: string): Promise<ClientResult<MachineState>> | null {
  if (warmed === null || warmed.agentId !== agentId || isExpired(warmed.startedAt)) return null;
  return warmed.pending;
}

/** Drop the warm: its answer is spent, or something changed it. */
export function forgetWarmedPermissionsOverview(): void {
  warmed = null;
}

function isExpired(startedAt: number): boolean {
  return Date.now() - startedAt > WARM_TTL_MS;
}
