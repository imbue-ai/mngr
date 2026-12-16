// A workspace's sharing on the desktop. Reading the share and saving its
// grants are the shared methods for a workspace that serves the routes, and
// the backend's handlers for one on a template from before them. Giving a
// workspace an address on the web, taking it away, and following the address
// as it comes up are the backend's for every workspace: each writes or reads
// the workspace's share materials over SSH.

import type { ConnectorClient } from "../../connector/client";
import type { RequestResult } from "../../result";
import type { WorkspaceRoutes } from "../../workspace/routes";
import { savedShareLinkFrom } from "../../workspace/sharing";
import type { WorkspaceSharing } from "../../workspace/sharing";
import {
  newerWorkspaceSharingFailure,
  sharingFailure,
  unlessNewerWorkspace,
} from "../../workspace/sharingFailures";
import { createSharingOperations } from "../../workspace/sharingOperations";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";
import { routeOrOlderPath } from "./routeOrOlderPath";

/** The sharing routes of one workspace, by its id or its host's legacy one. */
export function workspaceSharingPath(workspaceId: string): string {
  return `/api/v1/workspace-sharing/${segment(workspaceId)}`;
}

export function createDesktopSharing(
  transport: DesktopTransport,
  routes: WorkspaceRoutes,
  connectorFor: (accountId: string) => ConnectorClient | null,
): WorkspaceSharing {
  const shared = createSharingOperations(routes, connectorFor);
  // CLEANUP: the requests below that stand in for a route go when the
  // backend's commands for a template from before the workspace routes go
  // (phase 4, P4-D14).
  const readThroughBackend = (workspaceId: string): Promise<RequestResult> =>
    transport.json(workspaceSharingPath(workspaceId));
  return {
    get: (subject) =>
      routeOrOlderPath(routes, subject.workspaceId, "sharing.read", {
        route: async () => {
          const result = await shared.read(subject);
          // A share left on an address its tier no longer serves is moved
          // by the backend, which writes the new share materials over SSH.
          return result.ok && result.body.needs_reshare === true
            ? readThroughBackend(subject.workspaceId)
            : result;
        },
        olderTemplate: () => readThroughBackend(subject.workspaceId),
        newerWorkspace: () =>
          newerWorkspaceSharingFailure(routes.gettingCurrent),
        notReached: () => shared.readUnreached(subject),
      }),
    local: (subject) =>
      routeOrOlderPath(routes, subject.workspaceId, "sharing.read", {
        route: () => shared.readLocal(subject),
        olderTemplate: () =>
          transport.json(`${workspaceSharingPath(subject.workspaceId)}/local`),
        newerWorkspace: () =>
          newerWorkspaceSharingFailure(routes.gettingCurrent),
        notReached: () => shared.readLocalUnreached(subject),
      }),
    savedLink: async (workspaceId) => {
      const result = await transport.json(
        `${workspaceSharingPath(workspaceId)}/saved-link`,
      );
      if (!result.ok) {
        console.warn(
          `Could not read the kept share link of ${workspaceId} (HTTP ${result.status})`,
          result.body,
        );
        return undefined;
      }
      return savedShareLinkFrom(
        (result.body as { link?: unknown } | null)?.link,
      );
    },
    saveLink: async (workspaceId, link) => {
      const result = await transport.json(
        `${workspaceSharingPath(workspaceId)}/saved-link`,
        {
          method: "PUT",
          headers: JSON_HEADERS,
          body: JSON.stringify({ link }),
        },
      );
      if (!result.ok)
        console.warn(
          `Could not keep the share link of ${workspaceId} (HTTP ${result.status})`,
          result.body,
        );
    },
    readiness: (workspaceId) =>
      transport.json(`${workspaceSharingPath(workspaceId)}/readiness`),
    publish: (workspaceId) =>
      unlessNewerWorkspace(routes, workspaceId, () =>
        transport.json(workspaceSharingPath(workspaceId), { method: "PUT" }),
      ),
    unpublish: (workspaceId) =>
      unlessNewerWorkspace(routes, workspaceId, () =>
        transport.json(workspaceSharingPath(workspaceId), { method: "DELETE" }),
      ),
    putGrants: (subject, grants, builtOn) =>
      routeOrOlderPath(routes, subject.workspaceId, "sharing.grants.write", {
        route: () => shared.saveGrants(subject, grants, builtOn),
        olderTemplate: () =>
          transport.json(
            `${workspaceSharingPath(subject.workspaceId)}/grants`,
            {
              method: "PUT",
              headers: JSON_HEADERS,
              body: JSON.stringify({ grants }),
            },
          ),
        newerWorkspace: () =>
          newerWorkspaceSharingFailure(routes.gettingCurrent),
        notReached: (detail) =>
          sharingFailure(
            "WORKSPACE_UNREACHABLE",
            `Could not read this workspace's sharing state: ${detail}`,
          ),
      }),
  };
}
