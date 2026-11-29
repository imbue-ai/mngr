// A workspace's backup service on the desktop. Turning backups on, moving
// where they go, turning them off and their verification are asked of a
// workspace that sets up its own backups through its routes, and run by the
// local backend for one on a template from before that. Updating the backup
// software is the backend's for every workspace.

import type { UiBackupVerificationWritten } from "../../../generated/ui";
import type { Operation, Schedule } from "../../lifecycle/operation";
import { TextResponseBody } from "../../result";
import type { ClientResult, RequestResult } from "../../result";
import type {
  BackupChangeEnd,
  BackupChangeStep,
  BackupStorageChoice,
  WorkspaceBackupService,
} from "../../workspace/backupService";
import {
  turnBackupsOff,
  turnBackupsOn,
  unreachedBackupChange,
  useOwnBackupStorage,
  writeBackupVerification,
} from "../../workspace/backups";
import type { SupplyBackupStorage } from "../../workspace/backups";
import { newerWorkspaceFailure } from "../../workspace/refusals";
import type { WorkspaceRoutes } from "../../workspace/routes";
import { startedOperation } from "../lifecycle/started";
import { endedOperation } from "../lifecycle/watchedOperation";
import { lifecyclePost } from "../lifecycleRequests";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";
import { backupOperation } from "./backupOperation";
import { routeOrOlderPath } from "./routeOrOlderPath";

type BackupChange = Operation<BackupChangeStep, BackupChangeEnd>;

export interface DesktopBackupServiceDeps {
  readonly routes: WorkspaceRoutes;
  /** Supplies a workspace's Imbue Cloud storage, under the account the
   * workspace is in. */
  readonly supplyStorage: SupplyBackupStorage;
  /** Told of each workspace whose backups were just changed through its
   * routes, or whose change was left to the backend because it was not
   * reached, so that what is shown of them is read again. */
  readonly onChanged: (workspaceId: string) => void;
}

function backupServicePath(workspaceId: string): string {
  return `/api/v1/workspaces/${segment(workspaceId)}/backup-service`;
}

