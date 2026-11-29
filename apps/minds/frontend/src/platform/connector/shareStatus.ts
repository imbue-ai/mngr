import type { components } from "../../generated/connector";
import type { ClientResult } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";

export type ShareStatus = components["schemas"]["ShareStatusDocument"];

/** The state the connector keeps of a share. */
const ACTIVE_SHARE_STATE = "active";

/** Whether a share gives its workspace an address on the web now. */
export function isShareActive(share: ShareStatus): boolean {
  return share.state === ACTIVE_SHARE_STATE;
}

/** The share that gives a workspace its address on the web. */
export interface ConnectorShareStatus {
  /** The account's share of the workspace on `hostId`; a 404 when it has none. */
  get(hostId: string): Promise<ClientResult<ShareStatus>>;
}

export function createShareStatus(api: ConnectorApi): ConnectorShareStatus {
  return {
    get: (hostId) =>
      connectorResult(
        api.GET("/shares/{host_id}/status", {
          params: { path: { host_id: hostId } },
        }),
      ),
  };
}
