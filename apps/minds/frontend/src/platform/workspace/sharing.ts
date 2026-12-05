import type { SharingGrantsDocument } from "../../models/workspaceOptions";
import type { RequestResult } from "../result";
import type { SharingSubject } from "./sharingOperations";

/** Whether a workspace is shared, and whom it admits. Each write answers the
 * share as it stands afterwards. Reading the share and saving its grants are
 * the same on every platform (`sharingOperations.ts`); giving a workspace an
 * address on the web, taking it away, and following the address as it comes
 * up need the user's computer. */
export interface WorkspaceSharing {
  /** The share as Imbue Cloud and the workspace have it. */
  get(subject: SharingSubject): Promise<RequestResult>;
  /** The share as the workspace can tell it without Imbue Cloud. */
  local(subject: SharingSubject): Promise<RequestResult>;
  /** How far the link of a share that was just turned on has come up. */
  readiness(workspaceId: string): Promise<RequestResult>;
  publish(workspaceId: string): Promise<RequestResult>;
  unpublish(workspaceId: string): Promise<RequestResult>;
  /** Replace whom the workspace and each of its apps admit. `builtOn` is the
   * grants the document was made from, as this client last read them; null
   * where it holds none. A document made from grants the workspace no longer
   * holds is not written, and answers the reason `GRANTS_MOVED`. */
  putGrants(
    subject: SharingSubject,
    grants: SharingGrantsDocument,
    builtOn: SharingGrantsDocument | null,
  ): Promise<RequestResult>;
}
