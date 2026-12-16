// The connector client on the desktop. Every group of its methods reaches
// the connector through the account's pass-through; the ones about shares
// also ask the local backend for what only this computer knows or does.

import type { ConnectorClient } from "../../connector/client";
import { createConnectorSharedMethods } from "../../connector/shared";
import { connectorFetcher } from "../transport";
import type { DesktopTransport } from "../transport";
import { createDesktopSharedWithMe } from "./sharedWithMe";
import { createDesktopShares } from "./shares";

export function createDesktopConnectorClient(
  transport: DesktopTransport,
  accountId: string,
): ConnectorClient {
  return {
    ...createConnectorSharedMethods(connectorFetcher(transport.raw, accountId)),
    // The desktop app's gate decides from what each computer keeps.
    clientPermissions: null,
    sharedWithMe: createDesktopSharedWithMe(transport, accountId),
    shares: createDesktopShares(transport, accountId),
  };
}
