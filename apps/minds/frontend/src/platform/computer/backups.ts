import type { RequestResult } from "../result";
import type { EventSourceLike } from "../streams";

/** Which of a workspace's backups a listing asks for. */
export interface BackupsListingQuery {
  limit: number;
  /** How many of the newest backups to skip; absent on a listing that does not page. */
  offset?: number;
  /** Whether to list the workspace's previous backup destinations too. */
  includePrevious?: boolean;
}

/** What a restore is asked to do around restoring. */
export interface BackupRestoreRequest {
  stop_chats: boolean;
  update_after: boolean;
  skip_safety_snapshot: boolean;
  skip_chat_gate: boolean;
  /** An archive id of a previous backup destination; null restores from the current backups. */
  repository: string | null;
}

/** A workspace's backups, which this computer reads and restores from, and
 * the one backup operation a workspace runs at a time: an update of its
 * backup software, a change of where its backups go, or a restore. */
export interface ComputerBackups {
  /** The workspace's backups, newest first. */
  list(workspaceId: string, query: BackupsListingQuery): Promise<RequestResult>;
  /** What checking the workspace's backup service found. */
  check(workspaceId: string): Promise<RequestResult>;
  /** Restore the workspace to one backup. */
  restore(
    workspaceId: string,
    snapshotId: string,
    request: BackupRestoreRequest,
  ): Promise<RequestResult>;
  /** One backup as an archive to save: the response itself, whose body is the
   * file. An archive id exports from a previous backup destination; null
   * exports from the current backups. Rejects when no response arrived. */
  export(
    workspaceId: string,
    snapshotId: string,
    repositoryId: string | null,
  ): Promise<Response>;
  /** How the workspace's backup operation stands. */
  operation(workspaceId: string): Promise<RequestResult>;
  /** The output of that operation, as it is produced. */
  operationLogs(workspaceId: string): EventSourceLike;
}
