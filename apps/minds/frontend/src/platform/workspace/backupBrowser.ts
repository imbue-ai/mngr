// The backups a workspace's repository holds, as a page lists them and gets
// one out. A running workspace answers both over its own routes; a platform
// with restic of its own can also read a workspace that is not running.

import type { BackupsListingQuery } from "../computer/backups";
import type { ClientResult, RequestResult } from "../result";
import { BACKUPS_NOT_CONFIGURED_CODE, readBackupSnapshots } from "./backups";
import type { WorkspaceRoutes } from "./routes";

/** How a platform gets one backup to the user.
 *
 * - FILE: `response`'s body is the file, which the page saves.
 * - FRAME: loading `url` in a frame of the page makes the browser save the
 *   file while it arrives.
 * - FAILED: nothing is being downloaded, and `failure` says why. */
export type BackupDownload =
  | { readonly kind: "FILE"; readonly response: Response }
  | { readonly kind: "FRAME"; readonly url: string }
  | {
      readonly kind: "FAILED";
      readonly failure: Extract<ClientResult<never>, { ok: false }>;
    };

export interface WorkspaceBackupBrowser {
  /** The workspace's backups, newest first, as a listing a page reads:
   * `is_configured`, `snapshots`, `snapshots_total`, and `snapshots_error`
   * when the repository could not be read. A listing from whoever knows the
   * workspace's record also says what that record means for its backup
   * credentials, in `is_restorable_from_this_device_only` and
   * `is_master_password_needed_for_own_storage`; a page asks the computer
   * for whichever a listing leaves out. */
  list(workspaceId: string, query: BackupsListingQuery): Promise<RequestResult>;
  /** Get one backup as a zip. An archive id names a backup at a previous
   * destination, where the platform reads those; null one at the destination
   * in use. */
  download(
    workspaceId: string,
    snapshotId: string,
    repositoryId: string | null,
  ): Promise<BackupDownload>;
}

/** The code of the list route's refusal when restic could not read the
 * repository. */
const SNAPSHOTS_UNAVAILABLE_CODE = "SNAPSHOTS_UNAVAILABLE";

function codeOf(failure: Extract<RequestResult, { ok: false }>): string {
  const body = failure.body;
  return body !== null && typeof body === "object" && "code" in body
    ? String(body.code)
    : "";
}

function detailOf(failure: Extract<RequestResult, { ok: false }>): string {
  const body = failure.body;
  return body !== null && typeof body === "object" && "detail" in body
    ? String(body.detail)
    : "";
}

/** A workspace's backups as its own routes list them, in the shape of the
 * listing a page reads. The route answers every backup, so the page asked
 * for is cut from it here. A workspace whose backups are off, and one whose
 * repository could not be read, are listings that say so; any other failure
 * is the failure. */
export async function listBackupsThroughRoutes(
  routes: WorkspaceRoutes,
  workspaceId: string,
  query: BackupsListingQuery,
): Promise<RequestResult> {
  const read = await readBackupSnapshots(routes, workspaceId);
  if (read.ok) {
    const offset = query.offset ?? 0;
    return {
      ok: true,
      status: 200,
      body: {
        is_configured: true,
        snapshots: read.body.slice(offset, offset + query.limit),
        snapshots_total: read.body.length,
        snapshots_error: null,
      },
    };
  }
  const code = codeOf(read);
  if (code === BACKUPS_NOT_CONFIGURED_CODE)
    return {
      ok: true,
      status: 200,
      body: { is_configured: false, snapshots: [], snapshots_total: 0 },
    };
  if (code === SNAPSHOTS_UNAVAILABLE_CODE)
    return {
      ok: true,
      status: 200,
      body: {
        is_configured: true,
        snapshots: [],
        snapshots_total: 0,
        snapshots_error:
          detailOf(read) || "The workspace could not read its backups.",
      },
    };
  return read;
}
