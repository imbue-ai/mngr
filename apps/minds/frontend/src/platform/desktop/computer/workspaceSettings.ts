import type { ComputerWorkspaceSettings } from "../../computer/workspaceSettings";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopWorkspaceSettings(
  transport: DesktopTransport,
): ComputerWorkspaceSettings {
  return {
    linkAccount: (workspaceId, accountId) =>
      transport.json(`/api/v1/workspaces/${segment(workspaceId)}`, {
        method: "PATCH",
        headers: JSON_HEADERS,
        body: JSON.stringify({ account_id: accountId }),
      }),
  };
}
