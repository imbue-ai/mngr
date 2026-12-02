// The doorway of a workspace's machine: the program that serves the machine's
// owner. This reads what it says of itself, on its owner side.

import { isReadableAnswer, requestJson } from "../result";
import type { ClientResult, RequestResult } from "../result";
import { DOORWAY_OWNER_PREFIX, readAnswer } from "./sender";
import type { MachineDoorwayFetcher } from "./sender";

/** What a doorway says of itself. A newer doorway may say more, and may use a
 * word this build does not know, which is shown and not acted on. */
export interface DoorwayStatus {
  doorway_version: string;
  /** The version of the machine's software as it was installed, which is
   * the one a read of the machine's update answers as installed. Null on
   * the user's own computer, and absent from a doorway that cannot update
   * itself. */
  package_version?: string | null;
  latchkey_version: string;
  /** The generation of the machine's software, or null on the user's own computer. */
  generation: number | null;
  role: string;
  /** The owner operations the doorway serves. */
  operations: string[];
  catalog_version: string | null;
  agent_listener: { state: string; reason: string | null };
  /** The listener a web client's signed requests reach. A doorway from
   * before the signed path says its state alone. */
  signed_listener: {
    state: string;
    reason?: string | null;
    /** The host whose audience a machine's listener accepts, and null on the
     * user's computer, which serves many. */
    host_id?: string | null;
    /** The public half of the key answers are signed with, as an
     * `ssh-ed25519` line, or null when it cannot be read. */
    answer_key?: string | null;
  };
  credential_store: string;
  plugins: { name: string; state: string }[];
}

/** The state of an agent listener that serves no agent. */
export const AGENT_LISTENER_NOT_SERVING = "NOT_SERVING";

export interface MachineDoorway {
  /** What the doorway of the workspace's machine says of itself. A machine
   * that runs no doorway answers a failure whose `code` is `NO_DOORWAY`. */
  status(workspaceId: string): Promise<ClientResult<DoorwayStatus>>;
  /** The status this client chose where to send the machine's operations
   * by, as it was answered then. It is read when the client holds none, and
   * again when the one it holds says the agent listener is not serving. */
  keptStatus(workspaceId: string): Promise<ClientResult<DoorwayStatus>>;
}

export const STATUS_PATH = `${DOORWAY_OWNER_PREFIX}/status`;

/** Whether an answer holds what this client acts on of a doorway's status. */
function isDoorwayStatus(body: unknown): body is DoorwayStatus {
  if (!isReadableAnswer(body) || typeof body !== "object") return false;
  const status = body as Partial<DoorwayStatus>;
  return (
    Array.isArray(status.operations) &&
    typeof status.agent_listener === "object" &&
    status.agent_listener !== null
  );
}

/** A status route's answer read as a doorway's status. One that is not a
 * status is a failure. */
export function doorwayStatusOf(result: RequestResult): ClientResult<DoorwayStatus> {
  return readAnswer(result, isDoorwayStatus);
}

export function createMachineDoorway(
  doorwayFetcher: MachineDoorwayFetcher,
): Pick<MachineDoorway, "status"> {
  return {
    status: async (workspaceId) =>
      doorwayStatusOf(await requestJson(doorwayFetcher(workspaceId), STATUS_PATH)),
  };
}
