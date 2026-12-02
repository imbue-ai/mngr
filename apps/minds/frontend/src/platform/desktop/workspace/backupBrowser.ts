// A workspace's backups on the desktop. A running workspace that lists its
// own backups is asked for them; any other is listed by the local backend,
// which runs restic on this computer with its copy of the workspace's
// credentials. A download is the backend's for every workspace.

import type { ComputerBackups } from "../../computer/backups";
import { listBackupsThroughRoutes } from "../../workspace/backupBrowser";
import type {
  BackupDownload,
  WorkspaceBackupBrowser,
} from "../../workspace/backupBrowser";
import type { WorkspaceRoutes } from "../../workspace/routes";

const NOT_ANSWERED: Extract<BackupDownload, { kind: "FAILED" }> = {
  kind: "FAILED",
  failure: { ok: false, status: 0, body: null, answeredBy: "nobody" },
};

export function createDesktopBackupBrowser(
  routes: WorkspaceRoutes,
  backups: ComputerBackups,
): WorkspaceBackupBrowser {
  return {
    // CLEANUP: the backend's listing of a running workspace's backups at the
    // destination in use goes, with this choice between the two, once every
    // supported workspace serves `backups.snapshots.read`. It stays for a
    // workspace that is not running.
    list: async (workspaceId, query) => {
      const way = await routes.pathFor(workspaceId, "backups.snapshots.read");
      if (way.path !== "ROUTE") return backups.list(workspaceId, query);
      const listed = await listBackupsThroughRoutes(routes, workspaceId, query);
      // A workspace that named the route and did not answer it has stopped
      // since: this computer can still read its repository.
      return listed.ok ? listed : backups.list(workspaceId, query);
    },
    download: async (workspaceId, snapshotId, repositoryId) => {
      let response: Response;
      try {
        response = await backups.export(workspaceId, snapshotId, repositoryId);
      } catch {
        return NOT_ANSWERED;
      }
      return response.ok
        ? { kind: "FILE", response }
        : {
            kind: "FAILED",
            failure: {
              ok: false,
              status: response.status,
              body: null,
              answeredBy: "backend",
            },
          };
    },
  };
}
