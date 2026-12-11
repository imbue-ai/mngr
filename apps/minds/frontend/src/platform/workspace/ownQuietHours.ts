// A workspace's own quiet hours: the local hours it does its own work in,
// its automatic updates and its nightly Caretaker, in place of its owning
// account's. Its owner sets them in the workspace's settings, apart from its
// auto-update setting, and a change of them leaves that setting as it is.

import type { RequestResult } from "../result";
import type { WorkspaceHeldSettings } from "./heldSettings";
import { refusalFailure } from "./refusals";
import {
  resultOfUpdateSettingsWrite,
  unwrittenFailure,
} from "./updateSettingsWrite";
import type { UpdateSettingsWriteWords } from "./updateSettingsWrite";
import type { WorkspaceUpdateTracker } from "./updateTracker";

/** The quiet hours in force for a workspace that holds its own update
 * settings, as its update row carries them. */
export interface QuietHoursRow {
  readonly start_hour: number;
  readonly end_hour: number;
  /** Whether they are the workspace's own, rather than its owning account's. */
  readonly is_own: boolean;
}

const WORDS: UpdateSettingsWriteWords = {
  unwritten: {
    sentence:
      "Couldn't reach this workspace to change its quiet hours. Make sure it's running, then try again.",
    code: "OWN_QUIET_HOURS_UNWRITTEN",
  },
  refusal: {
    sentence: "This workspace didn't take those quiet hours.",
    code: "OWN_QUIET_HOURS_REFUSED",
  },
};

/** The backend's words and code for the same refusal, which the pages know. */
const EMPTY_WINDOW_SENTENCE = "Quiet hours need a start and end that differ.";
const EMPTY_WINDOW_CODE = "EMPTY_WINDOW";

/** A write of the hours that the workspace did not take. */
export function ownQuietHoursUnwritten(detail = ""): RequestResult {
  return unwrittenFailure(WORDS, detail);
}

/** Give a workspace quiet hours [start, end) of its own through its own
 * routes, or put it back on its account's with null. Answers what a page is
 * given, or OLDER_TEMPLATE for a workspace that was asked and whose template
 * is from before it held its own update settings, which each platform
 * answers its own way. */
export async function writeOwnQuietHours(
  heldSettings: Pick<WorkspaceHeldSettings, "setOwnUpdateSettings">,
  tracker: Pick<
    WorkspaceUpdateTracker,
    "gettingCurrent" | "refresh" | "takeWritten"
  >,
  workspaceId: string,
  hours: readonly [number, number] | null,
): Promise<RequestResult | "OLDER_TEMPLATE"> {
  // Hours of no length never begin, and the workspace refuses them.
  if (hours !== null && hours[0] === hours[1])
    return refusalFailure(EMPTY_WINDOW_SENTENCE, EMPTY_WINDOW_CODE);
  return resultOfUpdateSettingsWrite(
    await heldSettings.setOwnUpdateSettings(workspaceId, { windowHere: hours }),
    tracker,
    workspaceId,
    WORDS,
  );
}
