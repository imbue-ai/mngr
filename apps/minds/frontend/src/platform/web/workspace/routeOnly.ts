// The choice the web makes for an operation the front end composes. The web
// has no older path: a workspace that does not serve an operation's route
// cannot be acted on from here, and the refusal says where it can be.

import type { ClientResult } from "../../result";
import {
  loginLapsedFailure,
  newerWorkspaceFailure,
} from "../../workspace/refusals";
import type {
  WorkspaceOperation,
  WorkspaceRoutes,
} from "../../workspace/routes";

export const NEEDS_DESKTOP_UPDATE_CODE = "NEEDS_DESKTOP_UPDATE";
export const MANAGED_FROM_DESKTOP_CODE = "MANAGED_FROM_DESKTOP";

export const NEEDS_DESKTOP_UPDATE_SENTENCE =
  "This workspace is on a version from before it could be changed from the web. Update it from the Imbue Studio desktop app, then try again.";
export const MANAGED_FROM_DESKTOP_SENTENCE =
  "This is managed from the Imbue Studio desktop app.";

const REFUSAL_STATUS = 409;
const UNREACHED_STATUS = 502;

/** The refusal of something the web leaves to the desktop app. */
export function managedFromDesktop<T>(
  sentence: string = MANAGED_FROM_DESKTOP_SENTENCE,
): ClientResult<T> {
  return {
    ok: false,
    status: REFUSAL_STATUS,
    body: { error: sentence, code: MANAGED_FROM_DESKTOP_CODE },
  };
}

/** The refusal of an operation a workspace's template is too old to serve. */
export function needsDesktopUpdate<T>(): ClientResult<T> {
  return {
    ok: false,
    status: REFUSAL_STATUS,
    body: {
      error: NEEDS_DESKTOP_UPDATE_SENTENCE,
      code: NEEDS_DESKTOP_UPDATE_CODE,
    },
    answeredBy: "upstream",
  };
}

export interface RouteOnlyWays<Answer> {
  /** The workspace serves the operation: the shared method. */
  route(): Promise<Answer>;
  /** The workspace's template is from before the route. */
  olderTemplate?(): Answer | Promise<Answer>;
  /** The workspace's compatibility number is above what this build knows. */
  newerWorkspace?(): Answer | Promise<Answer>;
  /** The workspace could not be asked what it serves. */
  notReached?(failureDetail: string): Answer | Promise<Answer>;
}

export interface RouteOnly {
  /** Run `ways.route` for a workspace that serves `operation`, and answer
   * the refusal that fits any other. A way the caller names answers in the
   * refusal's place. */
  <T>(
    workspaceId: string,
    operation: WorkspaceOperation,
    ways: RouteOnlyWays<ClientResult<T>>,
  ): Promise<ClientResult<T>>;
}

export function createRouteOnly(routes: WorkspaceRoutes): RouteOnly {
  return async (workspaceId, operation, ways) => {
    const way = await routes.pathFor(workspaceId, operation);
    switch (way.path) {
      case "ROUTE":
        return ways.route();
      case "OLDER_TEMPLATE":
        return ways.olderTemplate?.() ?? needsDesktopUpdate();
      case "NEWER_WORKSPACE":
        return (
          ways.newerWorkspace?.() ??
          newerWorkspaceFailure(routes.gettingCurrent)
        );
      case "LOGIN_LAPSED":
        return loginLapsedFailure();
      case "NOT_REACHED":
        return (
          ways.notReached?.(way.failureDetail) ?? {
            ok: false,
            status: UNREACHED_STATUS,
            body: {
              error: "This workspace could not be reached.",
              detail: way.failureDetail,
              code: "WORKSPACE_UNREACHABLE",
            },
            answeredBy: "upstream",
          }
        );
    }
  };
}
