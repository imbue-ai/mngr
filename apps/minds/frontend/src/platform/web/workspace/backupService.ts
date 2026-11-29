// A workspace's backup service on the web: turning Imbue Cloud backups on
// and off, and the checking of the backup service, each the shared method
// against the workspace's own routes. A workspace sets its backups up itself,
// so a change that is done is one the workspace took, and how its setup
// stands is what its backup state says.
//
// Where backups go is not chosen on the web (`hasBackupDestinationChoice`):
// its form offers Imbue Cloud or nothing, which would move a workspace that
// backs up to storage of the user's own. So the web refuses to name Imbue
// Cloud for such a workspace, or to turn its backups off, and updating the
// backup software is a command of the desktop's backend.

import type { Operation } from "../../lifecycle/operation";
import type { ClientResult } from "../../result";
import type {
  BackupChangeEnd,
  BackupChangeStep,
  WorkspaceBackupService,
} from "../../workspace/backupService";
import {
  readBackupState,
  turnBackupsOff,
  turnBackupsOn,
  writeBackupVerification,
} from "../../workspace/backups";
import type { SupplyBackupStorage } from "../../workspace/backups";
import { newerWorkspaceFailure } from "../../workspace/refusals";
import type { WorkspaceRoutes } from "../../workspace/routes";
import { endedOperation } from "../lifecycle/runningOperation";
import { managedFromDesktop } from "./routeOnly";
import type { RouteOnly } from "./routeOnly";

type BackupChange = Operation<BackupChangeStep, BackupChangeEnd>;

const IMBUE_CLOUD_BACKUP_PROVIDER = "IMBUE_CLOUD";

export const OWN_STORAGE_SETUP_SENTENCE =
  "Backups to storage of your own are set up from the Imbue Studio desktop app.";
export const OWN_STORAGE_KEPT_SENTENCE =
  "This workspace backs up to storage of your own, so its backups are managed from the Imbue Studio desktop app.";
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

/** How a change ends for a workspace that did not say where its backups go. */
function notReached(
  turned: "on" | "off",
  detail: string,
): ClientResult<BackupChangeEnd> {
  return {
    ok: true,
    status: 200,
    body: {
      outcome: "failed",
      error: `Could not reach this workspace to turn its backups ${turned}: ${detail}`,
      reason: null,
    },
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

  /** Turn backups on, for a workspace that does not back up to storage of
   * the user's own. Where its backups go is asked of the workspace afresh:
   * a move away from storage the user chose is not made on a guess. */
  const turnOnUnlessOwnStorage = async (
    workspaceId: string,
  ): Promise<ClientResult<BackupChangeEnd>> => {
    const read = await readBackupState(routes, workspaceId);
    if (read.reach === "NEWER_WORKSPACE")
      return newerWorkspaceFailure(routes.gettingCurrent);
    if (read.reach !== "SERVED") return notReached("on", read.detail);
    if (read.state.destination === "OWN_STORAGE")
      return managedFromDesktop(OWN_STORAGE_KEPT_SENTENCE);
    return turnBackupsOn(routes, deps.supplyStorage, workspaceId);
  };

  /** Turn backups off, for a workspace that does not back up to storage of
   * the user's own: the web could not name that storage again. Where its
   * backups go is asked of the workspace afresh, as for turning them on: a
   * workspace that did not say is one whose storage may be the user's own,
   * and once its backups were off the web would turn them on at Imbue Cloud. */
  const turnOffUnlessOwnStorage = async (
    workspaceId: string,
  ): Promise<ClientResult<BackupChangeEnd>> => {
    const read = await readBackupState(routes, workspaceId);
    if (read.reach === "NEWER_WORKSPACE")
      return newerWorkspaceFailure(routes.gettingCurrent);
    if (read.reach !== "SERVED") return notReached("off", read.detail);
    if (read.state.destination === "OWN_STORAGE")
      return managedFromDesktop(OWN_STORAGE_KEPT_SENTENCE);
    return turnBackupsOff(routes, workspaceId);
  };

  return {
    configure: (workspaceId, choice) =>
      choice.backup_provider !== IMBUE_CLOUD_BACKUP_PROVIDER
        ? Promise.resolve(managedFromDesktop(OWN_STORAGE_SETUP_SENTENCE))
        : routeOnly(workspaceId, "backups.destination.write", {
            route: () =>
              changed(workspaceId, turnOnUnlessOwnStorage(workspaceId)),
          }),
    disable: (workspaceId) =>
      routeOnly(workspaceId, "backups.destination.write", {
        route: () => changed(workspaceId, turnOffUnlessOwnStorage(workspaceId)),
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
  };
}
