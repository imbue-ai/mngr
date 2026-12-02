import type { ComputerFailedDestroys } from "../../computer/failedDestroys";
import { lifecycleDelete } from "../lifecycleRequests";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopFailedDestroys(
  transport: DesktopTransport,
): ComputerFailedDestroys {
  return {
    dismiss: (workspaceId) =>
      lifecycleDelete(
        transport,
        `/api/v1/workspaces/operations/destroy/${segment(workspaceId)}`,
      ),
  };
}
