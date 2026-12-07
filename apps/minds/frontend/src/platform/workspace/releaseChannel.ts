// A workspace's release channel: which channel's published version the
// workspace updates itself to. The workspace holds it in its update
// settings, where whoever created it put the channel they were on, and its
// owner moves it on the workspace's Updates page.
//
// A workspace moved to a channel that is on an older version than its own
// stays on its version: a workspace arms an update only to a version it is
// behind, so it waits until that channel passes it.

import type { RequestResult } from "../result";
import type { WorkspaceHeldSettings } from "./heldSettings";
import {
  resultOfUpdateSettingsWrite,
  unwrittenFailure,
} from "./updateSettingsWrite";
import type { UpdateSettingsWriteWords } from "./updateSettingsWrite";
import type { WorkspaceUpdateTracker } from "./updateTracker";

/** The channels a release is published on, as the release feed and a
 * workspace's update settings name them. */
export const RELEASE_CHANNEL_NAMES = ["stable", "beta", "alpha"] as const;
export type ReleaseChannelName = (typeof RELEASE_CHANNEL_NAMES)[number];

const WORDS: UpdateSettingsWriteWords = {
  unwritten: {
    sentence:
      "Couldn't reach this workspace to change its release channel. Make sure it's running, then try again.",
    code: "RELEASE_CHANNEL_UNWRITTEN",
  },
  refusal: {
    sentence: "This workspace didn't take that release channel.",
    code: "RELEASE_CHANNEL_REFUSED",
  },
};

/** A change of channel that the workspace did not take. */
export function releaseChannelUnwritten(detail = ""): RequestResult {
  return unwrittenFailure(WORDS, detail);
}

/** Move a workspace to another release channel through its own routes.
 * Answers what a page is given, or OLDER_TEMPLATE for a workspace that was
 * asked and whose template is from before it held its own update settings,
 * which each platform answers its own way. */
export async function writeReleaseChannel(
  heldSettings: Pick<WorkspaceHeldSettings, "setChannel">,
  tracker: Pick<
    WorkspaceUpdateTracker,
    "gettingCurrent" | "refresh" | "takeWritten"
  >,
  workspaceId: string,
  channel: ReleaseChannelName,
): Promise<RequestResult | "OLDER_TEMPLATE"> {
  return resultOfUpdateSettingsWrite(
    await heldSettings.setChannel(workspaceId, channel),
    tracker,
    workspaceId,
    WORDS,
  );
}
