// @vitest-environment jsdom
//
// The shell on a platform with no computer of the user's behind it: the bar,
// the menus and a workspace's frame draw there, and offer nothing a missing
// capability hides.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, registerAppContext } from "../../app-context";
import { embedContract } from "../../embedContract";
import { createEmptyStores } from "../../models/boot";
import { FORWARD_PAGE_SPINNER_ONLY_MS } from "../../models/forwardPages";
import { LOCAL_PROFILE_USER_ID } from "../../models/providers";
import { FakeReportingChoice } from "../../platform/account/reportingChoice.testing";
import type { PlatformAdapter } from "../../platform/adapter";
import type { Capabilities } from "../../platform/capabilities";
import type { AnyVnode } from "../../testing";
import {
  accountEntry,
  accountsMessage,
  allText,
  attrsOf,
  buttonLabelled,
  byId,
  classTokensOf,
  collectVnodes,
  jsonResponse,
  mountInBody,
  platformOverFetch,
  recordingFetch,
  required,
  secondAccountEntry,
  settle,
  settleAndRedraw,
  sharedWorkspaceEntry,
  SHARED_WORKSPACE_DOMAIN,
  signInSessionOf,
  withAttr,
  withCapabilities,
  withMachineCredentials,
  withReportingChoice,
  withoutComputer,
  workspacesMessage,
} from "../../testing";
import { NotificationsUiController } from "../../models/notificationsUi";
import { createConnectorClientPermissions } from "../../platform/connector/clientPermissions";
import type { ConnectorClientPermissions } from "../../platform/connector/clientPermissions";
import {
  FakeClientPermissionsConnector,
  keepingClientPermissionsIn,
} from "../../platform/connector/clientPermissions.testing";
import { ReportingQuestionModal } from "../components/ReportingQuestionModal";
import { AccountSwitcherMenu } from "./AccountSwitcher";
import type { ShellAttrs } from "./Shell";
import { Shell } from "./Shell";
import { SignInLayer } from "./SignInLayer";
import { setPhoneLayoutForTests } from "./phone";
import { ShellState } from "./shell-state";
import { Titlebar } from "./Titlebar";
import { WorkspaceFrame, buildEmbedHandlers } from "./WorkspaceFrame";

