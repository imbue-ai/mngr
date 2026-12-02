// The account's machines as the connector lists them, and what the connector
// says a machine may be resized to: what every platform asks of a machine.

import type { components } from "../../generated/connector";
import type { ClientResult } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";

/** A machine of the account as the connector lists it. */
export type Machine = components["schemas"]["WorkspaceInfo"];
/** What a machine may be resized to right now, and the plan's figures that
 * bound it. */
export type MachineSizeOptions = components["schemas"]["MachineSizeOptions"];

export const MACHINE_RUNNING = "running";
export const MACHINE_STOPPING = "stopping";
export const MACHINE_STOPPED = "stopped";
export const MACHINE_STARTING = "starting";
/** A machine its operator gave up on, which neither stops nor starts again. */
export const MACHINE_CRASHED = "crashed";

export interface ConnectorMachines {
  /** Every machine the account holds, stopped ones included. A machine that
   * was released is not among them. */
  list(): Promise<ClientResult<readonly Machine[]>>;
  sizeOptions(machineId: string): Promise<ClientResult<MachineSizeOptions>>;
}

/** The machine among `machines` that `workspaceId` runs on. A workspace is
 * named by its own id, and a caller that kept a machine's id still finds it. */
export function machineOf(
  machines: readonly Machine[],
  workspaceId: string,
): Machine | null {
  return (
    machines.find(
      (machine) =>
        machine.agent_id === workspaceId || machine.host_id === workspaceId,
    ) ?? null
  );
}

export function createMachines(api: ConnectorApi): ConnectorMachines {
  return {
    list: () => connectorResult<Machine[]>(api.GET("/workspaces")),
    sizeOptions: (machineId) =>
      connectorResult<MachineSizeOptions>(
        api.GET("/machines/{host_db_id}/size-options", {
          params: { path: { host_db_id: machineId } },
        }),
      ),
  };
}
