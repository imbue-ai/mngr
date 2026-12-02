// When a workspace is given what it holds of its owning account's settings:
// as it is opened, and as the account's settings change while it runs. A new
// workspace has them from its initial data. Each is asked for and not waited
// on. A workspace that could not be written to now is written to when it is
// next opened, so a failure is shown to nobody.

import type { PlatformAdapter } from "../platform/adapter";
import { DEVICE_ACCOUNT_ID } from "../platform/deviceAccount";
import type { UiWorkspaceEntry } from "../platform/feed/messages";
import { ownedWorkspaceEntries } from "./sharedWithMe";

/** Write into one workspace of the user's own what it holds of its account's settings. */
export function writeHeldSettings(
  platform: PlatformAdapter,
  workspaceId: string,
): void {
  void platform.workspace.heldSettings.write(workspaceId);
}

export function writeHeldSettingsToEvery(
  platform: PlatformAdapter,
  workspaceIds: readonly string[],
): void {
  for (const workspaceId of workspaceIds)
    writeHeldSettings(platform, workspaceId);
}

/** Whether the workspace can be written to now: running, or on a machine
 * this app cannot stop, which it then never reads as stopped. */
export function isWorkspaceRunning(entry: UiWorkspaceEntry): boolean {
  return !(entry.supports_shutdown ?? false) || entry.liveness === "RUNNING";
}

/** The ids of an account's workspaces that are running, as whoever holds
 * the workspace list answers them. */
export type RunningWorkspaceIds = (accountId: string) => readonly string[];

/** The workspaces of `accountId` that are running, and so can be written to
 * now: its own rows only, never one someone else shared with it. */
export function runningWorkspaceIdsOf(
  entries: readonly UiWorkspaceEntry[],
  accountId: string,
): string[] {
  return ownedWorkspaceEntries(entries)
    .filter(
      (entry) =>
        (entry.account_user_id || DEVICE_ACCOUNT_ID) === accountId &&
        isWorkspaceRunning(entry),
    )
    .map((entry) => entry.id);
}
