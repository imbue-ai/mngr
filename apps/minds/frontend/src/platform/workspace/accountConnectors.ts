// Whether a workspace's agents load the connectors of the AI account each
// runs on (claude.ai connectors, ChatGPT apps), which reach services without
// the permissions granted in Imbue Studio. The workspace's chat app keeps the
// setting, and the workspace's own routes read and write it there. The
// workspace calls it its cloud connections; here that name is taken by the
// cloud credentials a provider is reached with.

import type { ClientResult } from "../result";
import {
  loginLapsedFailure,
  newerWorkspaceFailure,
  unreachedFailure,
} from "./refusals";
import type { WorkspaceRouteCall, WorkspaceRoutes } from "./routes";

/** The setting as it stands in the workspace. */
export interface AccountConnectorsSetting {
  is_enabled: boolean;
}

export interface WorkspaceAccountConnectors {
  get(workspaceId: string): Promise<ClientResult<AccountConnectorsSetting>>;
  /** Turn the connectors on or off, and answer the setting as it stands
   * afterwards. No agent is restarted: one that is running keeps what it
   * started with. Turning them off also ends the chat's own question about
   * them, so this is sent only for a flip the user made. */
  put(
    workspaceId: string,
    isEnabled: boolean,
  ): Promise<ClientResult<AccountConnectorsSetting>>;
}

const SETTING_PATH = "/api/workspace/cloud-connections";
// What the route answers when no app of the workspace holds a setting it can
// read: the workspace's chat app is from before it.
const HTTP_NOT_IMPLEMENTED = 501;

/** Why the setting could not be read or changed: the failure's `code`. */
export type AccountConnectorsFailureKind = "UNREACHABLE" | "UNSUPPORTED";

const FAILURE_SENTENCES: Record<AccountConnectorsFailureKind, string> = {
  // The workspace gave no usable answer: it is down, starting, or failing.
  UNREACHABLE:
    "Couldn't reach this workspace's connectors setting. Make sure it's running, then try again.",
  // The workspace is on a template from before the setting.
  UNSUPPORTED:
    "This workspace doesn't have a connectors setting yet. Update the workspace, then try again.",
};

function failure(
  kind: AccountConnectorsFailureKind,
  detail: string,
): ClientResult<AccountConnectorsSetting> {
  return unreachedFailure(FAILURE_SENTENCES[kind], kind, detail);
}

/** The setting out of a call of either route, or which failure the call is. */
function settingFromCall(
  routes: WorkspaceRoutes,
  call: WorkspaceRouteCall<
    Partial<Record<keyof AccountConnectorsSetting, unknown>>
  >,
): ClientResult<AccountConnectorsSetting> {
  if (call.isLoginLapsed) return loginLapsedFailure();
  switch (call.reach) {
    case "NOT_SERVED":
      return failure("UNSUPPORTED", "the workspace has no such route");
    case "NEWER_WORKSPACE":
      return newerWorkspaceFailure(routes.gettingCurrent);
    case "NOT_REACHED":
      return failure("UNREACHABLE", call.failureDetail);
    case "FAILED":
      return failure(
        call.status === HTTP_NOT_IMPLEMENTED ? "UNSUPPORTED" : "UNREACHABLE",
        call.failureDetail,
      );
    case "SERVED": {
      if (call.refusal !== null)
        return failure("UNREACHABLE", call.refusal.detail);
      const isEnabled = call.answer?.is_enabled;
      if (typeof isEnabled !== "boolean")
        return failure(
          "UNREACHABLE",
          "the workspace's answer could not be read",
        );
      return { ok: true, status: 200, body: { is_enabled: isEnabled } };
    }
  }
}

export function createAccountConnectors(
  routes: WorkspaceRoutes,
): WorkspaceAccountConnectors {
  return {
    get: async (workspaceId) =>
      settingFromCall(
        routes,
        await routes.call(workspaceId, {
          operation: "cloud_connections.read",
          method: "GET",
          path: SETTING_PATH,
        }),
      ),
    put: async (workspaceId, isEnabled) =>
      settingFromCall(
        routes,
        await routes.call(workspaceId, {
          operation: "cloud_connections.write",
          method: "PUT",
          path: SETTING_PATH,
          body: { is_enabled: isEnabled },
        }),
      ),
  };
}
