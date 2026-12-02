// A machine's state: its credentials, its policy and its pending permission
// requests, the doorway that serves them, and how the update of the machine's
// own software stands. The groups are the owner's operations
// (specs/web-desktop-consolidation/phase_8_owner_operations.md, and
// phase_10_machine_update.md for `update`).

import type { MachineBrowserState } from "./browserState";
import type { MachineCredentials } from "./credentials";
import type { MachineDoorway } from "./doorway";
import type { MachinePolicy } from "./policy";
import type { MachineRequests } from "./requests";
import type { MachineServices } from "./services";
import type { MachineState } from "./state";
import type { MachineUpdates } from "./update";

export interface MachineClient {
  readonly doorway: MachineDoorway;
  readonly state: MachineState;
  readonly credentials: MachineCredentials;
  readonly browserState: MachineBrowserState;
  readonly services: MachineServices;
  readonly policy: MachinePolicy;
  readonly requests: MachineRequests;
  readonly update: MachineUpdates;
}
