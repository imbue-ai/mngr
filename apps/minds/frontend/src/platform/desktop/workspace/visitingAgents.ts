import type { WorkspaceRoutes } from "../../workspace/routes";
import { unlessNewerWorkspace } from "../../workspace/sharingFailures";
import type { WorkspaceVisitingAgents } from "../../workspace/visitingAgents";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";
import { workspaceSharingPath } from "./sharing";

/** A workspace's visiting agents on the desktop: the backend runs the
 * workspace's own program for each, since the share gateway whose routes
 * serve them answers at the workspace's share address alone and the local
 * forward does not reach it. An invite gives the workspace an address on the
 * web first when it has none. */
export function createDesktopVisitingAgents(
  transport: DesktopTransport,
  routes: WorkspaceRoutes,
): WorkspaceVisitingAgents {
  return {
    list: (workspaceId) =>
      unlessNewerWorkspace(routes, workspaceId, () =>
        transport.json(`${workspaceSharingPath(workspaceId)}/agents`),
      ),
    invite: (workspaceId, scope) =>
      unlessNewerWorkspace(routes, workspaceId, () =>
        transport.json(`${workspaceSharingPath(workspaceId)}/agents/invites`, {
          method: "POST",
          headers: JSON_HEADERS,
          body: JSON.stringify({ scope }),
        }),
      ),
    revoke: (workspaceId, agentId) =>
      unlessNewerWorkspace(routes, workspaceId, () =>
        transport.json(
          `${workspaceSharingPath(workspaceId)}/agents/${segment(agentId)}`,
          { method: "DELETE" },
        ),
      ),
    editApps: (workspaceId, agentId, change) =>
      unlessNewerWorkspace(routes, workspaceId, () =>
        transport.json(
          `${workspaceSharingPath(workspaceId)}/agents/${segment(agentId)}`,
          {
            method: "PATCH",
            headers: JSON_HEADERS,
            body: JSON.stringify({
              add_apps: change.addApps,
              remove_apps: change.removeApps,
            }),
          },
        ),
      ),
    listInvites: (workspaceId) =>
      unlessNewerWorkspace(routes, workspaceId, () =>
        transport.json(`${workspaceSharingPath(workspaceId)}/agents/invites`),
      ),
    cancelInvite: (workspaceId, inviteId) =>
      unlessNewerWorkspace(routes, workspaceId, () =>
        transport.json(
          `${workspaceSharingPath(workspaceId)}/agents/invites/${segment(inviteId)}`,
          { method: "DELETE" },
        ),
      ),
  };
}
