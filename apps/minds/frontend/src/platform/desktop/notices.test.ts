import { describe, expect, it } from "vitest";
import type { UiBootstrap } from "../../generated/ui";
import { DOORWAY_MISSING_NOTICE, createDesktopNotices } from "./notices";

function servedWith(seed: Partial<UiBootstrap["seed"]>): UiBootstrap {
  return { seed } as unknown as UiBootstrap;
}

describe("the desktop app's own notices", () => {
  it("says that the app runs without the doorway when the page was served by a build that lacks it", () => {
    const notices = createDesktopNotices(() =>
      servedWith({ is_doorway_missing_from_build: true }),
    );

    expect(notices.current()).toEqual([DOORWAY_MISSING_NOTICE]);
    expect(DOORWAY_MISSING_NOTICE.variant).toBe("warn");
    expect(DOORWAY_MISSING_NOTICE.message).toContain(
      "running without the doorway",
    );
  });

  it("says nothing for a build that holds the doorway, a backend from before it said either way, and a page served with nothing", () => {
    for (const bootstrap of [
      servedWith({ is_doorway_missing_from_build: false }),
      servedWith({}),
      null,
    ]) {
      expect(createDesktopNotices(() => bootstrap).current()).toEqual([]);
    }
  });
});
