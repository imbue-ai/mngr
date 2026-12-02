// The notification feed on a platform with no computer of the user's behind
// it: the feed is no computer's to keep, so nothing in it can be cleared, and
// an entry leaves when its request is answered.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, registerAppContext } from "../../app-context";
import type { AppContext } from "../../app-context";
import type { PlatformAdapter } from "../../platform/adapter";
import type { UiNotificationEntry } from "../../platform/feed/messages";
import type { AnyVnode } from "../../testing";
import {
  attrsOf,
  collectVnodes,
  jsonResponse,
  notificationEntry as entry,
  platformOverFetch,
  withoutComputer,
} from "../../testing";
import { NotificationsPage } from "./NotificationsPage";

// The adapter the page finds as the running app's.
const running = vi.hoisted(() => ({ platform: null as PlatformAdapter | null }));
vi.mock("../../platform/current", async (importOriginal) => {
  const original = await importOriginal<typeof import("../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

afterEach(() => {
  clearAppContextForTests();
  running.platform = null;
});

function renderFeed(entries: UiNotificationEntry[], opened: UiNotificationEntry[]): AnyVnode {
  registerAppContext({
    stores: { notifications: { entries, unresolvedCount: entries.length } },
    shell: { notificationsUi: { openEntry: (opening: UiNotificationEntry) => opened.push(opening) } },
  } as unknown as AppContext);
  const component = (NotificationsPage as () => m.Component)();
  const vnode = m(component as m.ComponentTypes) as m.Vnode;
  return (component.view as (v: m.Vnode) => AnyVnode).call(component, vnode);
}

describe("the notification feed with no computer", () => {
  it("lists each pending request, opens one from its row, and offers no clearing", () => {
    running.platform = withoutComputer(
      platformOverFetch(() => Promise.resolve(jsonResponse({}))),
      { hasMachinePermissions: true },
    );
    const opened: UiNotificationEntry[] = [];

    const root = renderFeed([entry("n1"), entry("n2")], opened);

    const rows = collectVnodes(root).filter((vnode) => attrsOf(vnode)["data-notification-id"] !== undefined);
    expect(rows.map((row) => attrsOf(row)["data-notification-id"])).toEqual(["n1", "n2"]);
    (attrsOf(rows[0]).onclick as () => void)();
    expect(opened.map((each) => each.id)).toEqual(["n1"]);
    expect(
      collectVnodes(root).filter(
        (vnode) =>
          attrsOf(vnode)["data-clear-notification"] !== undefined || attrsOf(vnode).id === "notifications-clear-all",
      ),
    ).toEqual([]);
  });
});
