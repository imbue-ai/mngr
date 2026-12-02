import type { UiClientPermissionWriteRequest } from "../../../generated/ui";
import type { ComputerClientPermissions } from "../../computer/clientPermissions";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";

function clientPermissionsPath(workspaceId: string): string {
  return `/ui/api/workspaces/${segment(workspaceId)}/client-permissions`;
}

export function createDesktopClientPermissions(
  transport: DesktopTransport,
): ComputerClientPermissions {
  return {
    get: (workspaceId) => transport.json(clientPermissionsPath(workspaceId)),
    put: (workspaceId, permission, decision) =>
      transport.json(
        `${clientPermissionsPath(workspaceId)}/${segment(permission)}`,
        {
          method: "PUT",
          headers: JSON_HEADERS,
          body: JSON.stringify({
            decision,
          } satisfies UiClientPermissionWriteRequest),
        },
      ),
  };
}
