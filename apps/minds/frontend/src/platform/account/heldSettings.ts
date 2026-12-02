import type { ClientResult } from "../result";
import type { HeldSettingsSource } from "../workspace/heldSettings";

/** What an account's settings say its workspaces should hold. */
export interface AccountHeldSettings {
  /** What the workspace's owning account says the workspace should hold:
   * the source the workspace client writes its held settings from. */
  forWorkspace(workspaceId: string): Promise<ClientResult<HeldSettingsSource>>;
}
