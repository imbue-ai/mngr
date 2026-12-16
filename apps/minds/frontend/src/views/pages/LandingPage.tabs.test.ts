import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests } from "../../app-context";
import { getPlatform } from "../../platform/current";
import type { UiWorkspaceEntry } from "../../platform/feed/messages";
import {
  allText,
  attrsOf,
  byId,
  classTokensOf,
  collectVnodes,
  jsonResponse,
  recordingFetch,
  required,
  stubSessionStorage,
  withAttr,
  workspacesMessage,
} from "../../testing";
import { CardMenu, type CardMenuItem } from "../components/CardMenu";
import { HomeBadge } from "../components/HomeBadge";
import { setPhoneLayoutForTests } from "../shell/phone";
import { homeTabsFor } from "./LandingPage";
import {
  appIcons,
  initPageOnAlicesHub,
  menuItem,
  menuItems,
  panelOf,
  selectTab,
  SETTLED_LANDING_EXTRAS,
  stripOf,
} from "./LandingPage.testing";
import { providersMessage } from "./settings/Providers.testing";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  clearAppContextForTests();
  setPhoneLayoutForTests(null);
});

beforeEach(() => {
  stubSessionStorage();
});

/** The page on Alice's hub over the given own rows (the fixture's one by default). */
function initPage(workspaces?: UiWorkspaceEntry[]) {
  return initPageOnAlicesHub({ workspaces });
}

/** Every status badge in the tree as its words and tone. */
function badgesOf(node: unknown): [string, unknown][] {
  return collectVnodes(node)
    .filter((v) => v.tag === HomeBadge)
    .map((v) => [allText(v), attrsOf(v).tone]);
}

describe("homeTabsFor", () => {
  it("shows Invitations only while any waits or was declined, counting the waiting ones", () => {
    expect(homeTabsFor(0, false).map((tab) => tab.id)).toEqual(["workspaces", "apps"]);
    expect(homeTabsFor(2, false).at(-1)).toEqual({ id: "invitations", label: "Invitations", count: 2 });
    expect(homeTabsFor(0, true).at(-1)).toEqual({ id: "invitations", label: "Invitations", count: 0 });
  });
});

describe("the home tabs", () => {
  it("opens on Workspaces, remembers the chosen tab per window, and falls back to Workspaces from a remembered tab that is gone", () => {
    const first = initPage();
    expect(panelOf(first.view())).toBe("workspaces");
    expect(attrsOf(stripOf(first.view())).selected).toBe("workspaces");

    selectTab(first.view(), "apps");
    expect(panelOf(first.view())).toBe("apps");
    expect(sessionStorage.getItem("home-tab")).toBe("apps");
    clearAppContextForTests();

    const second = initPage();
    expect(panelOf(second.view())).toBe("apps");
    clearAppContextForTests();

    sessionStorage.setItem("home-tab", "invitations");
    const third = initPage();
    expect(panelOf(third.view())).toBe("workspaces");
  });

  it("puts Studio settings in the active tab's first section head, keeping its id, and no launcher at the page's foot", () => {
    const { view } = initPage();

    const workspaces = view();
    const settings = required(byId(workspaces, "landing-minds-settings"));
    expect(allText(settings)).toContain("Studio settings");
    expect(byId(workspaces, "landing-account")).toBeUndefined();
    const ownSection = required(withAttr(workspaces, "data-home-section")[0]);
    expect(byId(ownSection, "landing-minds-settings")).toBeDefined();

    selectTab(workspaces, "apps");
    const apps = view();
    const appsSection = required(withAttr(apps, "data-home-section")[0]);
    expect(attrsOf(appsSection)["data-home-section"]).toBe("own-apps");
    expect(byId(appsSection, "landing-minds-settings")).toBeDefined();
  });

  it("gives each card a row of its own on a phone, where Studio settings is the bar's to offer", () => {
    const gridColumns = (page: unknown): string[] =>
      collectVnodes(page)
        .map((vnode) => classTokensOf(vnode))
        .filter((tokens) => tokens.includes("grid"))
        .map((tokens) => required(tokens.find((token) => token.startsWith("grid-cols-"))));

    const wide = initPage().view();
    expect(gridColumns(wide)).toEqual(["grid-cols-2"]);
    expect(byId(wide, "landing-minds-settings")).toBeDefined();
    clearAppContextForTests();

    setPhoneLayoutForTests(true);
    const phone = initPage().view();
    expect(gridColumns(phone)).toEqual(["grid-cols-1"]);
    expect(byId(phone, "landing-minds-settings")).toBeUndefined();
  });

  it("keeps the destroyed link, under the account's own grid, under the Workspaces tab alone, and draws no providers panel under either tab", () => {
    const { shell, view } = initPage();
    shell.stores.providers.applyProvidersMessage(providersMessage());
    const workspaces = view();
    // The link belongs to the account's own workspaces, so it sits in their section, above the shared ones.
    const ownSection = required(withAttr(workspaces, "data-home-section")[0]);
    expect(attrsOf(ownSection)["data-home-section"]).toBe("own-workspaces");
    expect(byId(ownSection, "landing-destroyed")).toBeDefined();
    expect(byId(workspaces, "landing-providers")).toBeUndefined();
    expect(withAttr(workspaces, "data-provider-name")).toEqual([]);

    selectTab(workspaces, "apps");
    const apps = view();
    expect(byId(apps, "landing-destroyed")).toBeUndefined();
    expect(byId(apps, "landing-providers")).toBeUndefined();
    expect(withAttr(apps, "data-provider-name")).toEqual([]);
  });
});

