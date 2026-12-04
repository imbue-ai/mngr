// What a request's dialog is drawn from. A request for a computer's own
// feature comes with its dialog's content, as the backend computes it. A
// request for a third-party service comes bare, and its dialog is built here
// in the front end from the machine's snapshot and catalog, so those are read
// with it.
//
// Where the request's verdict is recorded comes with the request: a machine
// that keeps its requests itself records it, and any other machine's are
// kept by the user's computer.

import type { ThisComputer } from "../machine/thisComputer";
import { LOAD_PERMISSIONS, machineFailure } from "../machine/wording";
import type { MachineFailure } from "../machine/wording";
import type { PlatformAdapter } from "../platform/adapter";
import { THIRD_PARTY_REQUEST_KINDS } from "../platform/machine/operations";
import type { OperationName, PermissionRequest } from "../platform/machine/operations";
import { refusalCodeOf } from "../platform/machine/sender";
import type { JsonObject } from "../platform/result";
import { readMachineState, readThisComputer } from "./machineState";
import type { MachineState } from "./machineState";

/** A request that is still pending, and where its verdict is recorded. */
interface PendingRequest {
  request: PermissionRequest;
  /** Whether the workspace's machine keeps the request, and so records its
   * verdict itself and leaves telling the agent to whoever answered. */
  isKeptOnMachine: boolean;
}

export type RequestMaterial =
  /** A request for a third-party service, with the machine it would change.
   * `isLimitedGrantServed` says the machine can grant it for a number of
   * requests, which is what "Allow once" asks of it. */
  | ({
      kind: "THIRD_PARTY";
      state: MachineState;
      thisComputer: ThisComputer;
      isLimitedGrantServed: boolean;
    } & PendingRequest)
  /** A request for a computer's own feature, with its dialog's content.
   * `otherDeviceIds` names the computers it was addressed to when this one is
   * none of them, and is null for a request this computer may approve.
   * `isClientWithoutComputer` says the request was read on a client with no
   * computer, which can approve none of them, whichever computers it names. */
  | ({
      kind: "COMPUTER";
      detail: JsonObject | null;
      otherDeviceIds: readonly string[] | null;
      isClientWithoutComputer: boolean;
    } & PendingRequest)
  /** A request for a third-party service whose machine could not be read. */
  | ({ kind: "MACHINE_UNREADABLE"; failure: MachineFailure } & PendingRequest)
  /** A request that can no longer be answered. */
  | { kind: "UNAVAILABLE"; message: string };

/** A request that could not be read: no answer came, or the read was
 * refused with something other than that the request is gone. `failure` is
 * how that reads. */
export class UnreadableRequestError extends Error {
  readonly failure: MachineFailure;

  constructor(requestId: string, failure: MachineFailure) {
    super(`The request ${requestId} could not be read.`);
    this.failure = failure;
  }
}

/** What a request that is no longer pending is refused with: one its
 * machine keeps no more, or one that already has its verdict. */
const GONE_REQUEST_CODES: ReadonlySet<string> = new Set(["UNKNOWN_REQUEST", "REQUEST_RESOLVED"]);

function isThirdPartyRequest(request: PermissionRequest): boolean {
  return (THIRD_PARTY_REQUEST_KINDS as readonly string[]).includes(request.kind);
}

const GONE_MESSAGE = "It may have expired, or it was opened from an old link.";

const GRANT_LIMITED_OPERATION: OperationName = "requests.grant-limited";

/** Whether the machine that keeps a request grants one for a number of
 * requests. A machine whose status cannot be read is taken not to: the
 * dialog then offers the approval every machine takes. */
async function readIsLimitedGrantServed(
  platform: PlatformAdapter,
  workspaceId: string,
  isKeptOnMachine: boolean,
): Promise<boolean> {
  if (!isKeptOnMachine) return false;
  const status = await platform.machine.doorway.keptStatus(workspaceId);
  return status.ok && status.body.operations.includes(GRANT_LIMITED_OPERATION);
}

/** Read one request and what its dialog is drawn from.
 *
 * A request its machine says is gone is shown as no longer available. Throws
 * `UnreadableRequestError` for every other read that failed: one nobody
 * answered, one whose machine could not be asked, and one the machine
 * refused for another reason, none of which says that the request is gone. */
export async function loadRequestMaterial(
  platform: PlatformAdapter,
  workspaceId: string,
  requestId: string,
): Promise<RequestMaterial> {
  const gettingCurrent = platform.workspace.routes.gettingCurrent;
  const read = await platform.machine.requests.get(workspaceId, requestId);
  if (!read.ok) {
    if (GONE_REQUEST_CODES.has(refusalCodeOf(read) ?? "")) return { kind: "UNAVAILABLE", message: GONE_MESSAGE };
    throw new UnreadableRequestError(requestId, machineFailure(LOAD_PERMISSIONS, read, gettingCurrent));
  }
  const { request, detail } = read.body;
  const isKeptOnMachine = request.is_kept_on_machine;
  if (!isThirdPartyRequest(request)) {
    const named = Array.isArray(request.devices) ? (request.devices as readonly string[]) : null;
    // A client with no computer can grant no feature of one, whichever
    // computers the request was addressed to.
    if (!platform.capabilities.hasComputer)
      return {
        kind: "COMPUTER",
        request,
        detail,
        otherDeviceIds: named ?? [],
        isClientWithoutComputer: true,
        isKeptOnMachine,
      };
    // Who this computer is only matters for a request that names computers.
    const deviceId = named === null ? "" : (await readThisComputer(platform)).deviceId;
    const otherDeviceIds = named === null || named.includes(deviceId) ? null : named;
    return { kind: "COMPUTER", request, detail, otherDeviceIds, isClientWithoutComputer: false, isKeptOnMachine };
  }
  const [state, thisComputer, isLimitedGrantServed] = await Promise.all([
    readMachineState(platform.machine, request.workspace_id),
    readThisComputer(platform),
    readIsLimitedGrantServed(platform, request.workspace_id, isKeptOnMachine),
  ]);
  if (!state.ok)
    return {
      kind: "MACHINE_UNREADABLE",
      request,
      failure: machineFailure(LOAD_PERMISSIONS, state, gettingCurrent),
      isKeptOnMachine,
    };
  return { kind: "THIRD_PARTY", request, state: state.body, thisComputer, isLimitedGrantServed, isKeptOnMachine };
}
