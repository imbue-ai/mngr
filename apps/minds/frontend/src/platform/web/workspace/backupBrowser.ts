// A workspace's backups on the web: the workspace lists them and builds a
// download itself, over its own routes. The download is fetched by a frame of
// the page at the workspace's address, which carries the workspace's session
// there, so the browser saves the file as it arrives.

import {
  BACKUP_WORKSPACE_UNREACHED_CODE,
  startBackupExport,
} from "../../workspace/backups";
import { listBackupsThroughRoutes } from "../../workspace/backupBrowser";
import type {
  BackupDownload,
  WorkspaceBackupBrowser,
} from "../../workspace/backupBrowser";
import { TextResponseBody } from "../../result";
import type { RequestResult } from "../../result";
import { MANAGED_FROM_DESKTOP_CODE } from "../../workspace/refusals";
import type { WorkspaceRoutes } from "../../workspace/routes";
import type { WorkspaceReach } from "./reach";
import { needsDesktopUpdate } from "./routeOnly";
import type { RouteOnly } from "./routeOnly";

export const BACKUPS_LISTED_AFTER_UPDATE_SENTENCE =
  "This workspace is on a version from before it listed its backups. Update it from the Imbue Studio desktop app to see them here.";
export const PREVIOUS_STORAGE_DOWNLOAD_SENTENCE =
  "A backup at a workspace's previous storage is downloaded from the Imbue Studio desktop app.";

const PREVIOUS_STORAGE_DOWNLOAD: BackupDownload = {
  kind: "FAILED",
  failure: {
    ok: false,
    status: 409,
    body: {
      error: PREVIOUS_STORAGE_DOWNLOAD_SENTENCE,
      code: MANAGED_FROM_DESKTOP_CODE,
    },
  },
};

export interface WebBackupBrowserDeps {
  readonly routes: WorkspaceRoutes;
  readonly routeOnly: RouteOnly;
  readonly reach: Pick<WorkspaceReach, "ensureOwner">;
  /** Whether the workspace's backups may go to storage of the user's own
   * only once its account has a master password: its record is one whose
   * encrypted part the account, having none, seals under a key Imbue Cloud
   * can derive. */
  readonly isMasterPasswordNeededForOwnStorage: (
    workspaceId: string,
  ) => Promise<boolean>;
}

/** A listing with what this client knows of the workspace's record beside
 * it, as the desktop's backend answers both in one. */
async function withOwnStorageRule(
  deps: WebBackupBrowserDeps,
  workspaceId: string,
  listed: RequestResult,
): Promise<RequestResult> {
  const body: unknown = listed.body;
  if (
    !listed.ok ||
    body === null ||
    typeof body !== "object" ||
    body instanceof TextResponseBody
  )
    return listed;
  return {
    ...listed,
    body: {
      ...body,
      is_master_password_needed_for_own_storage:
        await deps.isMasterPasswordNeededForOwnStorage(workspaceId),
    },
  };
}

export function createWebBackupBrowser(
  deps: WebBackupBrowserDeps,
): WorkspaceBackupBrowser {
  const { routes, routeOnly, reach } = deps;
  return {
    list: (workspaceId, query) =>
      routeOnly(workspaceId, "backups.snapshots.read", {
        route: async () =>
          withOwnStorageRule(
            deps,
            workspaceId,
            await listBackupsThroughRoutes(routes, workspaceId, query),
          ),
        olderTemplate: () =>
          needsDesktopUpdate(BACKUPS_LISTED_AFTER_UPDATE_SENTENCE),
      }),
    download: async (workspaceId, snapshotId, repositoryId) => {
      if (repositoryId !== null) return PREVIOUS_STORAGE_DOWNLOAD;
      const reserved = await routeOnly(workspaceId, "backups.export.start", {
        route: () => startBackupExport(routes, workspaceId, snapshotId),
      });
      if (!reserved.ok) return { kind: "FAILED", failure: reserved };
      const owner = await reach.ensureOwner(workspaceId);
      if (!owner.isOwner)
        return {
          kind: "FAILED",
          failure: {
            ok: false,
            status: 502,
            body: {
              error: "Could not reach this workspace to download its backup.",
              detail: owner.detail,
              code: BACKUP_WORKSPACE_UNREACHED_CODE,
            },
            answeredBy: "upstream",
          },
        };
      return {
        kind: "FRAME",
        url: `${owner.shellOrigin}${reserved.body.path}`,
      };
    },
  };
}
