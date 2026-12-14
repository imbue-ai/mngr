import type { components } from "../../generated/connector";
import type { ClientResult } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";

export type MyReferrals = components["schemas"]["MyReferrals"];

/** The account's referrals: the link it shares to let people skip the
 * signup-code waitlist, and its requests for more (specs/studio-referrals/spec.md). */
export interface ConnectorReferrals {
  get(): Promise<ClientResult<MyReferrals>>;
  /** Record that the account opened its referrals, which ends the menu bar's notice. */
  markSeen(): Promise<ClientResult<MyReferrals>>;
  /** Ask staff for referrals, saying how many and an optional note; asking again while a request is open changes nothing. */
  requestMore(
    note: string,
    requestedReferrals: number,
  ): Promise<ClientResult<MyReferrals>>;
}

export function createReferrals(api: ConnectorApi): ConnectorReferrals {
  return {
    get: () => connectorResult(api.GET("/accounts/me/referrals")),
    markSeen: () => connectorResult(api.POST("/accounts/me/referrals/seen")),
    requestMore: (note, requestedReferrals) =>
      connectorResult(
        api.POST("/accounts/me/referrals/requests", {
          body: { note, requested_referrals: requestedReferrals },
        }),
      ),
  };
}
