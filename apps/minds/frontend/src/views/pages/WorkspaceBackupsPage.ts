// Backup history for one workspace (/workspace/<id>/backups): the paginated
// snapshot table with Download / Restore, plus the tracked-operation strip.
// Below the current backups, one section per previous backup destination
// (an archived restic.env) lists the snapshots still readable there, with
// the same Download / Restore controls, until that storage is reaped.
// An operation started on any surface is reattached to on load and on
// window focus/visibility, so this page never shows idle controls over a
// busy workspace.

import m from "mithril";
import { getPlatform } from "../../platform/current";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import { ErrorNotice } from "../components/ErrorDisplay";
import { PageContainer } from "../components/Layout";
import {
  BackupHistoryModel,
  BackupOperationController,
  type BackupSnapshot,
  type PreviousBackupRepository,
  browserLifecycleDeps,
  formatRelativeAgo,
} from "../../models/backups";
import {
  backupRunsProblem,
  backupSetupProblem,
  backupTaskSentence,
  isBackupSetupUnderWay,
  isBackupsTurnedOff,
} from "../../models/backupState";
import type { AskAgentModel } from "../../models/assistChat";
import {
  OperationStrip,
  serviceConfigHelpModel,
} from "./lifecycle/OperationStrip";
import { RestoreDialog } from "./lifecycle/RestoreDialog";
import {
  RESTORE_ELSEWHERE_LINE,
  SnapshotTable,
} from "./lifecycle/SnapshotTable";

interface PendingRestore {
  snapshot: BackupSnapshot;
  /** The archive id when the snapshot lives at a previous destination; null for current backups. */
  repositoryId: string | null;
}

interface WorkspaceBackupsState {
  history: BackupHistoryModel;
  controller: BackupOperationController;
  serviceConfigHelp: AskAgentModel;
  pendingRestore: PendingRestore | null;
  onBecameObservable: () => void;
  /** Ends the closer reading of the workspace this page is open on. */
  stopWatching: () => void;
}

/** The heading of one previous-destination section, e.g. "Previous storage (retired 3 days ago)". */
export function previousStorageLabel(
  repository: PreviousBackupRepository,
  nowMs: number,
): string {
  const ago = formatRelativeAgo(repository.archived_at, nowMs);
  return ago ? `Previous storage (retired ${ago})` : "Previous storage";
}

export const WorkspaceBackupsPage: m.Component<
  Record<string, never>,
  WorkspaceBackupsState
