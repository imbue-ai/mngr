// Whether the window is a phone's: the one question the shell's phone layout
// asks. A workspace decides the same thing by the same rule (the template's
// `device_queries.ts`), so the bar here and the workspace's own phone layout
// under it change together.

import m from "mithril";

/** A phone in either orientation: the short side at most 500px and the long side at most 1000px. */
export const PHONE_MEDIA_QUERY =
  "(max-width: 500px) and (max-height: 1000px), (max-height: 500px) and (max-width: 1000px)";

let phoneQuery: MediaQueryList | null = null;
let isPhoneForTests: boolean | null = null;

/** The query, made on first use and followed from then on: a window that crosses the threshold is redrawn. */
function followedPhoneQuery(): MediaQueryList | null {
  if (phoneQuery !== null) return phoneQuery;
  // vitest's node environment has no window, and jsdom's has no matchMedia.
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return null;
  phoneQuery = window.matchMedia(PHONE_MEDIA_QUERY);
  phoneQuery.addEventListener("change", () => m.redraw());
  return phoneQuery;
}

export function isPhoneLayout(): boolean {
  if (isPhoneForTests !== null) return isPhoneForTests;
  return followedPhoneQuery()?.matches ?? false;
}

/** Say what `isPhoneLayout` answers, for a test with no window to measure; null hands it back to the window. */
export function setPhoneLayoutForTests(isPhone: boolean | null): void {
  isPhoneForTests = isPhone;
}
