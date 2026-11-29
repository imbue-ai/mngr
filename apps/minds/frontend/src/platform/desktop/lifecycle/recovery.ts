import type { LifecycleRecovery } from "../../lifecycle/recovery";
import { lifecycleGet, lifecyclePost } from "../lifecycleRequests";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";
import { restartOperation } from "./restartOperation";
import { startedOperation } from "./started";

export function createDesktopRecovery(
  transport: DesktopTransport,
): LifecycleRecovery {
  return {
    state: (workspaceAnyId) =>
      lifecycleGet(
        transport,
        `/ui/api/workspaces/${segment(workspaceAnyId)}/recovery-info`,
      ),
    recover: async (workspaceId, kind, options) =>
      startedOperation(
        await lifecyclePost(
          transport,
          `/api/v1/workspaces/${segment(workspaceId)}/restart`,
          // The body's fields keep their wire names: agents inside workspaces post them.
          { scope: "host", start_only: kind === "start" },
        ),
        () => restartOperation(transport, workspaceId, options?.schedule),
      ),
    recoveryUnderWay: (workspaceId, options) =>
      restartOperation(transport, workspaceId, options?.schedule),
  };
}
