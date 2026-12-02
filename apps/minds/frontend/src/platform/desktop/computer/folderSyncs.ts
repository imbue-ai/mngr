import type { ComputerFolderSyncs } from "../../computer/folderSyncs";
import type { RequestResult } from "../../result";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";

/** The route of a workspace's syncs, or of one change to them, naming the
 * shared paths its answer holds a row for. */
function folderSyncsPath(
  workspaceId: string,
  change: string | null,
  sharedPaths: readonly string[],
): string {
  const collection = `/ui/api/workspaces/${segment(workspaceId)}/folder-syncs`;
  const path = change === null ? collection : `${collection}/${change}`;
  const query = sharedPaths
    .map((sharedPath) => `shared_path=${encodeURIComponent(sharedPath)}`)
    .join("&");
  return query === "" ? path : `${path}?${query}`;
}

export function createDesktopFolderSyncs(
  transport: DesktopTransport,
): ComputerFolderSyncs {
  const post = (
    workspaceId: string,
    change: string,
    body: unknown,
    sharedPaths: readonly string[],
  ): Promise<RequestResult> =>
    transport.json(folderSyncsPath(workspaceId, change, sharedPaths), {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify(body),
    });
  return {
    get: (workspaceId, sharedPaths = []) =>
      transport.json(folderSyncsPath(workspaceId, null, sharedPaths)),
    toggle: (workspaceId, change, sharedPaths = []) =>
      post(workspaceId, "toggle", change, sharedPaths),
    retry: (workspaceId, folder, sharedPaths = []) =>
      post(workspaceId, "retry", folder, sharedPaths),
    census: (workspaceId, folder) =>
      transport.json(
        `${folderSyncsPath(workspaceId, "census", [])}?path=${encodeURIComponent(folder.path)}`,
      ),
    discardCopy: (workspaceId, folder, sharedPaths = []) =>
      post(workspaceId, "discard-copy", folder, sharedPaths),
  };
}
