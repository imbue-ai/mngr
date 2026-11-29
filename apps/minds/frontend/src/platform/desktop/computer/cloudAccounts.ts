import type { ComputerCloudAccounts } from "../../computer/cloudAccounts";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";

function operationPath(operationId: string): string {
  return `/api/v1/desktop/cloud-accounts/operations/${segment(operationId)}`;
}

function connectionPath(instance: string): string {
  return `/api/v1/desktop/cloud-accounts/${segment(instance)}`;
}

export function createDesktopCloudAccounts(
  transport: DesktopTransport,
): ComputerCloudAccounts {
  return {
    operation: (operationId) =>
      transport.request(operationPath(operationId), {
        credentials: "same-origin",
      }),
    operationLogs: (operationId) =>
      transport.openEventSource(`${operationPath(operationId)}/logs`),
    localProfiles: (backend) =>
      transport.request(
        `/api/v1/desktop/cloud-accounts/local-profiles?backend=${encodeURIComponent(backend)}`,
        { credentials: "same-origin" },
      ),
    add: (body) =>
      transport.request("/api/v1/desktop/cloud-accounts", {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify(body),
      }),
    update: (instance, body) =>
      transport.request(connectionPath(instance), {
        method: "PUT",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify(body),
      }),
    recheck: (instance) =>
      transport.json(`${connectionPath(instance)}/recheck`, { method: "POST" }),
    remove: (instance) =>
      transport.json(connectionPath(instance), { method: "DELETE" }),
  };
}