// The adapter the shell finds as the running app's. The singletons a module
// makes as it is imported take the real one, as they do in the app.
const running = vi.hoisted(() => ({
  platform: null as PlatformAdapter | null,
}));
vi.mock("../../platform/current", async (importOriginal) => {
  const original =
    await importOriginal<typeof import("../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

const ALICE = accountEntry();
const WORKSPACE = workspacesMessage().workspaces[0];
const WORKSPACE_PATH = `/workspace/${WORKSPACE.id}`;

let requests: string[] = [];

/** A window on Alice's account showing her workspace, on an adapter with no computer and the capabilities given back.
 * `isListRead` false leaves its workspaces list as it stands before anything has answered; `adapt` makes the adapter
 * the window runs on from that one. */
function shellWithoutComputer(
  capabilities: Partial<Capabilities> = {},
  isListRead = true,
  adapt: (platform: PlatformAdapter) => PlatformAdapter = (platform) => platform,
): ShellState {
  const backend = recordingFetch(() => Promise.resolve(jsonResponse({})));
  requests = backend.requests;
  const platform = adapt(withoutComputer(
    platformOverFetch(backend.fetchImpl),
    capabilities,
  ));
  running.platform = platform;
  const shell = new ShellState(
    createEmptyStores(),
    undefined,
    undefined,
    undefined,
    undefined,
    platform,
  );
  shell.accountId = ALICE.user_id;
  if (isListRead) shell.stores.workspaces.applyWorkspacesMessage(workspacesMessage());
  shell.stores.accounts.applyAccountsMessage(
    accountsMessage([ALICE, secondAccountEntry()], ALICE.user_id),
  );
  registerAppContext({ stores: shell.stores, shell });
  vi.spyOn(m.route, "get").mockReturnValue(WORKSPACE_PATH);
  return shell;
}

afterEach(() => {
  document.body.replaceChildren();
  clearAppContextForTests();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
  running.platform = null;
  setPhoneLayoutForTests(null);
  document.documentElement.removeAttribute("data-titlebar-hidden");
  document.documentElement.style.removeProperty("--titlebar-height");
  document.documentElement.style.removeProperty("--titlebar-bg");
  document.documentElement.style.removeProperty("--workspace-accent");
});

function renderBar(shell: ShellState): AnyVnode[] {
  const instance = Titlebar() as unknown as m.Component;
  const vnode = m(instance, {
    shell,
    routePath: WORKSPACE_PATH,
  } as unknown as m.Attributes) as m.Vnode;
  return collectVnodes(
    (instance.view as unknown as (v: m.Vnode) => unknown).call(instance, vnode),
  );
}

describe("the titlebar with no computer", () => {
  it("keeps the way home, the workspace and Settings, and drops what the computer carries out", () => {
    const bar = renderBar(shellWithoutComputer());

    expect(byId(bar, "home-btn")).toBeDefined();
    expect(byId(bar, "workspace-switcher-btn")).toBeDefined();
    expect(byId(bar, "settings-btn")).toBeDefined();
    // Sharing is a page of the workspace's settings, which every platform reads.
    expect(byId(bar, "share-btn")).toBeDefined();
    // A bug report has nowhere to go from here, and the notification feed
    // has nothing in it where no workspace's requests are read either.
    expect(byId(bar, "help-toggle")).toBeUndefined();
    expect(byId(bar, "notifications-toggle")).toBeUndefined();
  });

  it("offers Report a bug wherever a report can be filed, with no computer behind the page", () => {
    const shell = shellWithoutComputer({ hasBugReports: true });
    const routeSet = vi
      .spyOn(m.route, "set")
      .mockImplementation(() => undefined);

    const button = required(byId(renderBar(shell), "help-toggle"));
    expect(attrsOf(button)["aria-label"]).toBe("Report a bug");
    (attrsOf(button).onclick as () => void)();

    expect(routeSet).toHaveBeenCalledWith(
      "/help",
      expect.objectContaining({ account: ALICE.user_id }),
      undefined,
    );
  });

  it("keeps the bell where a workspace's requests are answered, with no computer and no bug report", () => {
    const bar = renderBar(shellWithoutComputer({ hasMachinePermissions: true }));

    expect(byId(bar, "notifications-toggle")).toBeDefined();
    expect(byId(bar, "help-toggle")).toBeUndefined();
  });

  it("offers a change of account only where a window can hold more than one, or the account is chosen on a page of its own", () => {
    expect(
      byId(renderBar(shellWithoutComputer()), "account-switcher-btn"),
    ).toBeUndefined();
    clearAppContextForTests();

    expect(
      byId(
        renderBar(shellWithoutComputer({ hasMultipleAccounts: true })),
        "account-switcher-btn",
      ),
    ).toBeDefined();
    clearAppContextForTests();

    expect(
      byId(
        renderBar(shellWithoutComputer({ hasAccountChoicePage: true })),
        "account-switcher-btn",
      ),
    ).toBeDefined();
  });

  /** The ids of the right group's text and icon buttons, in the bar's order. */
  function rightGroupIds(bar: AnyVnode[]): string[] {
    const right = ["share-btn", "download-app-link", "notifications-toggle", "help-toggle", "settings-btn"];
    return bar.map((vnode) => String(attrsOf(vnode).id)).filter((id) => right.includes(id));
  }

  /** The adapter `platform`, with the connector's download page as where the desktop app is downloaded. */
  function withDownloadPage(platform: PlatformAdapter): PlatformAdapter {
    return Object.create(platform, {
      account: {
        value: {
          ...platform.account,
          sessions: { ...platform.account.sessions, desktopDownloadUrl: () => "/downloads" },
        },
      },
    }) as PlatformAdapter;
  }

  const BAR_CAPABILITIES: Partial<Capabilities> = { hasMachinePermissions: true, hasBugReports: true };

  /** A window on a client that links to the desktop app's download page. */
  function shellWithDownloadLink(): ShellState {
    return shellWithoutComputer({ ...BAR_CAPABILITIES, hasDesktopDownloadPage: true }, true, withDownloadPage);
  }

  it("links to the desktop app's download page in a tab of its own where the client offers one, its text buttons ahead of the icons", () => {
    const bar = renderBar(shellWithDownloadLink());

    const link = required(byId(bar, "download-app-link"));
    expect(link.tag).toBe("a");
    expect(attrsOf(link)).toMatchObject({ href: "/downloads", target: "_blank", rel: "noopener" });
    expect(allText(link)).toBe("Download the app");
    expect(rightGroupIds(bar)).toEqual([
      "share-btn",
      "download-app-link",
      "notifications-toggle",
      "help-toggle",
      "settings-btn",
    ]);
  });

  it("draws no download link where the client offers none, Share still ahead of the icons", () => {
    const bar = renderBar(shellWithoutComputer(BAR_CAPABILITIES, true, withDownloadPage));

    expect(byId(bar, "download-app-link")).toBeUndefined();
    expect(rightGroupIds(bar)).toEqual(["share-btn", "notifications-toggle", "help-toggle", "settings-btn"]);
  });

  it("leaves the download link's label to screen readers below a tablet's width, where its icon stands alone", () => {
    const bar = renderBar(shellWithDownloadLink());

    const parts = collectVnodes(required(byId(bar, "download-app-link")).children);
    expect(parts.map((part) => attrsOf(part).name).filter((name) => name !== undefined)).toEqual(["download"]);
    const label = required(parts.find((part) => part.tag === "span"));
    expect(allText(label)).toBe("Download the app");
    expect(classTokensOf(label)).toContain("max-md:sr-only");
  });

  it("draws no download link on a phone, whose download page only says to open it on a computer", () => {
    setPhoneLayoutForTests(true);
    const bar = renderBar(shellWithDownloadLink());

    expect(byId(bar, "phone-menu-btn")).toBeDefined();
    expect(byId(bar, "download-app-link")).toBeUndefined();
  });

  it("hides the download link with the other buttons while a flyout raises their copies", () => {
    const shell = shellWithDownloadLink();
    shell.openWorkspaceSwitcher();

    expect(classTokensOf(required(byId(renderBar(shell), "download-app-link")))).toContain("invisible");
  });

  it("marks waiting permission requests on the gear only where permissions can be answered", () => {
    const waiting = (capabilities: Partial<Capabilities>): boolean => {
      const shell = shellWithoutComputer(capabilities);
      shell.stores.requests.applyRequestsMessage({
        count: 1,
        request_ids: ["request-1"],
        workspace_agent_ids: [WORKSPACE.id],
      });
      const isMarked =
        byId(renderBar(shell), "permissions-badge") !== undefined;
      clearAppContextForTests();
      return isMarked;
    };

    expect(waiting({})).toBe(false);
    expect(waiting({ hasMachinePermissions: true })).toBe(true);
  });
});

describe("the account menu", () => {
  function menuOf(shell: ShellState): unknown {
    shell.isAccountSwitcherOpen = true;
    const instance = AccountSwitcherMenu() as unknown as m.Component;
    const vnode = m(instance, { shell } as unknown as m.Attributes) as m.Vnode;
    return (instance.view as unknown as (v: m.Vnode) => unknown).call(
      instance,
      vnode,
    );
  }

  function menuAccountIds(capabilities: Partial<Capabilities>): string[] {
    return withAttr(
      menuOf(shellWithoutComputer(capabilities)),
      "data-account-id",
    ).map((row) => String(attrsOf(row)["data-account-id"]));
  }

  it("offers a new account only where a window can hold more than one, and the page that chooses the account only where there is one", () => {
    const several = collectVnodes(
      menuOf(shellWithoutComputer({ hasMultipleAccounts: true })),
    );
    expect(byId(several, "account-switcher-add")).toBeDefined();
    expect(byId(several, "account-switcher-choose")).toBeUndefined();
    clearAppContextForTests();

    const shell = shellWithoutComputer({ hasAccountChoicePage: true });
    const platform = running.platform as PlatformAdapter;
    running.platform = Object.create(platform, {
      account: {
        value: {
          ...platform.account,
          sessions: {
            ...platform.account.sessions,
            chooseAccountUrl: () => "/login?choose=1&next=%2Fweb%2F",
          },
        },
      },
    }) as PlatformAdapter;
    const menu = menuOf(shell);
    const one = collectVnodes(menu);

    expect(byId(one, "account-switcher-add")).toBeUndefined();
    const choose = required(byId(one, "account-switcher-choose"));
    expect(choose.tag).toBe("a");
    expect(attrsOf(choose)).toMatchObject({
      role: "menuitem",
      href: "/login?choose=1&next=%2Fweb%2F",
    });
    expect(allText(choose)).toBe("Switch account...");
    // The account the page is for is listed, marked as the window's own.
    expect(
      withAttr(menu, "data-account-id")
        .filter((row) => attrsOf(row)["aria-current"] === "true")
        .map((row) => attrsOf(row)["data-account-id"]),
    ).toEqual([ALICE.user_id]);

    // Following the link is a choice like any other row's: the menu closes.
    (attrsOf(choose).onclick as () => void)();
    expect(shell.isAccountSwitcherOpen).toBe(false);
  });

  it("lists the device's own workspaces only where a workspace can be under no account", () => {
    expect(menuAccountIds({ hasMultipleAccounts: true })).not.toContain(
      LOCAL_PROFILE_USER_ID,
    );
    clearAppContextForTests();

    expect(
      menuAccountIds({ hasMultipleAccounts: true, hasDeviceAccount: true }),
    ).toContain(LOCAL_PROFILE_USER_ID);
  });
});

describe("the shell around a workspace with no computer", () => {
  /** What a Shell on the workspace's route is given, with `shell` reading that route as its own. */
  function shellAttrsOnWorkspace(shell: ShellState): ShellAttrs {
    Object.assign(shell, { currentRoutePath: () => WORKSPACE_PATH });
    return {
      shell,
      routePath: WORKSPACE_PATH,
      workspaceParam: WORKSPACE.id,
      content: m("div#routed-content"),
      homeContent: m("div#home-content"),
      behindContent: null,
      settingsContent: null,
    };
  }

  function renderShell(shell: ShellState): AnyVnode[] {
    const instance = Shell() as unknown as m.Component;
    const vnode = m(instance, shellAttrsOnWorkspace(shell) as unknown as m.Attributes) as m.Vnode;
    return collectVnodes(
      (instance.view as unknown as (v: m.Vnode) => unknown).call(
        instance,
        vnode,
      ),
    );
  }

  /** The page in the mounted frame saying whether it wants the bar, as its message reaches the window from the
   * workspace's own origin, and the draw the frame asks for. */
  function frameSaysTitlebarWanted(root: HTMLElement, isWanted: boolean): void {
    const frame = root.querySelector<HTMLIFrameElement>("#content-frame");
    if (frame === null) throw new Error("no workspace frame is mounted");
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { type: embedContract.TITLEBAR_WANTED, isWanted },
        origin: `http://${WORKSPACE.id}.localhost`,
        source: frame.contentWindow,
      }),
    );
    m.redraw.sync();
  }

  it("draws the bar and the workspace's frame, with no account menu and no offer of an app setting", () => {
    const shell = shellWithoutComputer();

    const tree = renderShell(shell);

    expect(tree.some((vnode) => vnode.tag === Titlebar)).toBe(true);
    expect(tree.some((vnode) => vnode.tag === WorkspaceFrame)).toBe(true);
    expect(tree.some((vnode) => vnode.tag === AccountSwitcherMenu)).toBe(false);
    expect(requests).toEqual([]);
  });

  it("holds the account menu where the account is chosen on a page of its own", () => {
    const tree = renderShell(
      shellWithoutComputer({ hasAccountChoicePage: true }),
    );

    expect(tree.some((vnode) => vnode.tag === AccountSwitcherMenu)).toBe(true);
  });

  it("gives the bar's room to the page while a phone's workspace asks for it, and takes it back", () => {
    setPhoneLayoutForTests(true);
    const shell = shellWithoutComputer({ hasMachinePermissions: true });
    const root = mountInBody(() => m(Shell, shellAttrsOnWorkspace(shell)));
    const html = document.documentElement;
    expect(root.querySelector("#minds-titlebar")).not.toBeNull();
    expect(html.hasAttribute("data-titlebar-hidden")).toBe(false);

    frameSaysTitlebarWanted(root, false);
    expect(root.querySelector("#minds-titlebar")).toBeNull();
    // Everything under the bar places itself by this, which the stylesheet declares once, as the bar's height.
    expect(html.style.getPropertyValue("--titlebar-height")).toBe("0px");
    expect(html.hasAttribute("data-titlebar-hidden")).toBe(true);

    frameSaysTitlebarWanted(root, true);
    expect(root.querySelector("#minds-titlebar")).not.toBeNull();
    expect(html.style.getPropertyValue("--titlebar-height")).toBe("");
    expect(html.hasAttribute("data-titlebar-hidden")).toBe(false);
    m.mount(root, null);
  });

  it("draws the bar that comes back on the workspace's color, as the one put away was", () => {
    setPhoneLayoutForTests(true);
    const shell = shellWithoutComputer({ hasMachinePermissions: true });
    // The router paints the accent ahead of each draw, as here.
    const root = mountInBody(() => {
      shell.repaintAccentForCurrentRoute();
      return m(Shell, shellAttrsOnWorkspace(shell));
    });
    const isOnAccent = (): boolean | undefined =>
      root.querySelector("#minds-titlebar")?.classList.contains("titlebar-surface");
    expect(isOnAccent()).toBe(true);

    shell.isTitlebarHiddenByWorkspace = true;
    m.redraw.sync();
    expect(isOnAccent()).toBeUndefined();

    shell.isTitlebarHiddenByWorkspace = false;
    m.redraw.sync();
    expect(isOnAccent()).toBe(true);
  });

  it("draws the bar again once the frame is loaded anew, without waiting for its page to ask", () => {
    setPhoneLayoutForTests(true);
    const shell = shellWithoutComputer({ hasMachinePermissions: true });
    const root = mountInBody(() => m(Shell, shellAttrsOnWorkspace(shell)));
    shell.isTitlebarHiddenByWorkspace = true;
    m.redraw.sync();
    expect(root.querySelector("#minds-titlebar")).toBeNull();
    const redrawNow = m.redraw.sync;
    const redraw = vi.spyOn(m, "redraw").mockImplementation(() => undefined);

    shell.workspaceFrame?.reload();

    expect(shell.isTitlebarHiddenByWorkspace).toBe(false);
    expect(redraw).toHaveBeenCalledTimes(1);
    redrawNow();
    expect(root.querySelector("#minds-titlebar")).not.toBeNull();
  });

  it("draws the bar again over a workspace that stops, whose frame the chrome's own notice covers", () => {
    setPhoneLayoutForTests(true);
    const shell = shellWithoutComputer({ hasMachinePermissions: true });
    const root = mountInBody(() => m(Shell, shellAttrsOnWorkspace(shell)));
    frameSaysTitlebarWanted(root, false);
    expect(root.querySelector("#minds-titlebar")).toBeNull();

    republishAt(shell, "STOPPED");
    // One draw puts the notice up; the frame asks for the next, which is the bar's.
    m.redraw.sync();
    m.redraw.sync();

    expect(root.querySelector("#forward-page-overlay")?.textContent).toContain("This workspace is stopped");
    expect(root.querySelector("#minds-titlebar")).not.toBeNull();
    m.mount(root, null);
  });

  it("hangs the notification feed from the bell, the bar having no Report a bug to align it to", () => {
    const shell = shellWithoutComputer({ hasMachinePermissions: true });
    const root = mountInBody(() => m(Shell, shellAttrsOnWorkspace(shell)));
    // jsdom lays nothing out, so the bar's buttons are given the boxes a 1024px window draws them at.
    const bell = root.querySelector<HTMLElement>("#notifications-toggle");
    const gear = root.querySelector<HTMLElement>("#settings-btn");
    if (bell === null || gear === null) throw new Error("the bar drew no bell or no gear");
    bell.getBoundingClientRect = () => ({ left: 880, top: 8, width: 28, height: 28 }) as DOMRect;
    gear.getBoundingClientRect = () => ({ left: 912, top: 8, width: 28, height: 28 }) as DOMRect;
    expect(root.querySelector("#help-toggle")).toBeNull();

    bell.click();
    m.redraw.sync();

    const panel = root.querySelector<HTMLElement>("#notifications-panel");
    // Under the bell's bottom edge, its right edge on the bell's: 1024 - (880 + 28).
    expect(panel?.style.top).toBe("36px");
    expect(panel?.style.right).toBe("116px");
    // Joined to the bell, which is raised and lit above its corner.
    expect(panel?.classList.contains("rounded-tr-none")).toBe(true);
    expect(root.querySelector("#notifications-toggle-raised")?.getAttribute("aria-selected")).toBe("true");
    m.mount(root, null);
  });

  it("hands its sign-in layer the browser sign-in a platform has to show, and none where the platform shows none", () => {
    const shell = shellWithoutComputer();
    const layerSession = (): unknown =>
      attrsOf(
        required(
          renderShell(shell).find((vnode) => vnode.tag === SignInLayer),
        ),
      ).session;
    const withoutOne = layerSession();
    const session = signInSessionOf({
      service: "Slack",
      phase: "SIGNING_IN",
      frameUrl: "https://ta-screen-1.w.modal.host/?owner_token=t&strip=off",
      tabUrl: "https://ta-screen-1.w.modal.host/?owner_token=t&strip=off",
    });
    const platform = running.platform;
    if (platform === null) throw new Error("no platform is running");
    running.platform = withMachineCredentials(platform, {
      signInSession: () => session,
    });

    expect(withoutOne).toBeNull();
    expect(layerSession()).toBe(session);
  });

  /** Republish the shell's one workspace at `liveness`. */
  function republishAt(shell: ShellState, liveness: string): void {
    shell.stores.workspaces.applyWorkspacesMessage(
      workspacesMessage({ workspaces: [{ ...WORKSPACE, liveness }] }),
    );
  }

  function mountFrame(shell: ShellState, workspaceAnyId: string = WORKSPACE.id): HTMLElement {
    return mountInBody(() =>
      m(WorkspaceFrame, {
        shell,
        workspaceAnyId,
        soloWindowId: null,
        isSoloReopened: false,
      }),
    );
  }

  it("mounts the frame on the workspace's address, with the embed contract it was built with", async () => {
    const shell = shellWithoutComputer();

    const root = mountFrame(shell);
    await settle();

    const frame = root.querySelector<HTMLIFrameElement>("#content-frame");
    expect(frame?.getAttribute("src")).toBe(
      shell.stores.workspaces.workspaceFrameUrl(WORKSPACE.id),
    );
    expect(shell.workspaceFrame?.armedWorkspaceAnyId()).toBe(WORKSPACE.id);
    m.mount(root, null);
  });

  it("says over the frame that a stopped workspace is stopped, and starts it from there", async () => {
    const shell = shellWithoutComputer();
    republishAt(shell, "STOPPED");
    const routeSet = vi.spyOn(m.route, "set").mockImplementation(() => undefined);

    const root = mountFrame(shell);
    await settle();

    expect(root.querySelector("#forward-page-overlay")?.textContent).toContain("This workspace is stopped");
    buttonLabelled(root, "Start workspace").click();
    // The start a stopped workspace's Home tile runs: its recovery page, starting it.
    expect(routeSet.mock.calls.map(([route]) => route)).toEqual([
      expect.stringMatching(new RegExp(`^/agents/${WORKSPACE.id}/recovery\\?.*&intent=start$`)),
    ]);
    m.mount(root, null);
  });

  it("says nothing over a stopped workspace's frame where the computer's connection speaks for it", async () => {
    const shell = shellWithoutComputer({ hasComputer: true });
    republishAt(shell, "STOPPED");

    const root = mountFrame(shell);
    await settle();

    expect(root.querySelector("#forward-page-overlay")).toBeNull();
    m.mount(root, null);
  });

  it("shows only a spinner over an address its list does not hold, until the spinner-only seconds end", () => {
    vi.useFakeTimers();
    const redrawNow = m.redraw.sync;
    const redraw = vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    const root = mountFrame(shellWithoutComputer(), "agent-unlisted");
    const noticeText = (): string => root.querySelector("#forward-page-overlay")?.textContent?.trim() ?? "";

    expect(noticeText()).toBe("Loading workspace");
    vi.advanceTimersByTime(FORWARD_PAGE_SPINNER_ONLY_MS - 1);
    redrawNow();
    expect(noticeText()).toBe("Loading workspace");
    redraw.mockClear();

    vi.advanceTimersByTime(1);

    expect(redraw).toHaveBeenCalledTimes(1);
    redrawNow();
    expect(noticeText()).toContain("This workspace isn't in your workspaces list. It may have been removed.");
    m.mount(root, null);
  });

  it("loads the frame again once a workspace that was starting when the frame was mounted runs", async () => {
    const shell = shellWithoutComputer();
    republishAt(shell, "STARTING");
    const root = mountFrame(shell);
    await settle();
    expect(root.querySelector("#forward-page-overlay")?.textContent).toContain("Starting workspace");
    const loads = vi.spyOn(HTMLIFrameElement.prototype, "src", "set");

    republishAt(shell, "RUNNING");
    m.redraw.sync();

    expect(root.querySelector("#forward-page-overlay")).toBeNull();
    expect(loads.mock.calls).toEqual([[shell.stores.workspaces.workspaceFrameUrl(WORKSPACE.id)]]);
    m.mount(root, null);
  });

  it("loads a running workspace's frame once where the list is read after the frame is mounted", async () => {
    const shell = shellWithoutComputer({}, false);
    const loads = vi.spyOn(HTMLIFrameElement.prototype, "src", "set");
    const root = mountFrame(shell);
    await settle();
    expect(root.querySelector("#forward-page-overlay")?.textContent?.trim()).toBe("Loading workspace");

    republishAt(shell, "RUNNING");
    m.redraw.sync();

    expect(root.querySelector("#forward-page-overlay")).toBeNull();
    expect(loads.mock.calls).toEqual([[shell.stores.workspaces.workspaceFrameUrl(WORKSPACE.id)]]);
    m.mount(root, null);
  });

  it("loads the frame again once a workspace runs that was read as stopped after the frame was mounted", async () => {
    const shell = shellWithoutComputer({}, false);
    const root = mountFrame(shell);
    await settle();
    republishAt(shell, "STOPPED");
    m.redraw.sync();
    expect(root.querySelector("#forward-page-overlay")?.textContent).toContain("This workspace is stopped");
    const loads = vi.spyOn(HTMLIFrameElement.prototype, "src", "set");

    republishAt(shell, "RUNNING");
    m.redraw.sync();

    expect(root.querySelector("#forward-page-overlay")).toBeNull();
    expect(loads.mock.calls).toEqual([[shell.stores.workspaces.workspaceFrameUrl(WORKSPACE.id)]]);
    m.mount(root, null);
  });
});

