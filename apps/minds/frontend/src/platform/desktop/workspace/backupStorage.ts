// Supplying a workspace's Imbue Cloud backup storage on the desktop: the
// shared method, run under the account the workspace is in. Room is freed
// around the backups the local backend is downloading, which only it knows.

import type { UiBackupExportsInFlight } from "../../../generated/ui";
import type { ConnectorClient } from "../../connector/client";
import type { ClientResult } from "../../result";
import { oneSupplyAtATime, supplyBackupStorage } from "../../workspace/backups";
import type { SupplyBackupStorage } from "../../workspace/backups";
import type { WorkspaceRoutes } from "../../workspace/routes";
import type { WorkspaceSettings } from "../../workspace/settingsOptions";
import type { DesktopTransport } from "../transport";

export interface DesktopBackupStorageDeps {
  readonly routes: WorkspaceRoutes;
  /** Names the account a workspace is under. */
  readonly settings: WorkspaceSettings;
  /** The connector for an account, or null for the device's own. */
  readonly connector: (accountId: string) => ConnectorClient | null;
}

const EXPORTS_IN_FLIGHT_PATH = "/ui/api/backups/exports-in-flight";

/** The workspaces whose backup the local backend is downloading. An answer
 * that names none readably is a failure, so that no room is freed blind. */
async function exportsInFlight(
  transport: DesktopTransport,
): Promise<ClientResult<readonly string[]>> {
  const result = await transport.json(EXPORTS_IN_FLIGHT_PATH);
  if (!result.ok) return result;
  const ids: unknown = (result.body as Partial<UiBackupExportsInFlight> | null)
    ?.workspace_ids;
  if (Array.isArray(ids) && ids.every((id) => typeof id === "string"))
    return { ok: true, status: result.status, body: ids as string[] };
  return {
    ok: false,
    status: 502,
    body: {
      error: "Could not tell which backups this computer is downloading.",
    },
    answeredBy: "backend",
  };
}

export function createDesktopBackupStorageSupply(
  transport: DesktopTransport,
  deps: DesktopBackupStorageDeps,
): SupplyBackupStorage {
  return oneSupplyAtATime(async (workspaceId) => {
    const options = await deps.settings.options(workspaceId);
    if (!options.ok) return { outcome: "REQUEST_FAILED", failure: options };
    const account = options.body.current_account;
    const connector = account === null ? null : deps.connector(account.user_id);
    return supplyBackupStorage(
      {
        routes: deps.routes,
        repositories: connector?.backupRepositories ?? null,
        backupsBeingRead: () => exportsInFlight(transport),
      },
      workspaceId,
    );
  });
}
