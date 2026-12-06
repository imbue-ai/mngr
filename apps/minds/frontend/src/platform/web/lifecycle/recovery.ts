// Getting a workspace that does not answer to answer again, on the web.
//
// What is wrong is one of three things: its machine is stopped, its machine
// runs and the workspace does not answer, or the workspace cannot be acted on
// from here. A stopped machine is started, and one that does not answer is
// restarted, both through the connector alone.
//
// The answer is in the shape the recovery page reads, which is the desktop
// backend's: `health`, `is_host_offline` and `recovery_kind` say which of the
// three it is, and a workspace that cannot be acted on from here is reported
// as one whose provider cannot be reached, with the reason as its sentence.

import type { RecoveryKind } from "../../../models/health";
import type {
  LifecycleRecovery,
  RecoveryEnd,
  RecoveryStep,
} from "../../lifecycle/recovery";
import { MACHINE_RUNNING, MACHINE_STARTING } from "../../connector/machines";
import type { Operation } from "../../lifecycle/operation";
import type { ClientResult, JsonObject } from "../../result";
import type {
  LifecycleContext,
  MachineRunEnd,
  MachineRunStep,
} from "./context";
import {
  isImbueCloudRecord,
  ownCloudLabelOf,
} from "../account/workspaceRecords";
import type { WorkspaceRecord } from "../account/workspaceRecords";
import { connectorRefusal, recordRefusal, refused } from "./failures";
import { mappedOperation, runOperation } from "./runningOperation";
import { NO_MACHINE_SENTENCE } from "./workspaces";
import type { MachineRuns } from "./workspaces";

const HEALTHY = "healthy";
const STUCK = "stuck";
const RECOVERING = "recovering";
const RECOVERY_FAILED = "recovery_failed";
const HTTP_NOT_FOUND = 404;
const ACTIVE_STATE = "active";

const NO_RECOVERY_SENTENCE = "No recovery is running on this workspace.";
const UNNAMED_COMPUTER = "another computer";

/** What is said of a workspace a desktop runs itself that does not answer:
 * the web has no machine of it to start. One on a cloud account of the
 * user's own is on no computer, and the desktop app is what starts it. */
export function runsElsewhereSentence(record: WorkspaceRecord): string {
  const ownCloud = ownCloudLabelOf(record);
  if (ownCloud !== null)
    return `This workspace runs on your ${ownCloud} account and is not answering. If it is stopped, start it from the Imbue Studio desktop app.`;
  return `This workspace runs on ${record.device_label || UNNAMED_COMPUTER}, which is not answering. Make sure that computer is on and Imbue Studio is running on it.`;
}

interface FailedRecovery {
  readonly kind: RecoveryKind;
  readonly error: string;
}

function recoveryEndOf(
  result: ClientResult<MachineRunEnd>,
): ClientResult<RecoveryEnd> {
  return result;
}