> = {
  oninit(vnode) {
    const agentId = m.route.param("agentId");
    const deps = browserLifecycleDeps(() => m.redraw());
    vnode.state.history = new BackupHistoryModel(agentId, deps);
    vnode.state.controller = new BackupOperationController(agentId, deps);
    vnode.state.controller.onSuccess = () =>
      void vnode.state.history.loadPage();
    vnode.state.serviceConfigHelp = serviceConfigHelpModel();
    vnode.state.pendingRestore = null;
    // The server is the single source of truth; re-validate exactly when the
    // page becomes observable again (an operation may have been started from
    // another window while this one sat in the background).
    vnode.state.onBecameObservable = () => {
      if (!document.hidden) void vnode.state.controller.reattach();
    };
    document.addEventListener(
      "visibilitychange",
      vnode.state.onBecameObservable,
    );
    window.addEventListener("focus", vnode.state.onBecameObservable);
    vnode.state.stopWatching = getPlatform().workspace.readings.watch(agentId);
    void vnode.state.controller.reattach();
    void vnode.state.history.loadPage();
    void vnode.state.history.fetchCheckState();
  },
  onremove(vnode) {
    document.removeEventListener(
      "visibilitychange",
      vnode.state.onBecameObservable,
    );
    window.removeEventListener("focus", vnode.state.onBecameObservable);
    vnode.state.stopWatching();
    vnode.state.controller.stop();
  },
  // A redraw follows every new reading of the workspace.
  onupdate(vnode) {
    vnode.state.history.followRuns();
  },
  view(vnode) {
    const { history, controller } = vnode.state;
    const restoreDisabledReason = history.isRestoreDisabledByCheck()
      ? "This workspace is offline; start it to restore a backup."
      : null;
    // A restore re-injects the workspace's current backup credentials when it
    // ends, so previous storage is only restorable while backups are on.
    const previousStorageRestoreDisabledReason =
      restoreDisabledReason ??
      (history.isBackupsConfigured
        ? null
        : "Turn backups on for this workspace to restore from its previous storage.");
    const nowMs = Date.now();
    // The workspace's own account of a setup that is under way, or that left
    // its backups not running. The workspace tries a failed one again itself.
    const reading = getPlatform().workspace.readings.backupsOf(history.agentId);
    const setupProblem =
      reading === null
        ? null
        : (backupSetupProblem(reading) ?? backupRunsProblem(reading));
    const isRestoreOffered = getPlatform().capabilities.hasBackupRestore;
    const isSetupUnderWay = isBackupSetupUnderWay(reading);
    // A backup task this page did not start, from another window or another
    // computer: the strip above reports the one it follows itself.
    const taskElsewhere = controller.isRunning
      ? null
      : backupTaskSentence(reading);
    return m(
      PageContainer,
      m("div", { class: "flex flex-col gap-4 pt-10 pb-10" }, [
        m("h1", { class: "type-heading-lg" }, "Backups"),
        m(OperationStrip, {
          controller,
          serviceConfigHelp: vnode.state.serviceConfigHelp,
        }),
        taskElsewhere !== null
          ? m(
              "div",
              { id: "backup-task-running", class: "type-body text-secondary" },
              taskElsewhere,
            )
          : null,
        setupProblem !== null
          ? m(ErrorNotice, {
              id: "backup-setup-failure",
              error: setupProblem.error,
              // A failed operation's own notice carries the page's one report.
              isBugReportOffered:
                setupProblem.isBugReportOffered &&
                !(controller.error !== null && controller.isErrorReportOffered),
              actions: [],
              workspaceAgentId: history.agentId,
            })
          : null,
        history.loadError !== null
          ? m(ErrorNotice, {
              id: "backup-history-error",
              error: history.loadError,
              actions: [
                { label: "Try again", onclick: () => void history.loadPage() },
              ],
              workspaceAgentId: history.agentId,
            })
          : history.statusMessage !== null
            ? // The notice above says why the backups are not running, in the
              // status line's place.
              setupProblem !== null
              ? null
              : m(
                  "div",
                  { id: "backup-history-status", class: "type-body text-secondary" },
                  // This computer's copy of the credentials follows the
                  // workspace's own a little later, so a listing that found
                  // none here leaves it to the workspace to say whether its
                  // backups are off.
                  !history.isUnconfiguredHere
                    ? history.statusMessage
                    : isSetupUnderWay
                      ? "This workspace is setting up its backups..."
                      : isBackupsTurnedOff(false, reading)
                        ? history.statusMessage
                        : "No backups yet.",
                )
            : m(Card, { padding: "tight" }, [
                m(SnapshotTable, {
                  agentId: history.agentId,
                  snapshots: history.snapshots,
                  controller,
                  isRestoreOffered,
                  restoreDisabledReason,
                  repositoryId: null,
                  onRestoreRequested: (snapshot) => {
                    vnode.state.pendingRestore = {
                      snapshot,
                      repositoryId: null,
                    };
                  },
                }),
              ]),
        !isRestoreOffered &&
        history.statusMessage === null &&
        history.loadError === null
          ? m(
              "div",
              { id: "backup-restore-elsewhere", class: "type-helper text-tertiary" },
              RESTORE_ELSEWHERE_LINE,
            )
          : null,
        history.statusMessage === null &&
        history.loadError === null &&
        history.isPaginationShown
          ? m("div", { class: "flex items-center justify-between" }, [
              m(
                "span",
                { class: "type-helper text-tertiary" },
                history.rangeText,
              ),
              m("div", { class: "flex items-center gap-2" }, [
                m(
                  Button,
                  {
                    variant: "secondary",
                    disabled: !history.canGoNewer,
                    onclick: () => history.goNewer(),
                  },
                  "Newer",
                ),
                m(
                  Button,
                  {
                    variant: "secondary",
                    disabled: !history.canGoOlder,
                    onclick: () => history.goOlder(),
                  },
                  "Older",
                ),
              ]),
            ])
          : null,
        // Keyed vnodes may only have keyed siblings, so the sections get a
        // fragment of their own among the page's unkeyed children.
        m.fragment(
          {},
          history.previousRepositories.map((repository) =>
            m(
              "div",
              { key: repository.archive_id, class: "flex flex-col gap-2 pt-4" },
              [
                m(
                  "h2",
                  { class: "type-heading-sm" },
                  previousStorageLabel(repository, nowMs),
                ),
                m(
                  "div",
                  { class: "type-helper text-tertiary" },
                  "Backups made before this workspace's storage changed. They stay readable until the previous storage is cleaned up.",
                ),
                repository.snapshots_error
                  ? m(
                      "div",
                      { class: "type-body text-secondary" },
                      "Couldn't load these backups right now.",
                    )
                  : (repository.snapshots ?? []).length === 0
                    ? m(
                        "div",
                        { class: "type-body text-secondary" },
                        "No backups at this storage.",
                      )
                    : m(Card, { padding: "tight" }, [
                        m(SnapshotTable, {
                          agentId: history.agentId,
                          snapshots: repository.snapshots ?? [],
                          controller,
                          isRestoreOffered,
                          restoreDisabledReason:
                            previousStorageRestoreDisabledReason,
                          repositoryId: repository.archive_id,
                          onRestoreRequested: (snapshot) => {
                            vnode.state.pendingRestore = {
                              snapshot,
                              repositoryId: repository.archive_id,
                            };
                          },
                        }),
                      ]),
              ],
            ),
          ),
        ),
        m(RestoreDialog, {
          snapshot: vnode.state.pendingRestore?.snapshot ?? null,
          onCancel: () => {
            vnode.state.pendingRestore = null;
          },
          onConfirm: (snapshot, choices) => {
            const repositoryId =
              vnode.state.pendingRestore?.repositoryId ?? null;
            vnode.state.pendingRestore = null;
            controller.startRestore(
              snapshot,
              formatRelativeAgo(snapshot.time, Date.now()),
              {
                updateAfter: choices.updateAfter,
                repositoryId,
              },
            );
          },
        }),
      ]),
    );
  },
};
