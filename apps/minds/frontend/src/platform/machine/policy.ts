import type { ClientResult } from "../result";
import type {
  MaybeSnapshotAnswer,
  PolicyGrantBody,
  PolicyRevokeBody,
  PolicyRouteBody,
  PolicyToggleBody,
  SnapshotAnswer,
} from "./operations";
import { readAnswer } from "./sender";
import type { OperationSender } from "./sender";
import { isMaybeSnapshotAnswer, isSnapshotAnswer } from "./shapes";

/** What the accounts of a workspace's machine may be used for. */
export interface MachinePolicy {
  /** Set what one account may do within one scope, in place of what it held. */
  grant(
    workspaceId: string,
    grant: PolicyGrantBody,
  ): Promise<ClientResult<SnapshotAnswer>>;
  toggle(
    workspaceId: string,
    change: PolicyToggleBody,
  ): Promise<ClientResult<SnapshotAnswer>>;
  /** Remove every grant of one account of one service, and leave the account stored. */
  revoke(
    workspaceId: string,
    account: PolicyRevokeBody,
  ): Promise<ClientResult<SnapshotAnswer>>;
  /** Set where one service's requests leave from. A machine sets the route
   * alone: a computer the route names has to have agreed to send the
   * service's requests out (`computer.deviceGrants.setRouteAgreement`). The
   * backend, which sets it for a machine that does not, writes that
   * computer's part with it, and answers no snapshot where it holds none. */
  route(
    workspaceId: string,
    route: PolicyRouteBody,
  ): Promise<ClientResult<MaybeSnapshotAnswer>>;
}

export function createMachinePolicy(sender: OperationSender): MachinePolicy {
  return {
    grant: async (workspaceId, grant) =>
      readAnswer(
        await sender.send(workspaceId, "policy.grant", grant),
        isSnapshotAnswer,
      ),
    toggle: async (workspaceId, change) =>
      readAnswer(
        await sender.send(workspaceId, "policy.toggle", change),
        isSnapshotAnswer,
      ),
    revoke: async (workspaceId, account) =>
      readAnswer(
        await sender.send(workspaceId, "policy.revoke", account),
        isSnapshotAnswer,
      ),
    route: async (workspaceId, route) =>
      readAnswer(
        await sender.send(workspaceId, "policy.route", route),
        isMaybeSnapshotAnswer,
      ),
  };
}
