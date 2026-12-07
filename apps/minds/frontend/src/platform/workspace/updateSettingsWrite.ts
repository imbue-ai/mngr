// What a page is told of a write of the update settings a workspace holds,
// whichever of them the write changed: its own auto-update setting, or its
// release channel.

import type { RequestResult } from "../result";
import type { HeldSettingsWrite } from "./heldSettings";
import {
  loginLapsedFailure,
  newerWorkspaceFailure,
  refusalFailure,
  unreachedFailure,
} from "./refusals";
import type { WorkspaceUpdateTracker } from "./updateTracker";

const OK: RequestResult = { ok: true, status: 200, body: { ok: true } };

/** The sentence and the code a page is given for one way a write ended. */
interface FailureWords {
  readonly sentence: string;
  readonly code: string;
}

/** How one setting's write words its failures. */
export interface UpdateSettingsWriteWords {
  /** The workspace was not reached, or its write failed. */
  readonly unwritten: FailureWords;
  /** The workspace refused what it was sent. */
  readonly refusal: FailureWords;
}

/** A write of the setting that the workspace did not take. */
export function unwrittenFailure(
  words: UpdateSettingsWriteWords,
  detail = "",
): RequestResult {
  return unreachedFailure(
    words.unwritten.sentence,
    words.unwritten.code,
    detail,
  );
}

/** What a page is given for a write of a workspace's update settings, or
 * OLDER_TEMPLATE for a workspace that was asked and whose template is from
 * before it held its own update settings, which each platform answers its
 * own way. A write the workspace took moves its row at once, to what the
 * route answered, so a page that hears of the write reads the settings it
 * left; the row is read again after it for the rest. */
export function resultOfUpdateSettingsWrite(
  written: HeldSettingsWrite,
  tracker: Pick<
    WorkspaceUpdateTracker,
    "gettingCurrent" | "refresh" | "takeWritten"
  >,
  workspaceId: string,
  words: UpdateSettingsWriteWords,
): RequestResult | "OLDER_TEMPLATE" {
  if (written.reach === "NEWER_WORKSPACE")
    return newerWorkspaceFailure(tracker.gettingCurrent);
  if (written.reach === "LOGIN_LAPSED") return loginLapsedFailure();
  const outcome = written.updateSettings.outcome;
  if (outcome === "WRITTEN" || outcome === "UNCHANGED") {
    if (written.updateSettingsAnswer !== undefined)
      tracker.takeWritten(workspaceId, written.updateSettingsAnswer);
    tracker.refresh(workspaceId);
    return OK;
  }
  if (outcome === "REFUSED")
    return refusalFailure(
      words.refusal.sentence,
      words.refusal.code,
      written.updateSettings.detail,
    );
  // A workspace that could not be asked what it serves is sent nothing
  // either, and is not one whose template is too old.
  if (written.reach === "ASKED" && outcome === "SKIPPED")
    return "OLDER_TEMPLATE";
  return unwrittenFailure(words, written.failureDetail);
}