describe("the question whether the page may report its errors", () => {
  /** A window on Alice's account, on a platform where the choice is the
   * account's own (`choice`), or where it is not (null). */
  function shellAsking(choice: FakeReportingChoice | null): ShellState {
    const base = withoutComputer(
      platformOverFetch(
        recordingFetch(() => Promise.resolve(jsonResponse({}))).fetchImpl,
      ),
    );
    const platform = choice === null ? base : withReportingChoice(base, choice);
    running.platform = platform;
    const shell = new ShellState(
      createEmptyStores(),
      undefined,
      undefined,
      undefined,
      undefined,
      platform,
    );
    shell.accountId = ALICE.user_id;
    shell.stores.workspaces.applyWorkspacesMessage(workspacesMessage());
    registerAppContext({ stores: shell.stores, shell });
    vi.spyOn(m.route, "get").mockReturnValue(WORKSPACE_PATH);
    return shell;
  }

  /** The shell as the router mounts it: `open` is the mount, `move` a
   * navigation, and `isAsking` whether it draws the question now. */
  function mounted(shell: ShellState) {
    const instance = Shell() as unknown as m.Component;
    const vnodeOf = (
      routePath: string,
      settingsContent: m.Children,
    ): m.Vnode => {
      Object.assign(shell, { currentRoutePath: () => routePath });
      return m(instance, {
        shell,
        routePath,
        workspaceParam: routePath === WORKSPACE_PATH ? WORKSPACE.id : null,
        content: m("div#routed-content"),
        homeContent: m("div#home-content"),
        behindContent: null,
        settingsContent,
      } as unknown as m.Attributes) as m.Vnode;
    };
    const call = (hook: "oncreate" | "onupdate" | "view", vnode: m.Vnode) =>
      (instance[hook] as unknown as (v: m.Vnode) => unknown).call(
        instance,
        vnode,
      );
    return {
      async open(): Promise<void> {
        call("oncreate", vnodeOf(WORKSPACE_PATH, null));
        await settle();
      },
      async move(routePath: string): Promise<void> {
        call("onupdate", vnodeOf(routePath, null));
        await settle();
      },
      isAsking(
        routePath = WORKSPACE_PATH,
        settingsContent: m.Children = null,
      ): boolean {
        return collectVnodes(
          call("view", vnodeOf(routePath, settingsContent)),
        ).some((vnode) => vnode.tag === ReportingQuestionModal);
      },
    };
  }

  it("asks nothing when a page is opened, and asks the account once a failure of the page waits on its answer", async () => {
    const choice = new FakeReportingChoice(null);
    const page = mounted(shellAsking(choice));

    await page.open();
    await page.move("/account/user-1/create");
    // The stored answer is not read for the question's sake.
    expect(choice.calls).toEqual([]);
    expect(page.isAsking()).toBe(false);

    choice.ask(ALICE.user_id);

    expect(page.isAsking()).toBe(true);
    expect(page.isAsking("/account/user-1/create")).toBe(true);
  });

  it("asks nothing where the choice is not the account's", async () => {
    const page = mounted(shellAsking(null));
    await page.open();

    expect(page.isAsking()).toBe(false);
  });

  it("stops asking once the account has answered", async () => {
    const choice = new FakeReportingChoice(null);
    const shell = shellAsking(choice);
    const page = mounted(shell);
    await page.open();
    choice.ask(ALICE.user_id);

    await shell.reportingChoice.choose(false);

    expect(page.isAsking()).toBe(false);
  });

  it("waits while Settings is open, and asks nothing in a pulled-out window", async () => {
    const choice = new FakeReportingChoice(null);
    const page = mounted(shellAsking(choice));
    await page.open();
    choice.ask(ALICE.user_id);

    expect(page.isAsking(WORKSPACE_PATH, m("div#settings"))).toBe(false);
    expect(page.isAsking(`/popout/${WORKSPACE.id}/win-0123`)).toBe(false);
    expect(page.isAsking()).toBe(true);
  });
});

