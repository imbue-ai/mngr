import type { RequestResult } from "../result";

/** Turn one shared folder's sync on or off, with the rule that settles a
 * clash in a two-way sync. */
export interface FolderSyncToggle {
  path: string;
  enabled: boolean;
  conflict?: "NEWER" | "THIS_COMPUTER" | "WORKSPACE";
  /** Never delete files in the folder on this computer; omitted keeps the folder's choice. */
  is_local_deletion_blocked?: boolean;
}

/** One shared folder, by its path on this computer. */
export interface FolderSyncPath {
  path: string;
}

/** The folders this computer keeps in step with a workspace's machine. A
 * change answers how every folder's sync stands afterwards. `sharedPaths` are
 * the paths the page shows as shared: each gets a row in the answer whether
 * or not it was ever synced, which is how the page learns whether it could
 * be. */
export interface ComputerFolderSyncs {
  /** How each shared folder's sync stands. */
  get(
    workspaceId: string,
    sharedPaths?: readonly string[],
  ): Promise<RequestResult>;
  /** Turn one shared folder's sync on or off, or carry a changed setting to one that runs. */
  toggle(
    workspaceId: string,
    change: FolderSyncToggle,
    sharedPaths?: readonly string[],
  ): Promise<RequestResult>;
  /** Bring a failed sync up again. */
  retry(
    workspaceId: string,
    folder: FolderSyncPath,
    sharedPaths?: readonly string[],
  ): Promise<RequestResult>;
  /** How much a folder holds, counted on this computer before it is synced. */
  census(workspaceId: string, folder: FolderSyncPath): Promise<RequestResult>;
  /** Delete the copy the machine kept when a folder's sync was turned off. */
  discardCopy(
    workspaceId: string,
    folder: FolderSyncPath,
    sharedPaths?: readonly string[],
  ): Promise<RequestResult>;
}
