import type { components } from "../../generated/connector";
import type { ClientResult } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";
import { connectorFailureOf } from "./failure";

export type ShareInvitation = components["schemas"]["InviteRequest"];
export type ShareInvited = components["schemas"]["InviteResponse"];
export type ShareInvitationOutcomes =
  components["schemas"]["InvitationOutcomesResponse"];
export type MobileAccessLink = components["schemas"]["MobileAccessLinkBody"];
export type MobileAccessLinkSent =
  components["schemas"]["MobileAccessLinkResponse"];

/** Inviting the people a workspace's grants name, under the account that
 * shares it. `hostId` names the share. */
export interface ConnectorShareInvitations {
  /** Email one grantee an invitation: the account or the address the
   * invitation names, to the whole workspace or to the one app it names. */
  invite(
    hostId: string,
    invitation: ShareInvitation,
  ): Promise<ClientResult<ShareInvited>>;
  /** What the granter may learn of each invitation: sent, could not be sent,
   * or joined. */
  outcomes(hostId: string): Promise<ClientResult<ShareInvitationOutcomes>>;
  /** Email the signed-in account the link to the workspace, or to the one app
   * the link and the name are of. */
  sendMobileAccessLink(
    hostId: string,
    link: MobileAccessLink,
  ): Promise<ClientResult<MobileAccessLinkSent>>;
}

export function createShareInvitations(
  api: ConnectorApi,
): ConnectorShareInvitations {
  return {
    invite: (hostId, invitation) =>
      connectorResult(
        api.POST("/shares/{host_id}/invitations", {
          params: { path: { host_id: hostId } },
          body: invitation,
        }),
      ),
    outcomes: (hostId) =>
      connectorResult(
        api.GET("/shares/{host_id}/invitation-outcomes", {
          params: { path: { host_id: hostId } },
        }),
      ),
    sendMobileAccessLink: (hostId, link) =>
      connectorResult(
        api.POST("/shares/{host_id}/mobile-access-link", {
          params: { path: { host_id: hostId } },
          body: link,
        }),
      ),
  };
}

/** The connector's refusal of an invitation whose grant it has not been
 * told of yet. */
const GRANTS_OUT_OF_DATE_CODE = "grants_out_of_date";

/** Invite, and when the connector does not yet hold the grant the invitation
 * is for, have `sendGrants` send it the workspace's grants and invite once
 * more. */
export async function inviteAfterSendingGrants(
  invite: () => Promise<ClientResult<ShareInvited>>,
  sendGrants: () => Promise<unknown>,
): Promise<ClientResult<ShareInvited>> {
  const first = await invite();
  if (first.ok || connectorFailureOf(first).code !== GRANTS_OUT_OF_DATE_CODE)
    return first;
  await sendGrants();
  return invite();
}
