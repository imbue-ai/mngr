import { describe, expect, it } from "vitest";
import type { UiWorkspaceEntry } from "../platform/feed/messages";
import { sharedWorkspaceEntry } from "../testing";
import { OpenedWorkspaceTracker } from "./openedWorkspace";

const OWNED: UiWorkspaceEntry = {
  id: "agent-aa11",
  name: "Alpha",
  accent: "#112233",
  is_owned: true,
};

/** A tracker over a list that holds `listed.entry`, with what it asked of the shell recorded in order. */
function trackerOver(listed: { entry: UiWorkspaceEntry | null }): {
  tracker: OpenedWorkspaceTracker;
  asked: string[];
} {
  const asked: string[] = [];
  const tracker = new OpenedWorkspaceTracker({
    entryOf: () => listed.entry,
    onOwnedOpened: (entry) => asked.push(`owned ${entry.id}`),
    onSharedOpened: (entry) => asked.push(`shared ${entry.share.share_key}`),
  });
  return { tracker, asked };
}

describe("OpenedWorkspaceTracker", () => {
  it("acts at once for a page that is up when the list already holds its workspace", () => {
    const { tracker, asked } = trackerOver({ entry: OWNED });

    tracker.pageReady();

    expect(asked).toEqual(["owned agent-aa11"]);
  });

  it("holds a page that is up before the list has its workspace, and acts once when the row arrives", () => {
    const listed: { entry: UiWorkspaceEntry | null } = { entry: null };
    const { tracker, asked } = trackerOver(listed);

    tracker.pageReady();
    // The list changes without yet holding the workspace.
    tracker.listChanged();
    expect(asked).toEqual([]);

    listed.entry = OWNED;
    tracker.listChanged();
    expect(asked).toEqual(["owned agent-aa11"]);

    // Every later change of the list is one more message, not one more open.
    tracker.listChanged();
    tracker.listChanged();
    expect(asked).toEqual(["owned agent-aa11"]);
  });

  it("asks nothing for a list that changes while no page is up", () => {
    const { tracker, asked } = trackerOver({ entry: OWNED });

    tracker.listChanged();

    expect(asked).toEqual([]);
  });

  it("drops what it held once the frame leaves the page, and acts again for the next page that is up", () => {
    const listed: { entry: UiWorkspaceEntry | null } = { entry: null };
    const { tracker, asked } = trackerOver(listed);

    tracker.pageReady();
    tracker.pageLeft();
    listed.entry = OWNED;
    tracker.listChanged();
    expect(asked).toEqual([]);

    tracker.pageReady();
    expect(asked).toEqual(["owned agent-aa11"]);
  });

  it("acts once per page that is up, so a reload of the frame is one more open", () => {
    const { tracker, asked } = trackerOver({ entry: OWNED });

    tracker.pageReady();
    tracker.pageLeft();
    tracker.pageReady();

    expect(asked).toEqual(["owned agent-aa11", "owned agent-aa11"]);
  });

  it("tells a workspace shared with the account apart, also when its row arrives after its page", () => {
    const shared = sharedWorkspaceEntry();
    const listed: { entry: UiWorkspaceEntry | null } = { entry: null };
    const { tracker, asked } = trackerOver(listed);

    tracker.pageReady();
    listed.entry = shared;
    tracker.listChanged();

    expect(asked).toEqual([`shared ${shared.share?.share_key}`]);
  });
});
