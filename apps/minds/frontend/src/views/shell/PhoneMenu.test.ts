// @vitest-environment jsdom
//
// The phone bar's More menu: what it lists on each platform, and what each row does.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createEmptyStores } from "../../models/boot";
import type { PlatformAdapter } from "../../platform/adapter";
import type { Capabilities } from "../../platform/capabilities";
import type { AnyVnode } from "../../testing";
import {
  accountEntry,
  accountsMessage,
  allText,
  attrsOf,
  byId,
  collectVnodes,
  jsonResponse,
  platformOverFetch,
  recordingFetch,
  required,
  sharedWorkspaceEntry,
  withoutComputer,
  workspacesMessage,
} from "../../testing";
import { BugReportContactDialog, COMMUNITY_SLACK_URL, PhoneMenu, SUPPORT_EMAIL } from "./PhoneMenu";
import { ShellState } from "./shell-state";

// The adapter the menu finds as the running app's.
const running = vi.hoisted(() => ({
  platform: null as PlatformAdapter | null,
}));
vi.mock("../../platform/current", async (importOriginal) => {
  const original = await importOriginal<typeof import("../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

const ALICE = accountEntry();
const WORKSPACE = workspacesMessage().workspaces[0];
const WORKSPACE_PATH = `/workspace/${WORKSPACE.id}`;
const HOME_PATH = `/account/${ALICE.user_id}/`;
const SHARED = sharedWorkspaceEntry({ status: "accepted" });
const CHOOSE_ACCOUNT_URL = "/login?choose=1&next=%2Fweb%2F";

/** A window on Alice's account, on a platform like the web's: no computer, and the account chosen on a page of its
 * own. `capabilities` changes what that platform can do. */
function makeShell(capabilities: Partial<Capabilities> = {}): ShellState {
  const backend = recordingFetch(() => Promise.resolve(jsonResponse({})));
  const platform = withoutComputer(platformOverFetch(backend.fetchImpl), {
    hasAccountChoicePage: true,
    hasMachinePermissions: true,
    ...capabilities,
  });
  running.platform = Object.create(platform, {
    account: {
      value: {
        ...platform.account,
        sessions: { ...platform.account.sessions, chooseAccountUrl: () => CHOOSE_ACCOUNT_URL },
      },
    },
  }) as PlatformAdapter;
  const shell = new ShellState(createEmptyStores(), undefined, undefined, undefined, undefined, running.platform);
  shell.accountId = ALICE.user_id;
  shell.stores.workspaces.applyWorkspacesMessage(workspacesMessage({ workspaces: [WORKSPACE, SHARED] }));
  shell.stores.accounts.applyAccountsMessage(accountsMessage([ALICE], ALICE.user_id));
  return shell;
}

afterEach(() => {
  running.platform = null;
  vi.restoreAllMocks();
});

/** What the menu's view returns on `route`: null while the menu is closed. */
function drawMenu(shell: ShellState, route: string): unknown {
  vi.spyOn(m.route, "get").mockReturnValue(route);
  const instance = PhoneMenu() as unknown as m.Component;
  return (instance.view as unknown as (v: m.Vnode) => unknown).call(
    instance,
    m(instance, { shell, routePath: route.split("?")[0] } as unknown as m.Attributes) as m.Vnode,
  );
}

/** The menu as the Shell draws it on `route`, open. */
function openMenu(shell: ShellState, route: string): AnyVnode[] {
  shell.openPhoneMenu();
  return collectVnodes(drawMenu(shell, route));
}

function rowIds(nodes: AnyVnode[]): string[] {
  return nodes.map((vnode) => attrsOf(vnode).id).filter((id): id is string => typeof id === "string" && id.startsWith("phone-menu-") && id !== "phone-menu-backdrop");
}

function press(nodes: AnyVnode[], id: string): void {
  (attrsOf(required(byId(nodes, id))).onclick as () => void)();
}

describe("PhoneMenu", () => {
  it("draws nothing while it is closed", () => {
    expect(drawMenu(makeShell(), HOME_PATH)).toBeNull();
  });

  it("lists Notifications, Report a bug, Settings and the account on Home, and Share as well in a workspace of the account's own", () => {
    expect(rowIds(openMenu(makeShell(), HOME_PATH))).toEqual([
      "phone-menu-notifications",
      "phone-menu-help",
      "phone-menu-settings",
      "phone-menu-account",
    ]);
    const inWorkspace = openMenu(makeShell(), WORKSPACE_PATH);
    expect(rowIds(inWorkspace)).toEqual([
      "phone-menu-notifications",
      "phone-menu-help",
      "phone-menu-settings",
      "phone-menu-share",
      "phone-menu-account",
    ]);
    expect(allText(required(byId(inWorkspace, "phone-menu-notifications")))).toBe("Notifications");
  });

  it("offers no Share in a workspace someone else shared", () => {
    expect(rowIds(openMenu(makeShell(), `/workspace/${SHARED.id}`))).not.toContain("phone-menu-share");
  });

  it("opens the feed, Settings and Share through the shell, and closes itself", () => {
    const shell = makeShell();
    const switchToNotifications = vi.spyOn(shell, "switchToNotifications").mockImplementation(() => undefined);
    const openSettingsFromBar = vi.spyOn(shell, "openSettingsFromBar").mockImplementation(() => undefined);
    const pressShare = vi.spyOn(shell, "pressShare").mockImplementation(() => undefined);

    press(openMenu(shell, WORKSPACE_PATH), "phone-menu-notifications");
    expect(switchToNotifications).toHaveBeenCalledOnce();
    expect(shell.isPhoneMenuOpen).toBe(false);

    press(openMenu(shell, WORKSPACE_PATH), "phone-menu-settings");
    expect(openSettingsFromBar).toHaveBeenCalledOnce();
    expect(shell.isPhoneMenuOpen).toBe(false);

    press(openMenu(shell, WORKSPACE_PATH), "phone-menu-share");
    expect(pressShare).toHaveBeenCalledOnce();
    expect(shell.isPhoneMenuOpen).toBe(false);
  });

  it("says where to write about a bug where there is no computer to file a report from", () => {
    const shell = makeShell();
    const openHelp = vi.spyOn(shell, "openHelp").mockImplementation(() => undefined);

    press(openMenu(shell, HOME_PATH), "phone-menu-help");

    expect(openHelp).not.toHaveBeenCalled();
    expect(shell.isBugReportContactOpen).toBe(true);
    expect(shell.isPhoneMenuOpen).toBe(false);
  });

  it("opens the bug report where a computer can file one", () => {
    const shell = makeShell({ hasComputer: true });
    const openHelp = vi.spyOn(shell, "openHelp").mockImplementation(() => undefined);

    press(openMenu(shell, HOME_PATH), "phone-menu-help");

    expect(openHelp).toHaveBeenCalledOnce();
    expect(shell.isBugReportContactOpen).toBe(false);
  });

  it("names the account and links to the page that chooses another", () => {
    const shell = makeShell();
    const account = required(byId(openMenu(shell, HOME_PATH), "phone-menu-account"));

    expect(account.tag).toBe("a");
    expect(attrsOf(account).href).toBe(CHOOSE_ACCOUNT_URL);
    expect(allText(account)).toContain(ALICE.email);
    expect(allText(account)).toContain("Switch account");
    (attrsOf(account).onclick as () => void)();
    expect(shell.isPhoneMenuOpen).toBe(false);
  });

  it("opens the account menu instead where several accounts are signed in at once", () => {
    const shell = makeShell({ hasAccountChoicePage: false, hasMultipleAccounts: true });
    const account = required(byId(openMenu(shell, HOME_PATH), "phone-menu-account"));

    expect(account.tag).toBe("button");
    (attrsOf(account).onclick as () => void)();
    expect(shell.isAccountSwitcherOpen).toBe(true);
    expect(shell.isPhoneMenuOpen).toBe(false);
  });

  it("leaves the account row out where there is no other account to go to", () => {
    const shell = makeShell({ hasAccountChoicePage: false });
    expect(rowIds(openMenu(shell, HOME_PATH))).not.toContain("phone-menu-account");
  });

  it("counts the waiting notifications on their row", () => {
    const shell = makeShell();
    shell.stores.notifications.applyNotificationsMessage({ entries: [], unresolved_count: 4 });
    const badge = required(byId(openMenu(shell, HOME_PATH), "phone-menu-notifications-badge"));
    expect(attrsOf(badge).count).toBe(4);
  });
});

describe("BugReportContactDialog", () => {
  function dialogNodes(shell: ShellState): AnyVnode[] {
    const instance = BugReportContactDialog() as unknown as m.Component;
    const root = (instance.view as unknown as (v: m.Vnode) => unknown).call(
      instance,
      m(instance, { shell } as unknown as m.Attributes) as m.Vnode,
    );
    return collectVnodes(root);
  }

  it("links to the community Slack and the support address, and closes", () => {
    const shell = makeShell();
    shell.openBugReportContact();
    const nodes = dialogNodes(shell);

    expect(attrsOf(required(byId(nodes, "bug-report-contact-dialog"))).isOpen).toBe(true);
    expect(attrsOf(required(byId(nodes, "bug-report-contact-slack"))).href).toBe(COMMUNITY_SLACK_URL);
    expect(attrsOf(required(byId(nodes, "bug-report-contact-email"))).href).toBe(`mailto:${SUPPORT_EMAIL}`);

    (attrsOf(required(byId(nodes, "bug-report-contact-dialog"))).onClose as () => void)();
    expect(shell.isBugReportContactOpen).toBe(false);
    expect(attrsOf(required(byId(dialogNodes(shell), "bug-report-contact-dialog"))).isOpen).toBe(false);
  });
});