export function createWebRecovery(
  context: LifecycleContext,
  runs: MachineRuns,
): LifecycleRecovery {
  const { machines, records, reach } = context.deps;
  // workspace id -> the recovery this tab ran last that did not succeed.
  const failedRecoveries = new Map<string, FailedRecovery>();

  /** The recovery this tab is running on the workspace, and its kind. */
  function recoveryUnderWayOn(workspaceId: string): {
    kind: RecoveryKind;
    operation: Operation<MachineRunStep, MachineRunEnd>;
  } | null {
    const restart = context.underWay(workspaceId, "restart");
    if (restart !== null) return { kind: "restart", operation: restart };
    const start = context.underWay(workspaceId, "start");
    return start === null ? null : { kind: "start", operation: start };
  }

  function followed(
    workspaceId: string,
    kind: RecoveryKind,
    operation: Operation<MachineRunStep, MachineRunEnd>,
  ): Operation<RecoveryStep, RecoveryEnd> {
    failedRecoveries.delete(workspaceId);
    void operation.result.then((result) => {
      if (result.ok && result.body.outcome === "failed")
        failedRecoveries.set(workspaceId, { kind, error: result.body.error });
    });
    return mappedOperation<RecoveryStep, MachineRunEnd, RecoveryEnd>(
      operation,
      recoveryEndOf,
    );
  }

  /** The state in the shape the recovery page reads, healthy but for `fields`. */
  function infoOf(
    workspaceId: string,
    workspaceName: string,
    fields: JsonObject,
  ): ClientResult<JsonObject> {
    return {
      ok: true,
      status: 200,
      body: {
        agent_id: workspaceId,
        workspace_name: workspaceName,
        health: HEALTHY,
        health_error: "",
        recovery_kind: null,
        recovery_failure_cause: null,
        ssh_command: "",
        is_host_offline: false,
        device_environment: "NONE",
        is_backend_unreachable: false,
        provider_label: "",
        unreachable_reason: "",
        unreachable_remediation: "",
        is_access_rejected: false,
        is_device_cannot_connect: false,
        device_error_detail: "",
        ...fields,
      },
    };
  }

  /** What a workspace that did not answer as its owner comes to where
   * nothing can be done about it from here: one that cannot be reached, with
   * why. The page words a rejected access in the reason's own sentence, and
   * does not go on asking as it does for a passing fault. */
  function notActedOn(reason: string, isRejected: boolean): JsonObject {
    return {
      health: STUCK,
      is_backend_unreachable: true,
      is_access_rejected: isRejected,
      unreachable_reason: reason,
    };
  }

  /** The state of a workspace the connector lists no machine for. One a
   * desktop runs itself is listed where that desktop gave it web access, and
   * has nothing here to start or restart: it answers, or it cannot be acted
   * on from here. Any other is a workspace the account holds nothing of. */
  async function stateWithoutMachine(
    workspaceId: string,
  ): Promise<ClientResult<JsonObject>> {
    const listed = await records.list();
    if (!listed.ok) return recordRefusal(listed.failure);
    const record = listed.value.find(
      (each) =>
        each.agent_id === workspaceId &&
        each.state === ACTIVE_STATE &&
        !isImbueCloudRecord(each),
    );
    if (record === undefined)
      return refused(HTTP_NOT_FOUND, NO_MACHINE_SENTENCE);
    const name =
      context.deps.workspaceNameOf?.(workspaceId) ?? record.display_name;
    const reached = await reach.ensureOwner(workspaceId);
    if (reached.isOwner) return infoOf(workspaceId, name, {});
    return infoOf(
      workspaceId,
      name,
      reached.state === "NOT_ANSWERING"
        ? notActedOn(runsElsewhereSentence(record), false)
        : notActedOn(reached.detail, true),
    );
  }

  return {
    async state(workspaceAnyId) {
      const found = await machines.find(workspaceAnyId);
      if (!found.ok) return connectorRefusal(found);
      const machine = found.body;
      if (machine === null) return stateWithoutMachine(workspaceAnyId);
      const workspaceId = machine.agent_id;
      const info = (fields: JsonObject): ClientResult<JsonObject> =>
        infoOf(
          workspaceId,
          context.deps.workspaceNameOf?.(workspaceId) ?? machine.host_name,
          fields,
        );
      const isOffline =
        machine.status !== MACHINE_RUNNING &&
        machine.status !== MACHINE_STARTING;
      const underWay = recoveryUnderWayOn(workspaceId);
      if (underWay !== null)
        return info({
          health: RECOVERING,
          recovery_kind: underWay.kind,
          is_host_offline: isOffline,
        });
      // A machine another tab or another client is starting.
      if (machine.status === MACHINE_STARTING)
        return info({ health: RECOVERING, recovery_kind: "start" });
      const failed = failedRecoveries.get(workspaceId);
      // A stopped machine has nothing wrong with it: it reads as offline,
      // which is what a start is offered for.
      if (isOffline)
        return info(
          failed === undefined
            ? { is_host_offline: true }
            : {
                is_host_offline: true,
                health: RECOVERY_FAILED,
                health_error: failed.error,
                recovery_kind: failed.kind,
              },
        );
      const reached = await reach.ensureOwner(workspaceId);
      if (reached.isOwner) {
        failedRecoveries.delete(workspaceId);
        return info({});
      }
      if (reached.state !== "NOT_ANSWERING")
        return info(notActedOn(reached.detail, true));
      return info(
        failed === undefined
          ? { health: STUCK }
          : {
              health: RECOVERY_FAILED,
              health_error: failed.error,
              recovery_kind: failed.kind,
            },
      );
    },

    async recover(workspaceId, kind, options) {
      const begun =
        kind === "start"
          ? await runs.start(workspaceId, options)
          : await runs.restart(workspaceId, options);
      return begun.ok
        ? { ...begun, body: followed(workspaceId, kind, begun.body) }
        : begun;
    },

    recoveryUnderWay(workspaceId, options) {
      const underWay = recoveryUnderWayOn(workspaceId);
      if (underWay !== null)
        return followed(workspaceId, underWay.kind, underWay.operation);
      // A recovery this tab is not running is another tab's or another
      // client's start, which is followed by what the connector says of the
      // machine. With no machine coming up there is nothing to follow.
      return runOperation<RecoveryStep, RecoveryEnd>(
        workspaceId,
        "running",
        async () => {
          const start = await runs.startUnderWay(workspaceId, options);
          return start === null
            ? {
                ok: true,
                status: 200,
                body: { outcome: "declined", reason: NO_RECOVERY_SENTENCE },
              }
            : start.result;
        },
        (result) => (result.ok ? result.body.outcome : "failed"),
      );
    },
  };
}