describe("a live workspace card", () => {
  it("offers no run control on a workspace another computer runs, names that computer as its host, and keeps the rest", () => {
    const { view } = initPage([
      {
        ...workspacesMessage().workspaces[0],
        provider_label: "",
        supports_shutdown: false,
        supports_restart: false,
        liveness: "",
        remote_kind: "other_device",
        location: "Josh's laptop",
      },
    ]);

    const rendered = view();
    const card = required(withAttr(rendered, "data-row-kind").find((v) => attrsOf(v)["data-row-kind"] === "live"));
    expect(withAttr(card, "data-run-control")).toEqual([]);
    expect(withAttr(card, "data-card-action").map((v) => attrsOf(v)["data-card-action"])).toEqual(["new-window"]);
    const menu = required(collectVnodes(card).find((v) => v.tag === CardMenu));
    const menuAttrs = attrsOf(menu) as { facts: { label: string; value: string }[]; items: { label: string }[] };
    expect(menuAttrs.facts).toEqual([{ label: "Host:", value: "Josh's laptop" }]);
    const labels = menuAttrs.items.map((item) => item.label);
    expect(labels).toContain("Workspace settings");
    expect(labels.filter((label) => /Restart|Stop|Start/.test(label))).toEqual([]);
  });

  it("carries its id, one run control, Open in new tab, and a menu with the host fact and the owner actions", () => {
    const { view } = initPage([
      { ...workspacesMessage().workspaces[0], provider_label: "Local" },
    ]);

    const rendered = view();
    const card = required(withAttr(rendered, "data-row-kind").find((v) => attrsOf(v)["data-row-kind"] === "live"));
    expect(attrsOf(card)["data-agent-id"]).toBe("agent-aa11");
    expect(attrsOf(card).role).toBe("button");
    expect(allText(card)).toContain("alpha");
    const runControl = required(withAttr(card, "data-run-control")[0]);
    expect(attrsOf(runControl)["data-run-control"]).toBe("pause");
    expect(withAttr(card, "data-card-action").map((v) => attrsOf(v)["data-card-action"])).toEqual(["new-window"]);
    // Outside the desktop app the control is a link the browser opens in a tab of its own, at the workspace's
    // tab address, and a click on it is not a click on the card under it.
    const newTab = required(withAttr(card, "data-card-action")[0]);
    expect(newTab.tag).toBe("a");
    expect(attrsOf(newTab)).toMatchObject({
      href: getPlatform().workspace.addresses.tabUrl("agent-aa11"),
      target: "_blank",
      rel: "noopener",
      "aria-label": "Open in new tab",
    });
    const stopPropagation = vi.fn();
    (attrsOf(newTab).onclick as (event: unknown) => void)({ stopPropagation });
    expect(stopPropagation).toHaveBeenCalledOnce();
    const menu = required(collectVnodes(card).find((v) => v.tag === CardMenu));
    expect(attrsOf(menu).facts).toEqual([{ label: "Host:", value: "Local" }]);
    // The menu names the same action as the link does.
    expect((attrsOf(menu).items as CardMenuItem[]).map((item) => item.label)).toEqual([
      "Open in new tab",
      "Stop workspace",
      "Workspace settings",
    ]);
    // Running and healthy: no badge speaks.
    expect(badgesOf(card)).toEqual([]);
  });

  it("in the desktop app, opens a window of the workspace from a button and a menu entry both named Open in new window", () => {
    const { view } = initPage();
    const opened: string[] = [];
    vi.stubGlobal("window", {
      mindsNative: { openWorkspaceInNewWindow: (agentId: string) => opened.push(agentId) },
    });

    const card = required(withAttr(view(), "data-row-kind")[0]);
    const newWindow = required(withAttr(card, "data-card-action")[0]);
    expect(newWindow.tag).toBe("button");
    expect(attrsOf(newWindow)["aria-label"]).toBe("Open in new window");
    expect(attrsOf(newWindow).href).toBeUndefined();
    const stopPropagation = vi.fn();
    (attrsOf(newWindow).onclick as (event: unknown) => void)({ stopPropagation });
    // The click is the button's alone: the card under it does not also open the workspace in this window.
    expect(stopPropagation).toHaveBeenCalledOnce();
    expect(opened).toEqual(["agent-aa11"]);

    menuItem(card, "Open in new window").onSelect();
    expect(opened).toEqual(["agent-aa11", "agent-aa11"]);
  });

  it("opens Settings on the card's workspace from its menu, without entering the workspace", () => {
    const { shell, view, routeSet } = initPage();
    const enter = vi.spyOn(shell, "enterWorkspaceOrRecover").mockImplementation(() => true);
    const card = required(withAttr(view(), "data-row-kind")[0]);

    menuItem(card, "Workspace settings").onSelect();

    // The workspace is picked (`settings_workspace`), not floated over (`workspace`): Home stays behind Settings.
    expect(routeSet.mock.calls).toEqual([
      ["/settings", { tab: "workspace", settings_workspace: "agent-aa11", account: shell.accountId }, undefined],
    ]);
    expect(enter).not.toHaveBeenCalled();
  });

  it("opens on Enter or Space pressed on the card itself, never on a key bubbling up from a button it holds", () => {
    const { shell, view } = initPage();
    const enter = vi.spyOn(shell, "enterWorkspaceOrRecover").mockImplementation(() => true);
    const card = required(withAttr(view(), "data-row-kind")[0]);
    const onKeyDown = attrsOf(card).onkeydown as (event: unknown) => void;
    const cardElement = {};
    const buttonElement = {};

    const fromButton = { key: "Enter", target: buttonElement, currentTarget: cardElement, preventDefault: vi.fn() };
    onKeyDown(fromButton);
    expect(enter).not.toHaveBeenCalled();
    expect(fromButton.preventDefault).not.toHaveBeenCalled();

    const space = { key: " ", target: cardElement, currentTarget: cardElement, preventDefault: vi.fn() };
    onKeyDown(space);
    expect(enter).toHaveBeenCalledTimes(1);
    expect(space.preventDefault).toHaveBeenCalledTimes(1);
    onKeyDown({ key: "Tab", target: cardElement, currentTarget: cardElement, preventDefault: vi.fn() });
    expect(enter).toHaveBeenCalledTimes(1);
  });

  it("offers Restart as the one control of a machine with no stop and start, and none where the row says this client cannot restart it", () => {
    const unstoppable = { ...workspacesMessage().workspaces[0], supports_shutdown: false, liveness: "" };
    const bounced = required(withAttr(initPage([unstoppable]).view(), "data-row-kind")[0]);
    expect(attrsOf(required(withAttr(bounced, "data-run-control")[0]))["data-run-control"]).toBe("restart");
    expect(menuItems(bounced).map((item) => item.label)).toEqual([
      "Open in new tab",
      "Restart workspace",
      "Workspace settings",
    ]);
    clearAppContextForTests();

    const elsewhere = required(
      withAttr(initPage([{ ...unstoppable, supports_restart: false }]).view(), "data-row-kind")[0],
    );
    expect(withAttr(elsewhere, "data-run-control")).toEqual([]);
    expect(menuItems(elsewhere).map((item) => item.label)).toEqual(["Open in new tab", "Workspace settings"]);
    // The card still opens its workspace.
    expect(attrsOf(elsewhere).role).toBe("button");
  });

  it("shows a stopped machine's state as a neutral badge with Start as its one control, and a key chip in the warn tone", () => {
    const { view } = initPage([
      { ...workspacesMessage().workspaces[0], liveness: "STOPPED", key_state: "locked" },
    ]);

    const card = required(withAttr(view(), "data-row-kind")[0]);
    const badges = badgesOf(card);
    expect(badges).toContainEqual(["Stopped", "neutral"]);
    expect(badges).toContainEqual(["Enter your master password to open", "warn"]);
    expect(attrsOf(required(withAttr(card, "data-run-control")[0]))["data-run-control"]).toBe("play");
    // A key this device lacks blocks the click.
    expect(attrsOf(card).role).toBeUndefined();
  });

  it("puts a chip on a workspace whose changes are not reaching its account, on its own card and on a remote one", () => {
    const base = workspacesMessage().workspaces[0];
    const reason = "The record of this workspace could not be read with the account's key.";
    const { view } = initPage([
      { ...base, record_sync_failure: reason },
      { ...base, id: "agent-quiet", name: "quiet" },
      {
        ...base,
        id: "agent-bb22",
        host_id: "host-cc33",
        name: "elsewhere",
        is_remote: true,
        remote_kind: "cloud",
        location: "Imbue Cloud",
        record_sync_failure: reason,
      },
    ]);

    const [failing, quiet, remote] = withAttr(view(), "data-row-kind");
    for (const card of [failing, remote]) {
      expect(badgesOf(card)).toContainEqual(["Not synced", "warn"]);
      const chip = required(withAttr(card, "data-badge").find((v) => attrsOf(v)["data-badge"] === "record-sync"));
      expect(attrsOf(chip)["data-tooltip"]).toBe(
        `This workspace's changes aren't reaching your account from this computer. ${reason}`,
      );
    }
    expect(badgesOf(quiet).map(([label]) => label)).not.toContain("Not synced");
    // The chip says something is owed; it does not keep the workspace from being opened.
    expect(attrsOf(failing).role).toBe("button");
  });

  it("draws a create attempt and a remote record as cards with their badges, the remote one removable", () => {
    const base = workspacesMessage().workspaces[0];
    const { view } = initPage([
      { ...base, id: "create-attempt-1", name: "newbie", create_attempt_state: "interrupted" },
      {
        ...base,
        id: "agent-bb22",
        host_id: "host-cc33",
        name: "elsewhere",
        is_remote: true,
        remote_kind: "other_device",
        location: "Laptop",
        backup_access: "locked",
      },
    ]);

    const rendered = view();
    const kinds = withAttr(rendered, "data-row-kind").map((v) => attrsOf(v)["data-row-kind"]);
    expect(kinds).toEqual(["create-attempt", "remote"]);
    const [attempt, remote] = withAttr(rendered, "data-row-kind");
    expect(badgesOf(attempt)).toEqual([["Interrupted", "warn"]]);
    expect(allText(remote)).toContain("on Laptop");
    const remove = withAttr(remote, "aria-label").find((v) => attrsOf(v)["aria-label"] === "Remove from this list");
    expect(remove).toBeDefined();
    // Backups it cannot reach stays listed, inert, saying why on hover.
    const backups = menuItem(remote, "Backups");
    expect(backups.isDisabled).toBe(true);
    expect(backups.title).toContain("master password");
  });

  it.each([
    ["confirming", "Confirming removal…", "neutral", true],
    ["running", "Destroying…", "neutral", true],
    ["failed", "Removal failed", "alarm", false],
  ])("draws a workspace whose destroy is %s as a card with its one badge", async (status, label, tone, isSpinning) => {
    const { redraw, view } = initPageOnAlicesHub({
      fetchImpl: recordingFetch(() =>
        Promise.resolve(
          jsonResponse({ ...SETTLED_LANDING_EXTRAS, destroying_status_by_agent_id: { "agent-aa11": status } }),
        ),
      ).fetchImpl,
    });
    await vi.waitFor(() => expect(redraw).toHaveBeenCalled());

    const card = required(
      withAttr(view(), "data-row-kind").find((v) => attrsOf(v)["data-row-kind"] === "destroying"),
    );
    expect(attrsOf(card)["data-agent-id"]).toBe("agent-aa11");
    const badge = required(collectVnodes(card).find((v) => v.tag === HomeBadge));
    expect([allText(badge), attrsOf(badge).tone, attrsOf(badge).isSpinning]).toEqual([label, tone, isSpinning]);
  });
  it("draws a workspace another client is creating as one card that cannot be opened, with no way to remove it", () => {
    const base = workspacesMessage().workspaces[0];
    const { view } = initPage([
      { ...base, id: "agent-being-made", name: "newbie", create_attempt_state: "creating", is_remote: true },
      { ...base, id: "agent-own-create", name: "mine", create_attempt_state: "creating" },
    ]);

    const cards = withAttr(view(), "data-row-kind");
    expect(cards.map((card) => attrsOf(card)["data-row-kind"])).toEqual(["create-attempt", "create-attempt"]);
    const [elsewhere, own] = cards;
    expect(badgesOf(elsewhere)).toEqual([["Creating…", "neutral"]]);
    // A card that opens is a button; one that offers nothing is not.
    expect(attrsOf(elsewhere).role).toBeUndefined();
    expect(attrsOf(elsewhere).onclick).toBeUndefined();
    expect(attrsOf(own).role).toBe("button");
    expect(
      withAttr(elsewhere, "aria-label").some((v) => attrsOf(v)["aria-label"] === "Remove from this list"),
    ).toBe(false);
  });
});

