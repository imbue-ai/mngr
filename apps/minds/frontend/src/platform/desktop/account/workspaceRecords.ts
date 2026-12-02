import type { AccountWorkspaceRecords } from "../../account/workspaceRecords";
import { JSON_HEADERS } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopWorkspaceRecords(
  transport: DesktopTransport,
): AccountWorkspaceRecords {
  return {
    remove: (hostId) =>
      transport.json("/_chrome/workspaces/remove-record", {
        method: "POST",
        headers: JSON_HEADERS,
        body: JSON.stringify({ host_id: hostId }),
      }),
  };
}
