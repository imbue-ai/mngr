// The choice the desktop makes for an operation the front end composes: the
// shared method for a workspace that serves the operation's route, and the
// local backend's own handler for one on a template from before it.
//
// A window whose login with the backend has lapsed is answered that refusal
// here, whichever operation it asked for: the backend carries the route's
// requests and runs the older path's handlers, and would refuse both.

import type { ClientResult } from "../../result";
import { loginLapsedFailure } from "../../workspace/refusals";
import type {
  WorkspaceOperation,
  WorkspaceRoutes,
} from "../../workspace/routes";

export interface OperationWays<Answer> {
  /** The workspace serves the operation: the shared method. */
  route(): Promise<Answer>;
  /** The workspace's template is from before the route: the backend's handler.
   * CLEANUP: every `olderTemplate` goes, with the handler it calls, once
   * SECURITY_FLOOR_VERSION reaches the first template release that serves
   * the workspace routes. */
  olderTemplate(): Promise<Answer>;
  /** The workspace's compatibility number is above what this build knows:
   * nothing is sent to it, and no older path is taken. */
  newerWorkspace(): Answer | Promise<Answer>;
  /** The workspace could not be asked what it serves. */
  notReached(failureDetail: string): Answer | Promise<Answer>;
}

export async function routeOrOlderPath<Body>(
  routes: WorkspaceRoutes,
  workspaceId: string,
  operation: WorkspaceOperation,
  ways: OperationWays<ClientResult<Body>>,
): Promise<ClientResult<Body>> {
  const way = await routes.pathFor(workspaceId, operation);
  switch (way.path) {
    case "ROUTE":
      return ways.route();
    case "OLDER_TEMPLATE":
      return ways.olderTemplate();
    case "NEWER_WORKSPACE":
      return ways.newerWorkspace();
    case "NOT_REACHED":
      return ways.notReached(way.failureDetail);
    case "LOGIN_LAPSED":
      return loginLapsedFailure();
  }
}
