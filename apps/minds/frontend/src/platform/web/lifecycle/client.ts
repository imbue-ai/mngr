// The web's lifecycle client: creating a workspace and running its machine
// through the connector alone, from the tab.

import type { RecoveryKind } from "../../../models/health";
import type { LifecycleClient } from "../../lifecycle/client";
import { createLifecycleContext } from "./context";
import type { WebLifecycleDeps } from "./context";
import { createWebCreation } from "./creation";
import type { WebCreation } from "./creation";
import { createWebRecovery } from "./recovery";
import { createMachineRuns, createWebWorkspaces } from "./workspaces";

export interface WebLifecycleClient extends LifecycleClient {
  readonly creation: WebCreation;
  /** Which of the two ways of bringing a machine up this tab is running on
   * a workspace now, or null when it runs neither: its workspace does not
   * answer until it has booted, and nothing is wrong with it. */
  bringingUp(workspaceId: string): RecoveryKind | null;
}

export function createWebLifecycleClient(
  deps: WebLifecycleDeps,
): WebLifecycleClient {
  const context = createLifecycleContext(deps);
  const runs = createMachineRuns(context);
  return {
    creation: createWebCreation(context),
    recovery: createWebRecovery(context, runs),
    workspaces: createWebWorkspaces(context, runs),
    bringingUp(workspaceId) {
      if (context.underWay(workspaceId, "restart") !== null) return "restart";
      return context.underWay(workspaceId, "start") !== null ? "start" : null;
    },
  };
}
