import type { ConnectorClient } from "../../connector/client";
import type { LifecycleClient } from "../../lifecycle/client";
import type { DesktopTransport } from "../transport";
import { createDesktopCreation } from "./creation";
import { createDesktopRecovery } from "./recovery";
import { createDesktopWorkspaces } from "./workspaces";

/** `connector` answers the connector for an account, which says the size of
 * an Imbue Cloud machine. `onMachineRun` is told of each workspace whose
 * machine a start or a restart made through this client has just run. */
export function createDesktopLifecycleClient(
  transport: DesktopTransport,
  connector: (accountId: string) => ConnectorClient | null,
  onMachineRun: (workspaceId: string) => void,
): LifecycleClient {
  return {
    creation: createDesktopCreation(transport),
    recovery: createDesktopRecovery(transport),
    workspaces: createDesktopWorkspaces(transport, connector, onMachineRun),
  };
}
