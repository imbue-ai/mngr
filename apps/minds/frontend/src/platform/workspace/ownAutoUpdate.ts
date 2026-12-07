// A workspace's own auto-update setting, which its owner gives it in its
// settings and which wins over the account's: what a page's choice becomes
// in the update settings the workspace holds, and what the write came to.

import type { UiWorkspaceAutoUpdateOverride } from "../feed/messages";
import type { RequestResult } from "../result";
import type { OwnUpdateSettings, WorkspaceHeldSettings } from "./heldSettings";
import { refusalFailure } from "./refusals";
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

/** The backend's words and code for the same refusal, which the pages know. */
const EMPTY_WINDOW_SENTENCE =
  "The update window needs a start and end that differ.";
const EMPTY_WINDOW_CODE = "EMPTY_WINDOW";

/** A write of the setting that the workspace did not take. */
export function ownAutoUpdateUnwritten(detail = ""): RequestResult {
  return unwrittenFailure(WORDS, detail);
}

function ownUpdateSettingsOf(
  override: UiWorkspaceAutoUpdateOverride | null,
): OwnUpdateSettings {
  // "Use Studio settings" clears everything that is the workspace's own, and
  // a workspace updated by hand has no window to keep.
  const isOwnWindow = override?.mode === "custom_window";
  const startHere = isOwnWindow ? override.window_start_hour : null;
  const endHere = isOwnWindow ? override.window_end_hour : null;
  return {
    isAutoUpdateEnabledHere:
      override === null ? null : override.mode !== "manual",
    windowHere:
      typeof startHere === "number" && typeof endHere === "number"
        ? [startHere, endHere]
        : null,
  };
}

/** Give a workspace its own auto-update setting through its own routes, or
 * put it back on the account's with null. Answers what a page is given, or
 * OLDER_TEMPLATE for a workspace that was asked and whose template is from
 * before it held its own update settings, which each platform answers its
 * own way. */
export async function writeOwnAutoUpdate(
  heldSettings: Pick<WorkspaceHeldSettings, "setOwnUpdateSettings">,
  tracker: Pick<
    WorkspaceUpdateTracker,
    "gettingCurrent" | "refresh" | "takeWritten"
  >,
  workspaceId: string,
  override: UiWorkspaceAutoUpdateOverride | null,
): Promise<RequestResult | "OLDER_TEMPLATE"> {
  const own = ownUpdateSettingsOf(override);
  // A window of no length never opens, and the workspace refuses one.
  if (own.windowHere !== null && own.windowHere[0] === own.windowHere[1])
    return refusalFailure(EMPTY_WINDOW_SENTENCE, EMPTY_WINDOW_CODE);
  return resultOfUpdateSettingsWrite(
    await heldSettings.setOwnUpdateSettings(workspaceId, own),
    tracker,
    workspaceId,
    WORDS,
  );
}
