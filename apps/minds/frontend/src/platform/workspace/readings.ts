// What a window last read of each workspace it tracks, and the moments at
// which it reads again.
//
// The workspace is the source of truth for its update state and its backup
// state, and a window keeps nothing of either beyond what it last read. It
// reads a workspace again when the window regains focus or becomes visible,
// after each action the window itself takes on it, about every thirty
// seconds while the workspace's settings page is open, its backups are being
// set up or it is taking a backup, about every five seconds while a backup
// its Backup page asked for has yet to end, and every five minutes
// otherwise. A control that is stale in between is harmless: the workspace
// answers that the thing is already running, and the window corrects itself
// from that answer.

import type { BackupState, BackupStorageSupply } from "./backups";

/** How an attempt to supply a workspace's backup storage ended without the
 * workspace taking any. */
export type BackupStorageSupplyFailure = Exclude<
  BackupStorageSupply,
  { outcome: "SUPPLIED" | "NOT_AWAITING" }
>;

/** What a window last read of a workspace's backups. */
export interface BackupReading {
  readonly state: BackupState;
  /** Whether the last read of the workspace's backups was answered. A
   * workspace that has stopped answering is not known to be doing what it
   * last said, so `state` is then only what it said last. */
  readonly isCurrent: boolean;
  /** How this window's last attempt to supply the storage the workspace
   * awaits ended; null when it made none, or the last one was taken. */
  readonly storageSupplyFailure: BackupStorageSupplyFailure | null;
}

export interface WorkspaceReadings {
  /** The window regained focus or became visible: every workspace is read
   * again. */
  refreshAll(): void;
  /** The window acted on the workspace: it is read again at once. */
  refresh(workspaceId: string): void;
  /** The workspace's settings page is open: the workspace is read about
   * every thirty seconds until the answer is called. */
  watch(workspaceId: string): () => void;
  /** What was last read of the workspace's backups; null for a workspace no
   * read of has answered, and for one on a template from before workspaces
   * set up their own backups. */
  backupsOf(workspaceId: string): BackupReading | null;
  /** Hear of every change to what was read. Reading goes on only while
   * someone listens. */
  subscribe(listener: () => void): () => void;
}