describe("what a workspace's own page may ask the chrome for", () => {
  /** The handlers the frame registers, and what they did. */
  function handlersOn(platform: PlatformAdapter) {
    running.platform = platform;
    const navigations: string[] = [];
    const helps: string[] = [];
    const popups: (string | null)[] = [];
    const acks: Record<string, unknown>[] = [];
    const handlers = buildEmbedHandlers({
      contract: embedContract,
      navigate: (path) => navigations.push(path),
      openHelp: (workspaceAgentId) => helps.push(workspaceAgentId),
      sendAck: (type, payload) => acks.push({ type, ...payload }),
      bringAppToFront: () => undefined,
      armProviderRelay: () => Promise.resolve({ relay: false }),
      stopProviderRelay: () => undefined,
      workspaceAgentId: () => WORKSPACE.id,
      isSharedWorkspace: () => false,
      openRequestPopup: (requestId) => popups.push(requestId),
      onWorkspaceReady: () => undefined,
      onReportingKnown: () => undefined,
      onChatOnScreen: () => undefined,
      onProviderChooserOnScreen: () => undefined,
      onFirstRunProviderStep: () => undefined,
      openExternalLink: null,
      highlightChrome: () => undefined,
      setTitlebarWanted: () => undefined,
      locateChromeAnchor: () => null,
      popout: null,
      immersive: null,
      currentWorkspaceColor: () => null,
      microphone: { isHeldBack: () => false, request: () => undefined },
    });
    return { handlers, navigations, helps, popups, acks };
  }

  const desktop = (): PlatformAdapter =>
    platformOverFetch(() => Promise.resolve(jsonResponse({})));

  it("opens help, a request and the workspace's settings where the platform has them", () => {
    const { handlers, navigations, helps, popups, acks } = handlersOn(
      withCapabilities(desktop(), {}),
    );

    handlers[embedContract.OPEN_HELP]({});
    handlers[embedContract.OPEN_REQUEST_MODAL]({ requestId: "evt-1" });
    handlers[embedContract.OPEN_WORKSPACE_SETTINGS]({});
    handlers[embedContract.OPEN_SHARE_SETTINGS]({});
    handlers[embedContract.OPEN_LOCAL_FILES]({});
    handlers[embedContract.WORKSPACE_READY]({});

    expect(helps).toEqual([WORKSPACE.id]);
    expect(navigations).toEqual(["/settings", "/settings", "/settings"]);
    expect(popups).toEqual(["evt-1"]);
    expect(acks.at(-1)).toMatchObject({
      opensHelp: true,
      opensLocalFiles: true,
      opensWorkspaceSettings: true,
      showsCoachMarks: true,
      declinesProviderRelay: false,
    });
  });

  it("opens only the workspace's settings with no computer, and tells the workspace not to ask for the rest", () => {
    const { handlers, navigations, helps, popups, acks } = handlersOn(
      withoutComputer(desktop()),
    );

    handlers[embedContract.OPEN_HELP]({});
    handlers[embedContract.OPEN_REQUEST_MODAL]({ requestId: "evt-1" });
    handlers[embedContract.OPEN_WORKSPACE_SETTINGS]({});
    handlers[embedContract.OPEN_SHARE_SETTINGS]({});
    handlers[embedContract.OPEN_LOCAL_FILES]({});
    handlers[embedContract.WORKSPACE_READY]({});

    // The workspace's settings and its Sharing page: a bug report has nowhere to go here, and its local files
    // need the computer.
    expect(helps).toEqual([]);
    expect(navigations).toEqual(["/settings", "/settings"]);
    expect(popups).toEqual([]);
    // Nothing here can listen for a sign-in's callback on the user's computer,
    // so the workspace is told to ask for no relay and open the page itself.
    expect(acks.at(-1)).toMatchObject({
      opensHelp: false,
      opensLocalFiles: false,
      opensWorkspaceSettings: true,
      showsCoachMarks: true,
      declinesProviderRelay: true,
    });
  });

  it("opens help for a workspace that asks wherever a bug report can be filed, with no computer, and tells the workspace that it does", () => {
    const { handlers, helps, acks } = handlersOn(
      withoutComputer(desktop(), { hasBugReports: true }),
    );

    handlers[embedContract.OPEN_HELP]({});
    handlers[embedContract.WORKSPACE_READY]({});

    expect(helps).toEqual([WORKSPACE.id]);
    expect(acks.at(-1)).toMatchObject({ opensHelp: true });
  });
});

