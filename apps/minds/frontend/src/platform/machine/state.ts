import type { ClientResult } from "../result";
import type { MachineCatalog, MachineSnapshot } from "./operations";
import { readAnswer } from "./sender";
import type { OperationSender } from "./sender";
import { isMachineCatalog, isMachineSnapshot } from "./shapes";

/** What a workspace's machine holds, and what its latchkey supports. */
export interface MachineState {
  /** The stored accounts, the grants and the routes, as they stand. */
  snapshot(workspaceId: string): Promise<ClientResult<MachineSnapshot>>;
  /** Every service the machine can connect, and how. It changes only when
   * the snapshot's `catalog_version` does. */
  catalog(workspaceId: string): Promise<ClientResult<MachineCatalog>>;
}

export function createMachineState(sender: OperationSender): MachineState {
  return {
    snapshot: async (workspaceId) =>
      readAnswer(await sender.read(workspaceId, "snapshot"), isMachineSnapshot),
    catalog: async (workspaceId) =>
      readAnswer(await sender.read(workspaceId, "catalog"), isMachineCatalog),
  };
}
