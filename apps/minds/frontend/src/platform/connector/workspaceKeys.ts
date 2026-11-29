import type { components } from "../../generated/connector";
import { TextResponseBody } from "../result";
import type { ClientResult, RequestOutcome } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";

export type WorkspaceKey = components["schemas"]["CreateKeyResponse"];

/** The AI key a workspace's agents spend the account's budget with. */
export interface ConnectorWorkspaceKeys {
  /** Create the workspace's key, replacing one it already has: credentials
   * issued for the workspace before stop working. */
  mint(workspaceId: string): Promise<ClientResult<WorkspaceKey>>;
}

export function createWorkspaceKeys(api: ConnectorApi): ConnectorWorkspaceKeys {
  return {
    mint: (workspaceId) =>
      connectorResult(
        api.POST("/keys/workspace-mint", {
          body: { workspace_id: workspaceId },
        }),
      ),
  };
}

const UNKNOWN_WORKSPACE_STATUS = 403;
const UNKNOWN_WORKSPACE_DETAIL = "No active workspace record for this workspace";

/** Whether a failed mint is the connector saying it holds no active record of
 * the workspace under the account, which it does for a workspace whose record
 * has not reached it yet. */
export function isUnknownWorkspaceRefusal(outcome: RequestOutcome): boolean {
  if (
    outcome.answeredBy !== "upstream" ||
    outcome.status !== UNKNOWN_WORKSPACE_STATUS
  )
    return false;
  const body = outcome.body;
  return (
    body !== null &&
    !(body instanceof TextResponseBody) &&
    body["detail"] === UNKNOWN_WORKSPACE_DETAIL
  );
}
