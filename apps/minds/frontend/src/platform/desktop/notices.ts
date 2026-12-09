// What the desktop app itself has to tell whoever is at a window. Its
// conditions that move reach the page as state, through the feed; what the
// build lacks is known when the page is served, and is read from what the
// page was served with.

import type { UiBootstrap } from "../../generated/ui";
import type { PlatformNotice, PlatformNotices } from "../notices";

/** What a window says when the app was started from source and its doorway
 * could not be built (specs/doorway-from-source/spec.md, section 4.4). A
 * packaged app always holds the doorway, and never says it. */
export const DOORWAY_MISSING_NOTICE: PlatformNotice = {
  key: "doorway-missing-from-build",
  variant: "warn",
  message:
    "This copy of Imbue Studio is running without the doorway. It was started from source and the doorway could not be built, so this computer and the machines of new workspaces use the older gateway. See the start's output for why.",
  action: null,
};

/** `readBootstrap` answers what the page was served with, or null for a page
 * served with nothing. */
export function createDesktopNotices(
  readBootstrap: () => UiBootstrap | null,
): PlatformNotices {
  return {
    current: () =>
      readBootstrap()?.seed.is_doorway_missing_from_build === true
        ? [DOORWAY_MISSING_NOTICE]
        : [],
  };
}
