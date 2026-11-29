// The account's machines at the connector: the calls the web's lifecycle
// client makes beside the ones every platform does.

import type { components } from "../../../generated/connector";
import { connectorResult, createConnectorApi } from "../../connector/api";
import { createMachines, machineOf } from "../../connector/machines";
import type { ConnectorMachines, Machine } from "../../connector/machines";
import type { ClientResult, Fetcher } from "../../result";

export type ClaimRequest = components["schemas"]["ClaimHostRequest"];
export type ClaimedMachine = components["schemas"]["ClaimHostResponse"];
export type ResizeRequest = components["schemas"]["ResizeMachineRequest"];
export type AccountInfo = components["schemas"]["AccountInfoWithTunnelFields"];

/** What a stop or a start answers: the machine's status after the request. */
export interface MachineTransition {
  readonly status: string;
}

export interface MachineRoutes extends ConnectorMachines {
  /** The machine a workspace runs on, or null when the account holds none
   * for it. */
  find(workspaceId: string): Promise<ClientResult<Machine | null>>;
  get(machineId: string): Promise<ClientResult<Machine>>;
  claim(request: ClaimRequest): Promise<ClientResult<ClaimedMachine>>;
  stop(machineId: string): Promise<ClientResult<MachineTransition>>;
  start(machineId: string): Promise<ClientResult<MachineTransition>>;
  resize(
    machineId: string,
    request: ResizeRequest,
  ): Promise<ClientResult<unknown>>;
  release(machineId: string): Promise<ClientResult<unknown>>;
  account(): Promise<ClientResult<AccountInfo>>;
}

/** The connector's machine routes over `fetcher`, which reaches the connector
 * as the signed-in account. */
export function createMachineRoutes(fetcher: Fetcher): MachineRoutes {
  const api = createConnectorApi(fetcher);
  const shared = createMachines(api);
  const byMachine = (machineId: string) => ({
    params: { path: { host_db_id: machineId } },
  });

  return {
    ...shared,
    async find(workspaceId) {
      const listed = await shared.list();
      if (!listed.ok) return listed;
      return { ...listed, body: machineOf(listed.body, workspaceId) };
    },
    get: (machineId) =>
      connectorResult<Machine>(
        api.GET("/workspaces/{host_db_id}", byMachine(machineId)),
      ),
    claim: (request) =>
      connectorResult<ClaimedMachine>(
        api.POST("/hosts/claim", { body: request }),
      ),
    stop: (machineId) =>
      connectorResult<MachineTransition>(
        api.POST("/workspaces/{host_db_id}/stop", byMachine(machineId)),
      ),
    start: (machineId) =>
      connectorResult<MachineTransition>(
        api.POST("/workspaces/{host_db_id}/start", byMachine(machineId)),
      ),
    resize: (machineId, request) =>
      connectorResult<unknown>(
        api.POST("/machines/{host_db_id}/resize", {
          ...byMachine(machineId),
          body: request,
        }),
      ),
    release: (machineId) =>
      connectorResult<unknown>(
        api.POST("/hosts/{host_db_id}/release", byMachine(machineId)),
      ),
    account: () => connectorResult<AccountInfo>(api.GET("/account")),
  };
}
