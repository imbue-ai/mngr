import type { ClientResult } from "../result";
import type {
  ServicesRegisterAnswer,
  ServicesRegisterBody,
  ServicesRemoveBody,
  SnapshotAnswer,
} from "./operations";
import { readAnswer } from "./sender";
import type { OperationSender } from "./sender";
import { isServicesRegisterAnswer, isSnapshotAnswer } from "./shapes";

/** The services a workspace's machine registered itself. */
export interface MachineServices {
  /** Register a service the catalog does not ship. Registering one the
   * machine already has, described the same way, succeeds. */
  register(
    workspaceId: string,
    service: ServicesRegisterBody,
  ): Promise<ClientResult<ServicesRegisterAnswer>>;
  /** Remove a registered service that no account is stored for. */
  remove(
    workspaceId: string,
    service: ServicesRemoveBody,
  ): Promise<ClientResult<SnapshotAnswer>>;
}

export function createMachineServices(sender: OperationSender): MachineServices {
  return {
    register: async (workspaceId, service) =>
      readAnswer(
        await sender.send(workspaceId, "services.register", service),
        isServicesRegisterAnswer,
      ),
    remove: async (workspaceId, service) =>
      readAnswer(
        await sender.send(workspaceId, "services.remove", service),
        isSnapshotAnswer,
      ),
  };
}
