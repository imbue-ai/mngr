// Whether the web is open to the signed-in account: the connector refuses it
// while a desktop the account was used from recently is older than the
// release the web needs every computer of the account to run, and refuses an
// account from before it recorded desktops until one of them has been seen
// on such a release.

import type { components } from "../../generated/connector";
import type { ClientResult } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";

export type AccountWebAccess = components["schemas"]["AccountWebAccess"];
export type BlockingDesktopClient =
  components["schemas"]["BlockingDesktopClient"];

/** The connector's gate on the account's desktops. */
export interface ConnectorWebAccess {
  /** Whether the web is open to the account, and which of its desktops stand
   * in the way when it is not. */
  read(): Promise<ClientResult<AccountWebAccess>>;
}

export function createWebAccessCheck(api: ConnectorApi): ConnectorWebAccess {
  return {
    read: () => connectorResult(api.GET("/account/web-access")),
  };
}
