// The backups Imbue Cloud keeps of destroyed workspaces, as far as the web
// acts on them: deleting one. Listing them is a page the web does not have
// (`hasBackupBrowsing`).

import type { AccountDestroyedWorkspaces } from "../../account/destroyedWorkspaces";
import { connectorResult, createConnectorApi } from "../../connector/api";
import type { Fetcher } from "../../result";
import { notOffered } from "../notOffered";

export function createWebDestroyedWorkspaces(
  fetcher: Fetcher,
): AccountDestroyedWorkspaces {
  const api = createConnectorApi(fetcher);
  return {
    list: () => Promise.resolve(notOffered()),
    deleteBackup: (workspaceId) =>
      connectorResult(
        api.DELETE("/backups/repositories/{workspace_id}", {
          params: { path: { workspace_id: workspaceId } },
        }),
      ),
  };
}
