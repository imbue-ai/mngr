// What a workspace's pages in Settings show and offer, on the desktop: the
// local backend answers it whole, from its discovery, its stores and the
// workspace's record.

import type {
  WorkspaceSettings,
  WorkspaceSettingsOptions,
} from "../../workspace/settingsOptions";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopWorkspaceSettings(
  transport: DesktopTransport,
): WorkspaceSettings {
  return {
    options: async (workspaceId) => {
      const result = await transport.json(
        `/ui/api/workspaces/${segment(workspaceId)}/options`,
      );
      // The backend's model of this answer is `WorkspaceOptionsData`
      // (`ui_api_options.py`), which names every field this interface does.
      return result.ok
        ? { ...result, body: result.body as WorkspaceSettingsOptions }
        : result;
    },
  };
}