describe("your apps", () => {
  it("lists each live workspace's apps as icons named by the workspace, opening through the shell", () => {
    const base = workspacesMessage().workspaces[0];
    const { shell, view } = initPage([
      {
        ...base,
        apps: [
          { name: "reading-list", display_name: "Reading List", label: "reading-list-k3j9x2ab", icon_version: "abc123" },
          { name: "zenbox", display_name: "zenbox", label: "", icon_version: "" },
        ],
      },
    ]);
    const open = vi.spyOn(shell, "openWorkspaceApp").mockImplementation(() => undefined);

    selectTab(view(), "apps");
    const rendered = view();
    const icons = appIcons(rendered);
    expect(icons.map((icon) => [attrsOf(icon).name, attrsOf(icon).subtitle, attrsOf(icon).iconUrl])).toEqual([
      ["Reading List", "alpha", "/ui/api/workspaces/agent-aa11/apps/reading-list/icon.svg?v=abc123"],
      ["zenbox", "alpha", null],
    ]);
    (attrsOf(icons[0]).onOpen as () => void)();
    expect(open).toHaveBeenCalledTimes(1);
    expect(open.mock.calls[0][1].name).toBe("reading-list");
    // With nothing shared, the section offers the pasted-link input in place of an empty state.
    expect(byId(rendered, "landing-no-shared-apps")).toBeUndefined();
    expect(attrsOf(required(byId(rendered, "shared-with-me-app-link"))).placeholder).toBe(
      "Paste an app link you were given",
    );
    expect(byId(rendered, "shared-with-me-add-app-link")).toBeDefined();
  });

  it("dims a blocked workspace's app icons as its card is not clickable, saying so in the tooltip", () => {
    const base = workspacesMessage().workspaces[0];
    const app = { name: "reading-list", display_name: "Reading List", label: "reading-list-k3j9x2ab", icon_version: "" };
    const { view } = initPage([
      { ...base, apps: [app] },
      { ...base, id: "agent-bb22", name: "beta", key_state: "locked", apps: [app] },
    ]);

    selectTab(view(), "apps");
    const icons = appIcons(view());
    expect(icons.map((icon) => [attrsOf(icon).subtitle, attrsOf(icon).isDisabled])).toEqual([
      ["alpha", false],
      ["beta", true],
    ]);
    expect(attrsOf(icons[0]).title).toBeUndefined();
    expect(String(attrsOf(icons[1]).title)).toContain("cannot be opened");
  });

  it("lists no app of a workspace whose destroy is in flight, as its card cannot be entered either", async () => {
    const base = workspacesMessage().workspaces[0];
    const app = { name: "reading-list", display_name: "Reading List", label: "reading-list-k3j9x2ab", icon_version: "" };
    const { redraw, view } = initPageOnAlicesHub({
      workspaces: [
        { ...base, apps: [app] },
        { ...base, id: "agent-bb22", name: "beta", apps: [app] },
      ],
      fetchImpl: recordingFetch(() =>
        Promise.resolve(
          jsonResponse({ ...SETTLED_LANDING_EXTRAS, destroying_status_by_agent_id: { "agent-bb22": "running" } }),
        ),
      ).fetchImpl,
    });
    await vi.waitFor(() => expect(redraw).toHaveBeenCalled());

    selectTab(view(), "apps");
    expect(appIcons(view()).map((icon) => attrsOf(icon).subtitle)).toEqual(["alpha"]);
  });

  it("says so when no workspace has an app yet", () => {
    const { view } = initPage();
    selectTab(view(), "apps");
    expect(byId(view(), "landing-no-own-apps")).toBeDefined();
  });
});
