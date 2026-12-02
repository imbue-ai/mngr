import type { ComputerHelp } from "../../computer/help";
import { JSON_HEADERS } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopHelp(transport: DesktopTransport): ComputerHelp {
  return {
    assist: (workspaceId, description) =>
      transport.request("/help/assist", {
        credentials: "same-origin",
        method: "POST",
        headers: JSON_HEADERS,
        body: JSON.stringify({
          description,
          workspace_agent_id: workspaceId,
        }),
      }),
    report: (report) =>
      transport.request("/help/report", {
        credentials: "same-origin",
        method: "POST",
        headers: JSON_HEADERS,
        body: JSON.stringify(report),
      }),
  };
}
