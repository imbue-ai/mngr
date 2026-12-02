import type {
  BackupsListingQuery,
  ComputerBackups,
} from "../../computer/backups";
import { lifecycleGet, lifecyclePost } from "../lifecycleRequests";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";

function backupsPath(workspaceId: string): string {
  return `/api/v1/workspaces/${segment(workspaceId)}/backups`;
}

function operationPath(workspaceId: string): string {
  return `/api/v1/workspaces/operations/backup/${segment(workspaceId)}`;
}

function listingQuery(query: BackupsListingQuery): string {
  return (
    `?limit=${query.limit}` +
    (query.offset === undefined ? "" : `&offset=${query.offset}`) +
    (query.includePrevious === true ? "&include_previous=1" : "")
  );
}

export function createDesktopBackups(
  transport: DesktopTransport,
): ComputerBackups {
  return {
    list: (workspaceId, query) =>
      lifecycleGet(
        transport,
        `${backupsPath(workspaceId)}${listingQuery(query)}`,
      ),
    check: (workspaceId) =>
      lifecycleGet(
        transport,
        `/api/v1/workspaces/${segment(workspaceId)}/backup-check`,
      ),
    restore: (workspaceId, snapshotId, request) =>
      lifecyclePost(
        transport,
        `${backupsPath(workspaceId)}/${segment(snapshotId)}/restore`,
        request,
      ),
    export: (workspaceId, snapshotId, repositoryId) =>
      transport.raw(
        `${backupsPath(workspaceId)}/${segment(snapshotId)}/export` +
          (repositoryId === null
            ? ""
            : `?repository=${encodeURIComponent(repositoryId)}`),
        { method: "POST", credentials: "same-origin" },
      ),
    operation: (workspaceId) =>
      lifecycleGet(transport, operationPath(workspaceId)),
    operationLogs: (workspaceId) =>
      transport.openEventSource(`${operationPath(workspaceId)}/logs`),
  };
}
