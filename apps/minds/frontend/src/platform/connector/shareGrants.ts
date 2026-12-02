import type { components } from "../../generated/connector";
import type { ClientResult } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";

export type ShareGrantsPush = components["schemas"]["ShareGrantsPushRequest"];
export type ShareGrantsPushed = components["schemas"]["ShareGrantsPushResponse"];

/** A workspace's grants as the connector holds them: its own copy, from
 * which it makes invitations and each grantee's list of what is shared with
 * them. The workspace's own document stays what admits anyone. */
export interface ConnectorShareGrants {
  /** Replace the connector's copy of the grants of the workspace on `hostId`,
   * and answer the share, each invitation's outcome and each granted
   * account's record. Refused while the workspace has no address on the web. */
  push(
    hostId: string,
    push: ShareGrantsPush,
  ): Promise<ClientResult<ShareGrantsPushed>>;
}

export function createShareGrants(api: ConnectorApi): ConnectorShareGrants {
  return {
    push: (hostId, push) =>
      connectorResult(
        api.PUT("/shares/{host_id}/grants", {
          params: { path: { host_id: hostId } },
          body: push,
        }),
      ),
  };
}
