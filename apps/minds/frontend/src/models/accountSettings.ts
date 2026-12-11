// The account-keyed settings record (the update window, the auto-update
// toggle and its one-time offer's answer, the master notifications toggle),
// as its one write path takes and answers it: the account client's
// `settingsDocument.put`, which every surface that changes one of these goes
// through. Each account id writes its own synced record (the
// user-profile-state spec's settings account document).

import type {
  UiAccountSettings,
  UiAccountSettingsWrite,
} from "../generated/ui";
import type { PlatformAdapter } from "../platform/adapter";
import type { RequestResult } from "../platform/result";
import { writeHeldSettingsToEvery } from "./heldSettings";
import type { RunningWorkspaceIds } from "./heldSettings";

/** The record as the PUT echoes it back. */
export type AccountSettings = UiAccountSettings;

/** Any subset of the record's fields; the window hours come as a pair or not
 * at all. A field sent as null is one left out. */
export type AccountSettingsWrite = UiAccountSettingsWrite;

/** Change an account's settings, then give the account's running workspaces
 * what they now hold of them. A refused change writes nothing. */
export async function putAccountSettings(
  platform: PlatformAdapter,
  accountId: string,
  write: AccountSettingsWrite,
  runningWorkspaceIds: RunningWorkspaceIds,
): Promise<RequestResult> {
  const result = await platform.account.settingsDocument.put(accountId, write);
  if (result.ok)
    writeHeldSettingsToEvery(platform, runningWorkspaceIds(accountId));
  return result;
}
