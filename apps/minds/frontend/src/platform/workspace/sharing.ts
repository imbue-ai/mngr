import type { SharingGrantsDocument } from "../../models/workspaceOptions";
import type { RequestResult } from "../result";
import type { SharingSubject } from "./sharingOperations";

/** A workspace's share link as the share panel last saw Imbue Cloud confirm
 * it: the share's address, and each target's label under it. */
export interface SavedShareLink {
  readonly url: string;
  readonly service_labels: Readonly<Record<string, string>>;
}

/** The link `raw` spells, or null for anything that is not one: what a
 * client keeps on disk was written by another build, and is read as a
 * cache, never trusted as a document. */
export function savedShareLinkFrom(raw: unknown): SavedShareLink | null {
  if (typeof raw !== "object" || raw === null) return null;
  const { url, service_labels: labels } = raw as Record<string, unknown>;
  if (typeof url !== "string" || url === "") return null;
  const serviceLabels: Record<string, string> = {};
  if (typeof labels === "object" && labels !== null)
    for (const [target, label] of Object.entries(labels))
      if (typeof label === "string" && label !== "")
        serviceLabels[target] = label;
  return { url, service_labels: serviceLabels };
}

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
  /** The link this client keeps for the workspace's share, across launches,
   * answered without the workspace or Imbue Cloud; null when it keeps none,
   * and undefined when it cannot say. */
  savedLink(workspaceId: string): Promise<SavedShareLink | null | undefined>;
  /** Keep `link` as the workspace's share link, or forget the kept one when
   * null. A link that could not be kept is only a slower next open, so a
   * failure is not reported. */
  saveLink(workspaceId: string, link: SavedShareLink | null): Promise<void>;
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
