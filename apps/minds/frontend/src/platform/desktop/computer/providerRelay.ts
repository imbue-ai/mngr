import type { ComputerProviderRelay } from "../../computer/providerRelay";
import { JSON_HEADERS } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopProviderRelay(
  transport: DesktopTransport,
): ComputerProviderRelay {
  return {
    arm: (workspaceId, flowId, url) =>
      transport.request("/ui/api/provider-relay", {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify({
          workspace_id: workspaceId,
          flow_id: flowId,
          url,
        }),
      }),
    stop: (workspaceId, flowId) =>
      transport.request("/ui/api/provider-relay/stop", {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify({ workspace_id: workspaceId, flow_id: flowId }),
      }),
  };
}
