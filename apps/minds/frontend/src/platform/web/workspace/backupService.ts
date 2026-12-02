// A workspace's backup service on the web: turning backups on and off, moving
// where they go, and the checking of the backup service, each the shared
// method against the workspace's own routes. A workspace sets its backups up
// itself, so a change that is done is one the workspace took, and how its
// setup stands is what its backup state says. What a person types of storage
// of their own goes from the tab to the workspace, and never to the
// connector. Updating the backup software is a command of the desktop's
// backend.

import type { Operation } from "../../lifecycle/operation";
import type { ClientResult } from "../../result";
import type {
  BackupChangeEnd,
  BackupChangeStep,
  WorkspaceBackupService,
} from "../../workspace/backupService";
import {
  changeBackupStorage,
  startBackupRun,
  turnBackupsOff,
  writeBackupSettings,
  writeBackupVerification,
} from "../../workspace/backups";
import type { SupplyBackupStorage } from "../../workspace/backups";
import type { WorkspaceRoutes } from "../../workspace/routes";
import { endedOperation } from "../lifecycle/runningOperation";
import { managedFromDesktop } from "./routeOnly";
import type { RouteOnly } from "./routeOnly";

type BackupChange = Operation<BackupChangeStep, BackupChangeEnd>;

const SOFTWARE_UPDATE_SENTENCE =
  "A workspace's backup software is updated from the Imbue Studio desktop app.";

export interface WebBackupServiceDeps {
  readonly routes: WorkspaceRoutes;
  readonly routeOnly: RouteOnly;
  /** Supplies a workspace's Imbue Cloud storage, under the signed-in account. */
  readonly supplyStorage: SupplyBackupStorage;
  /** Told of each workspace whose backups were just changed, so that what
   * is shown of them is read again. */
  readonly onChanged: (workspaceId: string) => void;
}

/** A change the workspace took or declined at once: over by the time it was
 * asked for. A request the change needed that was refused, or that nothing
 * answered, is the refusal to begin it. */
function endedChange(
  workspaceId: string,
  end: ClientResult<BackupChangeEnd>,
): ClientResult<BackupChange> {
  if (!end.ok) return end;
  return {
    ok: true,
    status: 200,
    body: endedOperation(
      workspaceId,
      end.body.outcome === "done" ? "done" : "failed",
      end,
    ),
  };
}

export function createWebBackupService(
  deps: WebBackupServiceDeps,
): WorkspaceBackupService {
  const { routes, routeOnly } = deps;

  const changed = async (
    workspaceId: string,
    change: Promise<ClientResult<BackupChangeEnd>>,
  ): Promise<ClientResult<BackupChange>> => {
    const end = await change;
    deps.onChanged(workspaceId);
    return endedChange(workspaceId, end);
  };

  return {
    configure: (workspaceId, choice) =>
      routeOnly(workspaceId, "backups.destination.write", {
        route: () =>
          changed(
            workspaceId,
            changeBackupStorage(
              routes,
              deps.supplyStorage,
              workspaceId,
              choice,
            ),
          ),
      }),
    disable: (workspaceId) =>
      routeOnly(workspaceId, "backups.destination.write", {
        route: () => changed(workspaceId, turnBackupsOff(routes, workspaceId)),
      }),
    update: () => Promise.resolve(managedFromDesktop(SOFTWARE_UPDATE_SENTENCE)),
    cancelUpdate: () =>
      Promise.resolve(managedFromDesktop(SOFTWARE_UPDATE_SENTENCE)),
    setVerification: (workspaceId, change) =>
      routeOnly(workspaceId, "backups.verification.write", {
        route: async () => {
          const written = await writeBackupVerification(
            routes,
            workspaceId,
            change.enabled,
          );
          deps.onChanged(workspaceId);
          return written;
        },
      }),
    startRun: (workspaceId) =>
      routeOnly(workspaceId, "backups.run.start", {
        route: async () => {
          const started = await startBackupRun(routes, workspaceId);
          deps.onChanged(workspaceId);
          return started;
        },
      }),
    setInterval: (workspaceId, intervalSeconds) =>
      routeOnly(workspaceId, "backups.settings.write", {
        route: async () => {
          const written = await writeBackupSettings(routes, workspaceId, {
            interval_seconds: intervalSeconds,
          });
          deps.onChanged(workspaceId);
          return written;
        },
      }),
  };
}
