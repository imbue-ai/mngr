import type { ClientResult } from "../result";
import type { ChoosingSender } from "./choosing";
import type { MachineUpdate } from "./operations";
import { readAnswer } from "./sender";
import type { OperationSender } from "./sender";
import { isMachineUpdate } from "./shapes";

/** The update of the software a workspace's machine runs for its owner
 * (specs/web-desktop-consolidation/phase_10_machine_update.md). No client
 * starts one or follows one: the workspace's own update asks the machine for
 * it, and a client reads how it stands. Only a machine whose doorway names
 * `update` serves the read. */
export interface MachineUpdates {
  /** What the machine holds of its update: the version of its software, and
   * how its last update went. The machine answers from its own files. */
  read(workspaceId: string): Promise<ClientResult<MachineUpdate>>;
}

/** `sender` reaches the machine's own doorway: no backend answers the read
 * for a machine that does not name it. `status` is told the version each
 * read names, since an update replaces the doorway the kept status is of. */
export function createMachineUpdates(
  sender: OperationSender,
  status: Pick<ChoosingSender, "dropStatusOfAnotherVersion">,
): MachineUpdates {
  return {
    read: async (workspaceId) => {
      const answer = readAnswer(
        await sender.read(workspaceId, "update"),
        isMachineUpdate,
      );
      if (answer.ok)
        status.dropStatusOfAnotherVersion(
          workspaceId,
          answer.body.installed_version,
        );
      return answer;
    },
  };
}