describe("a workspace's microphone, with no computer", () => {
  const SHARED = sharedWorkspaceEntry({ share_key: "agent-" + "1".repeat(32), status: "accepted" });
  const SHARED_DECISION_ID = `shared-${SHARED.share?.share_key ?? ""}`;
  const SECOND = { ...WORKSPACE, id: "agent-cc33", host_id: "host-dd44", name: "second" };
  const GRANTED = { settings_format: 1, client_permissions: { microphone: "granted" } };

  /** A window on Alice's account showing her two workspaces and one shared
   * with her, her account keeping her answers at the connector given back. */
  function webShell(): {
    shell: ShellState;
    account: FakeClientPermissionsConnector;
    permissions: ConnectorClientPermissions;
  } {
    const account = new FakeClientPermissionsConnector();
    const permissions = createConnectorClientPermissions(account.fetcher);
    const shell = shellWithoutComputer({ keepsClientPermissionsInAccount: true }, true, (platform) =>
      keepingClientPermissionsIn(platform, permissions),
    );
    shell.stores.workspaces.applyWorkspacesMessage(workspacesMessage({ workspaces: [WORKSPACE, SECOND, SHARED] }));
    shell.notificationsUi = new NotificationsUiController({ isFeedOverlayOpen: () => false, redraw: () => undefined });
    return { shell, account, permissions };
  }

  function mountFrameOn(shell: ShellState, workspaceAnyId: string): HTMLElement {
    return mountInBody(() =>
      m(WorkspaceFrame, { shell, workspaceAnyId, soloWindowId: null, isSoloReopened: false }),
    );
  }

  function frameIn(root: HTMLElement): HTMLIFrameElement {
    const frame = root.querySelector<HTMLIFrameElement>("#content-frame");
    if (frame === null) throw new Error("no workspace frame was drawn");
    return frame;
  }

  /** What the chrome posts to the frame's page, as the page receives it. */
  function toldFrame(frame: HTMLIFrameElement): unknown[] {
    const frameWindow = frame.contentWindow;
    if (frameWindow === null) throw new Error("the frame has no window");
    const told: unknown[] = [];
    frameWindow.addEventListener("message", (event) => told.push(event.data));
    return told;
  }

  /** Post `data` to the chrome as the page of `workspaceId` in the frame: a
   * workspace's own page is served on its id's origin, a shared one's on the
   * share's shell origin. */
  function fromFrame(frame: HTMLIFrameElement, workspaceId: string, data: Record<string, unknown>): void {
    const origin =
      workspaceId === SHARED.id ? `https://shell-1.${SHARED_WORKSPACE_DOMAIN}` : `http://${workspaceId}.localhost:8421`;
    window.dispatchEvent(new MessageEvent("message", { data, origin, source: frame.contentWindow }));
  }

  it("frames each workspace without the microphone until the account allows it", async () => {
    const { shell, account } = webShell();
    account.store(SECOND.id, GRANTED);
    shell.workspaceMicrophone.prepare();
    await settle();

    const roots = [WORKSPACE.id, SECOND.id, SHARED.id].map((workspaceId) => mountFrameOn(shell, workspaceId));
    await settle();

    expect(roots.map((root) => frameIn(root).getAttribute("allow")?.includes("microphone"))).toEqual([
      false,
      true,
      false,
    ]);
    for (const root of roots) m.mount(root, null);
  });

  it("tells the page it may ask, asks in Studio's prompt, and on a remembered Allow keeps it in the account and loads the page again with the microphone", async () => {
    const { shell, account } = webShell();
    const root = mountFrameOn(shell, WORKSPACE.id);
    await settle();
    const frame = frameIn(root);
    const told = toldFrame(frame);

    fromFrame(frame, WORKSPACE.id, { type: embedContract.WORKSPACE_READY });
    await settle();
    // The workspace's color may follow the capabilities, so they are looked for by type.
    expect(told.find((data) => (data as { type?: unknown }).type === embedContract.EMBEDDER_CAPABILITIES)).toMatchObject({
      grantsMicrophoneOnRequest: true,
    });

    const loads = vi.spyOn(HTMLIFrameElement.prototype, "src", "set");
    fromFrame(frame, WORKSPACE.id, { type: embedContract.REQUEST_MICROPHONE });
    await settle();
    expect(shell.workspaceMicrophone.prompt.current).toMatchObject({
      workspaceId: WORKSPACE.id,
      workspaceName: "alpha",
      isRememberable: true,
    });
    expect(shell.workspaceMicrophone.prompt.isRemembered).toBe(true);
    expect(loads).not.toHaveBeenCalled();

    await shell.workspaceMicrophone.prompt.choose("granted");
    await settleAndRedraw();

    expect(account.documents.get(WORKSPACE.id)?.metadata).toEqual(GRANTED);
    expect(loads.mock.calls).toEqual([[shell.stores.workspaces.workspaceFrameUrl(WORKSPACE.id)]]);
    expect(frame.getAttribute("allow")).toContain("microphone *");
    m.mount(root, null);
  });

  it("turns the next request down with a toast, and no prompt, once the account says Don't allow", async () => {
    const { shell, account } = webShell();
    const root = mountFrameOn(shell, WORKSPACE.id);
    await settle();
    const frame = frameIn(root);
    const loads = vi.spyOn(HTMLIFrameElement.prototype, "src", "set");

    fromFrame(frame, WORKSPACE.id, { type: embedContract.REQUEST_MICROPHONE });
    await settle();
    await shell.workspaceMicrophone.prompt.choose("denied");
    fromFrame(frame, WORKSPACE.id, { type: embedContract.REQUEST_MICROPHONE });
    await settleAndRedraw();

    expect(account.documents.get(WORKSPACE.id)?.metadata).toEqual({
      settings_format: 1,
      client_permissions: { microphone: "denied" },
    });
    expect(shell.workspaceMicrophone.prompt.isOpen).toBe(false);
    expect(shell.notificationsUi?.transientToasts.map((toast) => [toast.title, toast.link?.workspaceId])).toEqual([
      ['Microphone blocked for "alpha"', WORKSPACE.id],
    ]);
    expect(loads).not.toHaveBeenCalled();
    expect(frame.getAttribute("allow")).not.toContain("microphone");
    m.mount(root, null);
  });

  it("stacks no second toast while one is up, however often the page asks, and tells again once it has gone", async () => {
    const { shell, account } = webShell();
    account.store(WORKSPACE.id, { settings_format: 1, client_permissions: { microphone: "denied" } });
    shell.workspaceMicrophone.prepare();
    await settle();
    const root = mountFrameOn(shell, WORKSPACE.id);
    await settle();
    const frame = frameIn(root);
    const toastIds = (): string[] => (shell.notificationsUi?.transientToasts ?? []).map((toast) => toast.id);

    fromFrame(frame, WORKSPACE.id, { type: embedContract.REQUEST_MICROPHONE });
    await settle();
    fromFrame(frame, WORKSPACE.id, { type: embedContract.REQUEST_MICROPHONE });
    await settle();
    const shown = toastIds();
    expect(shown).toHaveLength(1);

    shell.notificationsUi?.dismissToast(shown[0] ?? "");
    fromFrame(frame, WORKSPACE.id, { type: embedContract.REQUEST_MICROPHONE });
    await settle();
    expect(toastIds()).toHaveLength(1);
    expect(toastIds()).not.toEqual(shown);
    m.mount(root, null);
  });

  it("gives another workspace nothing when one is allowed, and asks for it on its own", async () => {
    const { shell } = webShell();
    let shown = WORKSPACE.id;
    const root = mountInBody(() =>
      m(WorkspaceFrame, { shell, workspaceAnyId: shown, soloWindowId: null, isSoloReopened: false }),
    );
    await settle();
    fromFrame(frameIn(root), shown, { type: embedContract.REQUEST_MICROPHONE });
    await settle();
    await shell.workspaceMicrophone.prompt.choose("granted");

    shown = SECOND.id;
    await settleAndRedraw();
    expect(frameIn(root).getAttribute("allow")).not.toContain("microphone");

    fromFrame(frameIn(root), shown, { type: embedContract.REQUEST_MICROPHONE });
    await settle();
    expect(shell.workspaceMicrophone.prompt.current).toMatchObject({ workspaceId: SECOND.id, workspaceName: "second" });
    shell.workspaceMicrophone.prompt.dismiss();
    m.mount(root, null);
  });

  it("takes the question down when the workspace's frame goes from the page", async () => {
    const { shell } = webShell();
    const root = mountFrameOn(shell, WORKSPACE.id);
    await settle();
    fromFrame(frameIn(root), WORKSPACE.id, { type: embedContract.REQUEST_MICROPHONE });
    await settle();
    expect(shell.workspaceMicrophone.prompt.isOpen).toBe(true);

    m.mount(root, null);

    expect(shell.workspaceMicrophone.prompt.isOpen).toBe(false);
  });

  it("keeps a shared workspace's answer apart from its owner's workspace id, under its share's alias", async () => {
    const { shell, account } = webShell();
    const root = mountFrameOn(shell, SHARED.id);
    await settle();
    const frame = frameIn(root);

    fromFrame(frame, SHARED.id, { type: embedContract.REQUEST_MICROPHONE });
    await settle();
    expect(shell.workspaceMicrophone.prompt.current).toMatchObject({
      workspaceId: SHARED_DECISION_ID,
      workspaceName: "Beta",
      isRememberable: true,
    });
    await shell.workspaceMicrophone.prompt.choose("granted");
    await settleAndRedraw();

    expect([...account.documents.keys()]).toEqual([SHARED_DECISION_ID]);
    expect(frame.getAttribute("allow")).toContain("microphone *");
    m.mount(root, null);
  });

  it("loads the page again without the microphone when the account takes it back", async () => {
    const { shell, account, permissions } = webShell();
    account.store(WORKSPACE.id, GRANTED);
    shell.workspaceMicrophone.prepare();
    await settle();
    const root = mountFrameOn(shell, WORKSPACE.id);
    await settle();
    const frame = frameIn(root);
    fromFrame(frame, WORKSPACE.id, { type: embedContract.WORKSPACE_READY });
    await settle();
    expect(frame.getAttribute("allow")).toContain("microphone *");
    const loads = vi.spyOn(HTMLIFrameElement.prototype, "src", "set");

    await permissions.write(WORKSPACE.id, "microphone", "denied");
    m.redraw.sync();

    expect(loads.mock.calls).toEqual([[shell.stores.workspaces.workspaceFrameUrl(WORKSPACE.id)]]);
    expect(frame.getAttribute("allow")).not.toContain("microphone");
    m.mount(root, null);
  });

  it("loads the page again with the microphone when the account's Allow arrives while it is still loading", async () => {
    const { shell, account } = webShell();
    account.store(WORKSPACE.id, GRANTED);
    const root = mountFrameOn(shell, WORKSPACE.id);
    const frame = frameIn(root);
    expect(frame.getAttribute("allow")).not.toContain("microphone");
    const loads = vi.spyOn(HTMLIFrameElement.prototype, "src", "set");

    await settleAndRedraw();

    expect(loads.mock.calls).toEqual([[shell.stores.workspaces.workspaceFrameUrl(WORKSPACE.id)]]);
    expect(frame.getAttribute("allow")).toContain("microphone *");
    m.mount(root, null);
  });

  it("leaves a page in use alone when the account's Allow arrives after it loaded", async () => {
    const { shell, account, permissions } = webShell();
    const root = mountFrameOn(shell, WORKSPACE.id);
    await settle();
    const frame = frameIn(root);
    fromFrame(frame, WORKSPACE.id, { type: embedContract.WORKSPACE_READY });
    await settle();
    const loads = vi.spyOn(HTMLIFrameElement.prototype, "src", "set");

    account.store(WORKSPACE.id, GRANTED);
    await permissions.read();
    m.redraw.sync();

    expect(loads).not.toHaveBeenCalled();
    m.mount(root, null);
  });

  it("takes the question down when the frame moves to another workspace before the user answers", async () => {
    const { shell } = webShell();
    let shown = SHARED.id;
    const root = mountInBody(() =>
      m(WorkspaceFrame, { shell, workspaceAnyId: shown, soloWindowId: null, isSoloReopened: false }),
    );
    await settle();
    fromFrame(frameIn(root), shown, { type: embedContract.REQUEST_MICROPHONE });
    await settle();
    expect(shell.workspaceMicrophone.prompt.isOpen).toBe(true);

    shown = WORKSPACE.id;
    m.redraw.sync();

    expect(shell.workspaceMicrophone.prompt.isOpen).toBe(false);
    m.mount(root, null);
  });
});
