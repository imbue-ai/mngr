import type {
  OperationOptions,
  StartedOperation,
} from "../lifecycle/operation";
import type { RequestResult } from "../result";

/** Where a workspace's backups go. */
export interface BackupStorageChoice {
  backup_provider: string;
  api_key_env: string;
}

/** The steps a change to a workspace's backups reports. A change the
 * workspace takes at once has ended by the time it is handed out; one that
 * is run elsewhere and only watched reports `running` until it ends. */
export type BackupChangeStep = "running" | "done" | "failed";

/** How a change to a workspace's backups ended. A failure carries what
 * failed in the words of whatever reported it, and a reason where it has one
 * a page knows. */
export type BackupChangeEnd =
  | { readonly outcome: "done" }
  | {
      readonly outcome: "failed";
      readonly error: string;
      readonly reason: string | null;
    };

/** A workspace's backup service: where its backups go, and the software in
 * the workspace that takes them. A change that is `done` is one the
 * workspace took: it sets its backups up from there by itself, and how that
 * stands is what its backup state says (`readings.backupsOf`). */
export interface WorkspaceBackupService {
  /** Turn backups on, or move where they go. */
  configure(
    workspaceId: string,
    choice: BackupStorageChoice,
    options?: OperationOptions,
  ): StartedOperation<BackupChangeStep, BackupChangeEnd>;
  /** Turn backups off. */
  disable(
    workspaceId: string,
    options?: OperationOptions,
  ): StartedOperation<BackupChangeStep, BackupChangeEnd>;
  /** Bring the workspace's backup software up to date. */
  update(
    workspaceId: string,
    options: { stop_chats: boolean },
  ): Promise<RequestResult>;
  /** Cancel the update or restore that is running. */
  cancelUpdate(workspaceId: string): Promise<RequestResult>;
  /** Turn the checking of the backup service on or off. */
  setVerification(
    workspaceId: string,
    change: { enabled: boolean },
  ): Promise<RequestResult>;
  /** Have the workspace take a backup now. How it ends is read from the
   * workspace's backup state. */
  startRun(workspaceId: string): Promise<RequestResult>;
  /** Set how long after one backup the workspace starts the next. */
  setInterval(
    workspaceId: string,
    intervalSeconds: number,
  ): Promise<RequestResult>;
}
