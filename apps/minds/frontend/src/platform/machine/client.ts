// A machine's state: its credentials, its policy and its pending permission
// requests, and the doorway that serves them. The groups are the owner's
// operations (specs/web-desktop-consolidation/phase_8_owner_operations.md).

import type { MachineBrowserState } from "./browserState";
import type { MachineCredentials } from "./credentials";
import type { MachineDoorway } from "./doorway";
import type { MachinePolicy } from "./policy";
import type { MachineRequests } from "./requests";
import type { MachineServices } from "./services";
import type { MachineState } from "./state";

export interface MachineClient {
  readonly doorway: MachineDoorway;
  readonly state: MachineState;
  readonly credentials: MachineCredentials;
  readonly browserState: MachineBrowserState;
  readonly services: MachineServices;
  readonly policy: MachinePolicy;
  readonly requests: MachineRequests;
}
