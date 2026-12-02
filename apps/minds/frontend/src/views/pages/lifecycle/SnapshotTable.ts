// The backup snapshot table shared shape: relative time (+ "Restored from"
// lineage label), Download, and Restore/Restoring.../Cancel per row.

import m from "mithril";
import {
  type BackupOperationController,
  type BackupSnapshot,
  downloadSnapshotExport,
  formatRelativeAgo,
  restoredFromLabel,
} from "../../../models/backups";
import { getPlatform } from "../../../platform/current";

export interface SnapshotTableAttrs {
  agentId: string;
  snapshots: readonly BackupSnapshot[];
  controller: BackupOperationController;
  /** Whether a row offers Restore at all: a platform that restores nothing
   * draws none. */
  isRestoreOffered: boolean;
  /** Non-null disables every Restore with this tooltip (e.g. offline gate). */
  restoreDisabledReason: string | null;
  /** An archive id when these snapshots live at a previous backup destination; null for current backups. */
  repositoryId: string | null;
  onRestoreRequested: (snapshot: BackupSnapshot) => void;
}

/** What a page says in Restore's place where the platform restores nothing. */
export const RESTORE_ELSEWHERE_LINE =
  "To restore a backup, use the Imbue Studio desktop app.";

/** How long a row says that its download has begun, and holds its Download. */
const DOWNLOAD_STARTED_NOTE_MS = 10_000;

interface SnapshotTableState {
  downloadingSnapshotIds: Set<string>;
  /** The backups whose download has just begun. */
  startedSnapshotIds: Set<string>;
  /** Why the last download of each backup did not begin, or began with nothing to send. */
  downloadFailureBySnapshotId: Map<string, string>;
}

export function SnapshotTable(): m.Component<SnapshotTableAttrs, SnapshotTableState> {
  return {
    oninit(vnode) {
      vnode.state.downloadingSnapshotIds = new Set();
      vnode.state.startedSnapshotIds = new Set();
      vnode.state.downloadFailureBySnapshotId = new Map();
    },
    view(vnode) {
      const {
        agentId,
        snapshots,
        controller,
        isRestoreOffered,
        restoreDisabledReason,
        repositoryId,
        onRestoreRequested,
      } = vnode.attrs;
      const nowMs = Date.now();
      return m(
        "div",
        snapshots.map((snapshot, index) => {
          const lineageLabel = restoredFromLabel(snapshot.tags);
          const isRestoringThis = controller.restoringSnapshotId === snapshot.snapshot_id;
          const isDownloading = vnode.state.downloadingSnapshotIds.has(snapshot.snapshot_id);
          const downloadFailure = vnode.state.downloadFailureBySnapshotId.get(snapshot.snapshot_id) ?? null;
          const isDownloadStarted = vnode.state.startedSnapshotIds.has(snapshot.snapshot_id);
          const isRestoreEnabled = restoreDisabledReason === null && !controller.isRunning;
          const restoreTooltip =
            restoreDisabledReason ??
            (controller.isRunning && !isRestoringThis ? "You can restore once the current backup task finishes." : null);
          return m(
            "div",
            {
              key: snapshot.snapshot_id,
              class: "flex items-center gap-4 px-4 py-3" + (index === 0 ? "" : " border-t border-default"),
            },
            [
              m("div", { class: "flex-1 flex items-center gap-2 min-w-0" }, [
                m("span", { class: "type-body text-primary" }, formatRelativeAgo(snapshot.time, nowMs)),
                lineageLabel !== null
                  ? m(
                      "span",
                      { class: "inline-flex items-center px-2 py-0.5 rounded-md type-label bg-fill-hover text-secondary" },
                      lineageLabel,
                    )
                  : null,
                downloadFailure !== null
                  ? m("span", { class: "type-helper text-tertiary", "data-download-failure": "" }, downloadFailure)
                  : null,
              ]),
              m("div", { class: "flex items-center gap-4 shrink-0" }, [
                m(
                  "button",
                  {
                    type: "button",
                    class: "bg-transparent border-0 p-0 type-body text-accent hover:underline cursor-pointer",
                    disabled: isDownloading || isDownloadStarted,
                    onclick: () => {
                      vnode.state.downloadingSnapshotIds.add(snapshot.snapshot_id);
                      vnode.state.downloadFailureBySnapshotId.delete(snapshot.snapshot_id);
                      const onFailedLater = (message: string): void => {
                        vnode.state.startedSnapshotIds.delete(snapshot.snapshot_id);
                        vnode.state.downloadFailureBySnapshotId.set(snapshot.snapshot_id, message);
                        m.redraw();
                      };
                      void downloadSnapshotExport(
                        agentId,
                        snapshot.snapshot_id,
                        repositoryId,
                        getPlatform(),
                        onFailedLater,
                      ).then((download) => {
                        vnode.state.downloadingSnapshotIds.delete(snapshot.snapshot_id);
                        if (download.isStarted) {
                          vnode.state.startedSnapshotIds.add(snapshot.snapshot_id);
                          setTimeout(() => {
                            vnode.state.startedSnapshotIds.delete(snapshot.snapshot_id);
                            m.redraw();
                          }, DOWNLOAD_STARTED_NOTE_MS);
                        } else {
                          vnode.state.downloadFailureBySnapshotId.set(snapshot.snapshot_id, download.message);
                        }
                        m.redraw();
                      });
                    },
                  },
                  isDownloading
                    ? "Downloading..."
                    : isDownloadStarted
                      ? "Download started"
                      : downloadFailure !== null
                        ? "Download failed"
                        : "Download",
                ),
                isRestoreOffered
                  ? m(
                      "button",
                      {
                        type: "button",
                        class:
                          "bg-transparent border-0 p-0 type-body " +
                          (isRestoreEnabled || isRestoringThis
                            ? "text-accent cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                            : "text-tertiary cursor-not-allowed"),
                        disabled: !isRestoreEnabled,
                        title: restoreTooltip ?? undefined,
                        onclick: () => onRestoreRequested(snapshot),
                      },
                      isRestoringThis ? "Restoring..." : "Restore",
                    )
                  : null,
                isRestoringThis && controller.isCancellable
                  ? m(
                      "button",
                      {
                        type: "button",
                        class: "bg-transparent border-0 p-0 type-body text-accent hover:underline cursor-pointer",
                        onclick: () => void controller.requestCancel(),
                      },
                      "Cancel",
                    )
                  : null,
              ]),
            ],
          );
        }),
      );
    },
  };
}
