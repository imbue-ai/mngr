import type {
  DeviceGrantsAnswer,
  DeviceGrantsWriteAnswer,
  RouteAgreementBody,
  SetOwnPermissionBody,
  SharePathBody,
  StopSharingPathBody,
} from "../machine/operations";
import type { ClientResult } from "../result";

/** What a workspace may use of this computer and of the app: the paths it
 * shares, the commands it runs, the Studio API, and the services whose
 * requests it sends out.
 *
 * This computer keeps these grants itself for a workspace whose machine
 * leaves them to each computer, and then a write answers the computer's own
 * list. For any other machine they are part of the machine's policy: `get`
 * answers no list, and a write answers the machine's snapshot where the
 * backend has it. A write that answers neither is followed by a read of both. */
export interface ComputerDeviceGrants {
  /** The grants this computer keeps for the workspace. */
  get(workspaceId: string): Promise<ClientResult<DeviceGrantsAnswer>>;
  /** Share a path of this computer, or change the access on one already shared. */
  sharePath(
    workspaceId: string,
    share: SharePathBody,
  ): Promise<ClientResult<DeviceGrantsWriteAnswer>>;
  stopSharingPath(
    workspaceId: string,
    share: StopSharingPathBody,
  ): Promise<ClientResult<DeviceGrantsWriteAnswer>>;
  setOwnPermission(
    workspaceId: string,
    change: SetOwnPermissionBody,
  ): Promise<ClientResult<DeviceGrantsWriteAnswer>>;
  /** Agree, or stop agreeing, to send one service's requests out. An
   * agreement lets nothing through by itself: the machine's route has to
   * name this computer too. */
  setRouteAgreement(
    workspaceId: string,
    agreement: RouteAgreementBody,
  ): Promise<ClientResult<DeviceGrantsWriteAnswer>>;
}