function verificationWrittenPath(workspaceId: string): string {
  return `/ui/api/workspaces/${segment(workspaceId)}/backup-verification/written`;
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

/** The backend's refusal to run its own setup or turn-off in a workspace
 * that sets up its own backups (`_OWN_BACKUP_SETUP_CODE` in api_v1.py). */
function isOwnBackupSetupRefusal(
  sent: RequestResult,
): sent is Extract<RequestResult, { ok: false }> {
  return (
    !sent.ok &&
    sent.status === 409 &&
    sent.body !== null &&
    !(sent.body instanceof TextResponseBody) &&
    sent.body.code === "WORKSPACE_SETS_UP_ITS_OWN_BACKUPS"
  );
}

const INVALID_CHOICE: ClientResult<never> = {
  ok: false,
  status: 400,
  body: {
    error: "Pick a real backup provider (imbue_cloud or api_key)",
    code: "BACKUP_CHOICE_INVALID",
  },
};

export function createDesktopBackupService(
  transport: DesktopTransport,
  deps: DesktopBackupServiceDeps,
): WorkspaceBackupService {
  const { routes } = deps;

  /** The change the backend runs once it has accepted `sent`. */
  const backendChange = (
    sent: RequestResult,
    workspaceId: string,
    schedule: Schedule | undefined,
  ): ClientResult<BackupChange> =>
    startedOperation(sent, () =>
      backupOperation(transport, workspaceId, schedule),
    );

  /** A change asked of the workspace through its routes, after which what is
   * shown of its backups is read again. */
  const routeChange = async (
    workspaceId: string,
    change: Promise<ClientResult<BackupChangeEnd>>,
  ): Promise<ClientResult<BackupChange>> => {
    const end = await change;
    deps.onChanged(workspaceId);
    return endedChange(workspaceId, end);
  };

  const changeAt = (
    workspaceId: string,
    choice: BackupStorageChoice,
  ): Promise<ClientResult<BackupChangeEnd>> => {
    if (choice.backup_provider === "IMBUE_CLOUD")
      return turnBackupsOn(routes, deps.supplyStorage, workspaceId);
    if (choice.backup_provider === "API_KEY")
      return useOwnBackupStorage(routes, workspaceId, choice.api_key_env);
    return Promise.resolve(INVALID_CHOICE);
  };

  // CLEANUP: the `olderTemplate` of a change, with `backendChange`,
  // `isOwnBackupSetupRefusal` and `backupOperation.ts`, goes once
  // SECURITY_FLOOR_VERSION reaches the first template release whose
  // workspaces set up their own backups (the one that names
  // `backups.destination.write`).
  const changeByRouteOrBackend = (
    workspaceId: string,
    route: () => Promise<ClientResult<BackupChange>>,
    askBackend: () => Promise<RequestResult>,
    schedule: Schedule | undefined,
  ): Promise<ClientResult<BackupChange>> => {
    const byWhatTheWorkspaceServes = (
      olderTemplate: () => Promise<ClientResult<BackupChange>>,
    ): Promise<ClientResult<BackupChange>> =>
      routeOrOlderPath(routes, workspaceId, "backups.destination.write", {
        route,
        olderTemplate,
        newerWorkspace: () =>
          newerWorkspaceFailure<BackupChange>(routes.gettingCurrent),
        notReached: (failureDetail) =>
          unreachedBackupChange<BackupChange>(failureDetail),
      });
    return byWhatTheWorkspaceServes(async () => {
      const sent = await askBackend();
      if (!isOwnBackupSetupRefusal(sent))
        return backendChange(sent, workspaceId, schedule);
      // The status this window kept is from before the workspace took up its
      // own setup, which the backend has read since: the workspace is asked
      // again what it serves, and the backend's refusal stands only if it
      // still names no route.
      routes.forgetStatus(workspaceId);
      return byWhatTheWorkspaceServes(() => Promise.resolve(sent));
    });
  };

  return {
    configure: (workspaceId, choice, options) =>
      changeByRouteOrBackend(
        workspaceId,
        () => routeChange(workspaceId, changeAt(workspaceId, choice)),
        () =>
          lifecyclePost(
            transport,
            `${backupServicePath(workspaceId)}/configure`,
            choice,
          ),
        options?.schedule,
      ),
    disable: (workspaceId, options) =>
      changeByRouteOrBackend(
        workspaceId,
        () => routeChange(workspaceId, turnBackupsOff(routes, workspaceId)),
        () =>
          lifecyclePost(
            transport,
            `${backupServicePath(workspaceId)}/disable`,
            {},
          ),
        options?.schedule,
      ),
    update: (workspaceId, options) =>
      lifecyclePost(
        transport,
        `${backupServicePath(workspaceId)}/update`,
        options,
      ),
    cancelUpdate: (workspaceId) =>
      lifecyclePost(
        transport,
        `${backupServicePath(workspaceId)}/update/cancel`,
        {},
      ),
    setVerification: (workspaceId, change) => {
      // The backend keeps the flag, writes it by its own command, and queues
      // it for a workspace that is not running.
      const backendToggle = (): Promise<RequestResult> =>
        lifecyclePost(
          transport,
          `${backupServicePath(workspaceId)}/verification`,
          change,
        );
      // A workspace that was not reached is read again: the read that goes
      // unanswered leaves its reading not current, and a page then shows the
      // flag the backend keeps in place of the one the workspace last gave.
      // CLEANUP: goes with `backendToggle` and the backend's queue, when the
      // backend's `_handle_backup_verification_toggle` goes: a workspace that
      // was not reached then fails the change, as a change of its destination
      // does.
      const queuedWithBackend = (): Promise<RequestResult> => {
        deps.onChanged(workspaceId);
        return backendToggle();
      };
      return routeOrOlderPath<unknown>(
        routes,
        workspaceId,
        "backups.verification.write",
        {
          route: async () => {
            const written = await writeBackupVerification(
              routes,
              workspaceId,
              change.enabled,
            );
            // The kept status named the route and the workspace has stopped
            // answering since: the backend keeps the flag for when it runs.
            if (!written.ok && written.answeredBy === "nobody")
              return queuedWithBackend();
            // The backend may hold an older flag queued for when the
            // workspace runs, which it would write over this one. A backend
            // that was not told leaves the change the workspace took as it is.
            if (written.ok)
              await lifecyclePost(
                transport,
                verificationWrittenPath(workspaceId),
                written.body satisfies UiBackupVerificationWritten,
              );
            deps.onChanged(workspaceId);
            return written;
          },
          olderTemplate: backendToggle,
          newerWorkspace: () => newerWorkspaceFailure(routes.gettingCurrent),
          notReached: queuedWithBackend,
        },
      );
    },
  };
}
