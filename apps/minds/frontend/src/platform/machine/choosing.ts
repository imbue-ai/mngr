// Which of two senders a machine's operation goes through: the machine's
// doorway when its status names the operation, and the platform's other
// path otherwise. The desktop's other path is its backend, which carries the
// operation out for a machine that runs no doorway, or whose doorway does not
// name it. A platform with no backend has none, and refuses the operation
// there (`web/machine/client.ts`).
//
// A machine's status is read the first time a page, or the read of its
// workspace's update row, needs the machine, and kept for as long as the
// window lives, and so is the answer of a machine that runs no doorway. A machine moved between generations is followed either
// way. When an operation its status named turns out not to be served, the
// status is read again and the operation sent once more by what it then says.
// When the other path answers that the machine's doorway makes the change,
// the status is read again and the operation sent to the doorway once it
// names it.
//
// What a page reads of the status beside the operations may change while the
// window lives: a doorway whose agent listener is not serving keeps trying to
// bring it up. So a kept status that says so is read again each time a page
// asks for it. A workspace's update can replace the doorway under it, which
// may then name operations the one before did not. So a kept status that
// names another version of the machine's software than a read of the
// machine's update answers is dropped (`dropStatusOfAnotherVersion`), and
// the next ask reads it again.
//
// CLEANUP: delete the choice between the two senders (`choose` and what it
// sends through `viaOther`) with the desktop's `createBackendSender`, in
// phase 14 of specs/web-desktop-consolidation/spec.md: every operation then
// goes to the doorway, and one a doorway does not name is refused. The kept
// status stays, for `keptStatus`, which a page reads a doorway's agent
// listener from.

import type { ClientResult, RequestResult } from "../result";
import { AGENT_LISTENER_NOT_SERVING } from "./doorway";
import type { DoorwayStatus, MachineDoorway } from "./doorway";
import type { OperationName } from "./operations";
import { refusalCodeOf } from "./sender";
import type { OperationSender } from "./sender";

const NO_DOORWAY_CODE = "NO_DOORWAY";
const NOT_FOUND_CODE = "NOT_FOUND";
const OPERATION_OWNED_BY_MACHINE_CODE = "OPERATION_OWNED_BY_MACHINE";

/** What was read of a machine's doorway. */
interface ReadStatus {
  answer: ClientResult<DoorwayStatus>;
  /** The operations it serves (none for a machine that runs no doorway), or
   * null when it could not be asked. */
  operations: ReadonlySet<string> | null;
}

/** An operation sender that chooses by a machine's status, and the status it chose by. */
export interface ChoosingSender extends OperationSender {
  keptStatus: MachineDoorway["keptStatus"];
  /** Drop the kept status of a machine that answered `installedVersion` as
   * the version of its software, when the status names another. */
  dropStatusOfAnotherVersion(
    workspaceId: string,
    installedVersion: string,
  ): void;
}

/** Whether an answer says the doorway does not serve an operation its status named. */
function isNotServed(result: RequestResult): boolean {
  if (result.ok) return false;
  const code = refusalCodeOf(result);
  if (code === NO_DOORWAY_CODE || code === NOT_FOUND_CODE) return true;
  // A doorway from before the operations answers a path it does not know
  // without a code of this set.
  return result.status === 404 && code === null;
}

export function createChoosingSender(
  doorway: Pick<MachineDoorway, "status">,
  viaDoorway: OperationSender,
  viaOther: OperationSender,
): ChoosingSender {
  const kept = new Map<string, Promise<ReadStatus>>();
  /** What each reading of `kept` that has been answered was answered with. */
  const answered = new WeakMap<Promise<ReadStatus>, ReadStatus>();

  async function readStatus(workspaceId: string): Promise<ReadStatus> {
    const answer = await doorway.status(workspaceId);
    if (answer.ok)
      return { answer, operations: new Set(answer.body.operations) };
    const isWithoutDoorway = refusalCodeOf(answer) === NO_DOORWAY_CODE;
    return { answer, operations: isWithoutDoorway ? new Set() : null };
  }

  function statusOf(workspaceId: string): Promise<ReadStatus> {
    const held = kept.get(workspaceId);
    if (held !== undefined) return held;
    const reading = readStatus(workspaceId);
    kept.set(workspaceId, reading);
    // A machine that could not be asked is asked again by the next operation.
    void reading.then((status) => {
      answered.set(reading, status);
      if (status.operations === null && kept.get(workspaceId) === reading)
        kept.delete(workspaceId);
    });
    return reading;
  }

  /** The status as it stands now that `seen` turned out not to hold. */
  function readAgain(
    workspaceId: string,
    seen: Promise<ReadStatus>,
  ): Promise<ReadStatus> {
    // Another operation may have read it again meanwhile, and that reading is shared.
    if (kept.get(workspaceId) === seen) kept.delete(workspaceId);
    return statusOf(workspaceId);
  }

  async function choose(
    workspaceId: string,
    operation: OperationName,
    send: (sender: OperationSender) => Promise<RequestResult>,
  ): Promise<RequestResult> {
    const reading = statusOf(workspaceId);
    const status = await reading;
    if (status.operations === null) return status.answer;
    if (!status.operations.has(operation)) {
      const refusal = await send(viaOther);
      if (refusalCodeOf(refusal) !== OPERATION_OWNED_BY_MACHINE_CODE)
        return refusal;
      const fresh = await readAgain(workspaceId, reading);
      if (fresh.operations === null) return fresh.answer;
      return fresh.operations.has(operation) ? send(viaDoorway) : refusal;
    }
    const result = await send(viaDoorway);
    if (!isNotServed(result)) return result;
    const fresh = await readAgain(workspaceId, reading);
    if (fresh.operations === null) return fresh.answer;
    return send(fresh.operations.has(operation) ? viaDoorway : viaOther);
  }

  async function keptStatus(
    workspaceId: string,
  ): Promise<ClientResult<DoorwayStatus>> {
    const holding = kept.get(workspaceId);
    // A reading that is answered only now is as current as a new one.
    const wasAnswered = holding !== undefined && answered.has(holding);
    const held = await statusOf(workspaceId);
    const isListenerDown =
      held.answer.ok &&
      held.answer.body.agent_listener.state === AGENT_LISTENER_NOT_SERVING;
    if (!wasAnswered || !isListenerDown) return held.answer;
    // Another caller may have read it again meanwhile, and that reading is shared.
    if (kept.get(workspaceId) === holding) kept.delete(workspaceId);
    return (await statusOf(workspaceId)).answer;
  }

  return {
    keptStatus,
    dropStatusOfAnotherVersion: (workspaceId, installedVersion) => {
      const holding = kept.get(workspaceId);
      // A reading still on its way is no older than the answer that named the version.
      const held = holding === undefined ? undefined : answered.get(holding);
      if (held === undefined || !held.answer.ok) return;
      const keptVersion = held.answer.body.package_version;
      if (typeof keptVersion === "string" && keptVersion !== installedVersion)
        kept.delete(workspaceId);
    },
    read: (workspaceId, operation) =>
      choose(workspaceId, operation, (sender) =>
        sender.read(workspaceId, operation),
      ),
    send: (workspaceId, operation, body, options) =>
      choose(workspaceId, operation, (sender) =>
        sender.send(workspaceId, operation, body, options),
      ),
  };
}
