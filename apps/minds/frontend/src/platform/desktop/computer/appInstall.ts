import type { ComputerAppInstall } from "../../computer/appInstall";
import { JSON_HEADERS } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopAppInstall(
  transport: DesktopTransport,
): ComputerAppInstall {
  return {
    addToWorkspace: (workspaceAgentId, gitUrl, branch) =>
      transport.request("/ui/api/apps/install", {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify({
          workspace_agent_id: workspaceAgentId,
          git_url: gitUrl,
          branch,
        }),
      }),
  };
}
