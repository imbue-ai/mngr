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
import { LOCAL_PROFILE_USER_ID } from "../../models/providers";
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
  mountInBody,
  platformOverFetch,
  recordingFetch,
  required,
  secondAccountEntry,
  settle,
  signInSessionOf,
  withAttr,
  withCapabilities,
  withMachineCredentials,
  withoutComputer,
  workspacesMessage,
} from "../../testing";
import { AccountSwitcherMenu } from "./AccountSwitcher";
import { Shell } from "./Shell";
import { SignInLayer } from "./SignInLayer";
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

/** A window on Alice's account showing her workspace, on an adapter with no computer and the capabilities given back. */
function shellWithoutComputer(
  capabilities: Partial<Capabilities> = {},
): ShellState {
  const backend = recordingFetch(() => Promise.resolve(jsonResponse({})));
  requests = backend.requests;
  const platform = withoutComputer(
    platformOverFetch(backend.fetchImpl),
    capabilities,
  );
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
  running.platform = null;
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
    // Bug reports go through the computer, and the notification feed has
    // nothing in it where no workspace's requests are read either.
    expect(byId(bar, "help-toggle")).toBeUndefined();
    expect(byId(bar, "notifications-toggle")).toBeUndefined();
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
  function renderShell(shell: ShellState): AnyVnode[] {
    Object.assign(shell, { currentRoutePath: () => WORKSPACE_PATH });
    const instance = Shell() as unknown as m.Component;
    const vnode = m(instance, {
      shell,
      routePath: WORKSPACE_PATH,
      workspaceParam: WORKSPACE.id,
      content: m("div#routed-content"),
      homeContent: m("div#home-content"),
      behindContent: null,
      settingsContent: null,
    } as unknown as m.Attributes) as m.Vnode;
    return collectVnodes(
      (instance.view as unknown as (v: m.Vnode) => unknown).call(
        instance,
        vnode,
      ),
    );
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

  it("mounts the frame on the workspace's address, with the embed contract it was built with", async () => {
    const shell = shellWithoutComputer();

    const root = mountInBody(() =>
      m(WorkspaceFrame, {
        shell,
        workspaceAnyId: WORKSPACE.id,
        soloWindowId: null,
        isSoloReopened: false,
      }),
    );
    await settle();

    const frame = root.querySelector<HTMLIFrameElement>("#content-frame");
    expect(frame?.getAttribute("src")).toBe(
      shell.stores.workspaces.workspaceFrameUrl(WORKSPACE.id),
    );
    expect(shell.workspaceFrame?.armedWorkspaceAnyId()).toBe(WORKSPACE.id);
    m.mount(root, null);
  });
});

describe("what a workspace's own page may ask the chrome for", () => {
  /** The handlers the frame registers, and what they did. */
  function handlersOn(platform: PlatformAdapter) {
    running.platform = platform;
    const navigations: string[] = [];
    const popups: (string | null)[] = [];
    const acks: Record<string, unknown>[] = [];
    const handlers = buildEmbedHandlers({
      contract: embedContract,
      navigate: (path) => navigations.push(path),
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
      popout: null,
      immersive: null,
    });
    return { handlers, navigations, popups, acks };
  }

  const desktop = (): PlatformAdapter =>
    platformOverFetch(() => Promise.resolve(jsonResponse({})));

  it("opens help, a request and the workspace's settings where the platform has them", () => {
    const { handlers, navigations, popups, acks } = handlersOn(
      withCapabilities(desktop(), {}),
    );

    handlers[embedContract.OPEN_HELP]({});
    handlers[embedContract.OPEN_REQUEST_MODAL]({ requestId: "evt-1" });
    handlers[embedContract.OPEN_WORKSPACE_SETTINGS]({});
    handlers[embedContract.OPEN_SHARE_SETTINGS]({});
    handlers[embedContract.OPEN_LOCAL_FILES]({});
    handlers[embedContract.WORKSPACE_READY]({});

    expect(navigations).toEqual([
      "/help",
      "/settings",
      "/settings",
      "/settings",
    ]);
    expect(popups).toEqual(["evt-1"]);
    expect(acks.at(-1)).toMatchObject({
      opensLocalFiles: true,
      opensWorkspaceSettings: true,
      showsCoachMarks: true,
      declinesProviderRelay: false,
    });
  });

  it("opens only the workspace's settings with no computer, and tells the workspace not to ask for the rest", () => {
    const { handlers, navigations, popups, acks } = handlersOn(
      withoutComputer(desktop()),
    );

    handlers[embedContract.OPEN_HELP]({});
    handlers[embedContract.OPEN_REQUEST_MODAL]({ requestId: "evt-1" });
    handlers[embedContract.OPEN_WORKSPACE_SETTINGS]({});
    handlers[embedContract.OPEN_SHARE_SETTINGS]({});
    handlers[embedContract.OPEN_LOCAL_FILES]({});
    handlers[embedContract.WORKSPACE_READY]({});

    // The workspace's settings and its Sharing page; help and its local files need the computer.
    expect(navigations).toEqual(["/settings", "/settings"]);
    expect(popups).toEqual([]);
    // Nothing here can listen for a sign-in's callback on the user's computer,
    // so the workspace is told to ask for no relay and open the page itself.
    expect(acks.at(-1)).toMatchObject({
      opensLocalFiles: false,
      opensWorkspaceSettings: true,
      showsCoachMarks: true,
      declinesProviderRelay: true,
    });
  });
});
