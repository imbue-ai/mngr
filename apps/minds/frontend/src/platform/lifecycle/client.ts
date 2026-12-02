// Creating a workspace and running its lifecycle. The groups are what the
// pages need, and each platform carries them out its own way: whatever takes
// time is an `Operation` (operation.ts).

import type { LifecycleCreation } from "./creation";
import type { LifecycleRecovery } from "./recovery";
import type { LifecycleWorkspaces } from "./workspaces";

export interface LifecycleClient {
  readonly creation: LifecycleCreation;
  readonly recovery: LifecycleRecovery;
  readonly workspaces: LifecycleWorkspaces;
}
