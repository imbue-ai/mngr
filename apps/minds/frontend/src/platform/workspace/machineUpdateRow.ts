// The machine's part of a workspace's update row: what a page shows of the
// software the workspace's machine runs for its owner
// (specs/web-desktop-consolidation/phase_10_machine_update.md, section 4.9).
// No client starts that software's update or follows one: the workspace's
// own update asks the machine for it, so this is what the machine last said.

import type { DoorwayStatus } from "../machine/doorway";
import type { MachineUpdate } from "../machine/operations";

/** Each word the machine names a state by is kept as it came. One this build
 * does not know is never taken for one it knows: such an outcome is no update
 * that took, and such a reason is none that is known. */
export interface MachineUpdateRow {
  /** The version of the machine's software. */
  readonly installed_version: string;
  /** What the machine's updater is doing, in the machine's word (`IDLE`,
   * `INSTALLING`, ..., and `STALLED` for a run that stopped part-way). */
  readonly activity: string;
  /** How the machine's last update ended, in the machine's word (`UPDATED`,
   * `ROLLED_BACK`, `FAILED`); null for a machine that never ran one, while
   * one is under way, and for one that stalled. */
  readonly last_outcome: string | null;
  /** Why that update did not apply, in the machine's word (`NOT_NEWER`,
   * `VERSION_NOT_FOUND`, ...); null where the machine named none. */
  readonly last_reason: string | null;
  /** The end of what that update printed; "" for a machine that never ran one. */
  readonly last_log_tail: string;
}

/** Whether a doorway's status names the read of its machine's update. The
 * doorway of the user's own computer does not, nor does one from before
 * machines updated their own software. */
export function isMachineUpdateServed(status: DoorwayStatus): boolean {
  return status.operations.includes("update");
}

export function machineUpdateRowOf(update: MachineUpdate): MachineUpdateRow {
  return {
    installed_version: update.installed_version,
    activity: update.activity,
    last_outcome: update.last_run?.outcome ?? null,
    last_reason: update.last_run?.reason ?? null,
    last_log_tail: update.last_run?.log_tail ?? "",
  };
}
