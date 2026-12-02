import type { ComputerDeviceGrants } from "../../computer/deviceGrants";
import type { DeviceGrantsWriteAnswer } from "../../machine/operations";
import { jsonPost, readAnswer } from "../../machine/sender";
import {
  isDeviceGrantsAnswer,
  isDeviceGrantsWriteAnswer,
} from "../../machine/shapes";
import type { ClientResult } from "../../result";
import { machineRoutePrefix } from "../machine/backendSender";
import type { DesktopTransport } from "../transport";

export function createDesktopDeviceGrants(
  transport: DesktopTransport,
): ComputerDeviceGrants {
  const grantsPath = (workspaceId: string): string =>
    `${machineRoutePrefix(workspaceId)}/device-grants`;
  const post = async (
    workspaceId: string,
    change: string,
    body: unknown,
  ): Promise<ClientResult<DeviceGrantsWriteAnswer>> =>
    readAnswer(
      await transport.json(
        `${grantsPath(workspaceId)}/${change}`,
        jsonPost(body),
      ),
      isDeviceGrantsWriteAnswer,
    );
  return {
    get: async (workspaceId) =>
      readAnswer(
        await transport.json(grantsPath(workspaceId)),
        isDeviceGrantsAnswer,
      ),
    sharePath: (workspaceId, share) => post(workspaceId, "share-path", share),
    stopSharingPath: (workspaceId, share) =>
      post(workspaceId, "stop-sharing-path", share),
    setOwnPermission: (workspaceId, change) =>
      post(workspaceId, "set-own-permission", change),
    setRouteAgreement: (workspaceId, agreement) =>
      post(workspaceId, "route-agreement", agreement),
  };
}
