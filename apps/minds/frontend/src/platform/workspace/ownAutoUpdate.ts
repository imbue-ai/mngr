// A workspace's own auto-update setting, which its owner gives it in its
// settings and which wins over the account's: what a page's choice becomes
// in the update settings the workspace holds, and what the write came to.
// The workspace's own quiet hours are set apart (`ownQuietHours.ts`), and a
// change of this setting leaves them as they are.

import type { UiWorkspaceAutoUpdateOverride } from "../feed/messages";
import type { RequestResult } from "../result";
import type { WorkspaceHeldSettings } from "./heldSettings";
import {
  resultOfUpdateSettingsWrite,
  unwrittenFailure,
} from "./updateSettingsWrite";
import type { UpdateSettingsWriteWords } from "./updateSettingsWrite";
import type { WorkspaceUpdateTracker } from "./updateTracker";

const WORDS: UpdateSettingsWriteWords = {
  unwritten: {
    sentence:
      "Couldn't reach this workspace to change its auto-update setting. Make sure it's running, then try again.",
    code: "OWN_AUTO_UPDATE_UNWRITTEN",
  },
  refusal: {
    sentence: "This workspace didn't take that auto-update setting.",
    code: "OWN_AUTO_UPDATE_REFUSED",
  },
};

/** A write of the setting that the workspace did not take. */
export function ownAutoUpdateUnwritten(detail = ""): RequestResult {
  return unwrittenFailure(WORDS, detail);
}

/** Give a workspace its own auto-update setting through its own routes, or
 * put it back on the account's with null. The override's window is not
 * sent: it is for a workspace on a template from before it held its own
 * update settings. Answers what a page is given, or OLDER_TEMPLATE for a
 * workspace that was asked and whose template is from before it held its
 * own update settings, which each platform answers its own way. */
export async function writeOwnAutoUpdate(
  heldSettings: Pick<WorkspaceHeldSettings, "setOwnUpdateSettings">,
  tracker: Pick<
    WorkspaceUpdateTracker,
    "gettingCurrent" | "refresh" | "takeWritten"
  >,
  workspaceId: string,
  override: UiWorkspaceAutoUpdateOverride | null,
): Promise<RequestResult | "OLDER_TEMPLATE"> {
  return resultOfUpdateSettingsWrite(
    await heldSettings.setOwnUpdateSettings(workspaceId, {
      isAutoUpdateEnabledHere:
        override === null ? null : override.mode !== "manual",
    }),
    tracker,
    workspaceId,
    WORDS,
  );
}
