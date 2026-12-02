// A workspace's routes on the web: each request goes from the page to the
// workspace's shell at its share address, with the workspace's session cookie.

import type { JsonObject } from "../../result";
import { BACKUPS_PATH, parseBackupState } from "../../workspace/backups";
import type { BackupState } from "../../workspace/backups";
import { createWorkspaceRoutes } from "../../workspace/routes";
import type { WorkspaceRoutes } from "../../workspace/routes";
import type { WorkspaceReach } from "./reach";

export interface WebWorkspaceRoutesHooks {
  /** A workspace turned out to be on a template this build is too old for,
   * whoever asked: the tab is behind, and reloading is the remedy. */
  readonly onNewerWorkspace: () => void;
  /** A workspace answered a read of its backup state, whoever asked: what
   * mirrors its backup credentials into its record compares against an
   * answer the workspace has just given, and never against one it kept. */
  readonly onBackupsRead?: (workspaceId: string, state: BackupState) => void;
}

export function createWebWorkspaceRoutes(
  reach: WorkspaceReach,
  hooks: WebWorkspaceRoutesHooks,
  now: () => number = Date.now,
): WorkspaceRoutes {
  const routes = createWorkspaceRoutes(
    reach.shellFetcher,
    reach.carriersOwnAnswer,
    // The web's page is brought current by loading it again.
    "RELOAD_PAGE",
    now,
  );
  return {
    ...routes,
    async status(workspaceId, options) {
      const read = await routes.status(workspaceId, options);
      if (read.isTooNew) hooks.onNewerWorkspace();
      return read;
    },
    async pathFor(workspaceId, operation) {
      const way = await routes.pathFor(workspaceId, operation);
      if (way.path === "NEWER_WORKSPACE") hooks.onNewerWorkspace();
      return way;
    },
    async call<Answer extends object = JsonObject>(
      ...sent: Parameters<WorkspaceRoutes["call"]>
    ) {
      const call = await routes.call<Answer>(...sent);
      if (call.reach === "NEWER_WORKSPACE") hooks.onNewerWorkspace();
      const [workspaceId, request] = sent;
      if (
        hooks.onBackupsRead !== undefined &&
        request.method === "GET" &&
        request.path === BACKUPS_PATH
      ) {
        // Only a route's own 2xx carries an answer, so a read that was not
        // answered parses to no state.
        const state = parseBackupState(call.answer);
        if (state !== null) hooks.onBackupsRead(workspaceId, state);
      }
      return call;
    },
  };
}
