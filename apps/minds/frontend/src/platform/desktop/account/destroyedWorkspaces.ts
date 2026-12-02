import type { AccountDestroyedWorkspaces } from "../../account/destroyedWorkspaces";
import { lifecycleGet, lifecyclePost } from "../lifecycleRequests";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopDestroyedWorkspaces(
  transport: DesktopTransport,
): AccountDestroyedWorkspaces {
  return {
    list: () => lifecycleGet(transport, "/ui/api/destroyed-workspaces"),
    deleteBackup: (workspaceId) =>
      lifecyclePost(
        transport,
        `/ui/api/destroyed-workspaces/${segment(workspaceId)}/delete-backup`,
        {},
      ),
  };
}
