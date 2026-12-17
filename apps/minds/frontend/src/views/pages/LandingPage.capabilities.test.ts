// The home page on a platform with no computer of the user's behind it: it
// draws, asks the computer for nothing, and offers nothing a missing
// capability hides.

import m from "mithril";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests } from "../../app-context";
import type { PlatformAdapter } from "../../platform/adapter";
import type { Capabilities } from "../../platform/capabilities";
import {
  awaitingStorageState,
  backupState,
} from "../../platform/workspace/backups.testing";
import type { BackupState } from "../../platform/workspace/backups";
import {
  accountsMessage,
  allText,
  attrsOf,
  byId,
  collectVnodes,
  createFormDefaults,
  jsonResponse,
  platformOverFetch,
  recordingFetch,
  secondAccountEntry,
  renderDeep,
  settle,
  sharedWorkspaceEntry,
  stubSessionStorage,
  withAttr,
  withBackupReadings,
  withoutComputer,
  workspacesMessage,
} from "../../testing";
import { CloudAccountsModal } from "./create/CloudAccountsModal";
import { firstWorkspaceCreateBody } from "./create/first-workspace";
import { COMMUNITY_DISCORD_URL, COMMUNITY_SLACK_URL } from "../components/community";
import {
  ALICE,
  ALICES_FORM_ACCOUNT,
  appIcons,
  communityFooterOf,
  initPageOnAlicesHub,
  menuItems,
  routeAt,
  selectTab,
} from "./LandingPage.testing";
import { accountProvidersEntry, erroredConnectionEntry, providersMessage } from "./settings/Providers.testing";

// The adapter the page finds as the running app's. The singletons a module
// makes as it is imported take the real one, as they do in the app.
const running = vi.hoisted(() => ({
  platform: null as PlatformAdapter | null,
}));
vi.mock("../../platform/current", async (importOriginal) => {
  const original =
    await importOriginal<typeof import("../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

/** Every request the page sent, whichever client carried it. */
let requests: string[] = [];

/** Run the suite's next page on an adapter with no computer, and the capabilities given back. */
function runWithoutComputer(capabilities: Partial<Capabilities> = {}): void {
  const backend = recordingFetch(() => Promise.resolve(jsonResponse({})));
  requests = backend.requests;
  running.platform = withoutComputer(
    platformOverFetch(backend.fetchImpl),
    capabilities,
  );
}

beforeEach(() => {
  stubSessionStorage();
  runWithoutComputer();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  clearAppContextForTests();
  running.platform = null;
});

/** One owned workspace that is stopped, which is when its card offers Backups. */
const STOPPED_ROW = [
  { ...workspacesMessage().workspaces[0], liveness: "STOPPED" as const },
];

function menuLabels(view: unknown): string[] {
  return menuItems(view).map((item) => item.label);
}

describe("the home page with no computer", () => {
  it("draws the account's workspaces and asks the computer for nothing", () => {
    const { view } = initPageOnAlicesHub();

    const page = view();

    expect(allText(page)).toContain("alpha");
    expect(byId(page, "landing-create")).toBeDefined();
    expect(requests).toEqual([]);
    expect(byId(page, "landing-extras-error")).toBeUndefined();
  });

  it("ends with the links to Slack and Discord, as on the desktop", () => {
    runWithoutComputer({ hasDesktopDownloadPage: true, hasAccountChoicePage: true });
    const { view } = initPageOnAlicesHub();

    expect(communityFooterOf(view()).map((link) => [link.text, link.href])).toEqual([
      ["Slack", COMMUNITY_SLACK_URL],
      ["Discord", COMMUNITY_DISCORD_URL],
    ]);
  });

  it("reads an empty list as empty, with no discovery to wait for", () => {
    const { view } = initPageOnAlicesHub({ workspaces: [] });

    expect(byId(view(), "landing-discovering")).toBeUndefined();
    expect(byId(view(), "landing-loading-workspaces")).toBeUndefined();
  });

  it("says the list is being read until something has answered it, and offers the create card meanwhile", () => {
    const { shell, view } = initPageOnAlicesHub({ isListRead: false });

    const unread = view();
    shell.stores.workspaces.applyWorkspacesMessage({
      ...workspacesMessage(),
      workspaces: [],
    });

    expect(allText(byId(unread, "landing-loading-workspaces"))).toContain(
      "Loading your workspaces",
    );
    expect(byId(unread, "landing-create")).toBeDefined();
    expect(byId(view(), "landing-loading-workspaces")).toBeUndefined();
  });

  it("says the shares are being read until the list has answered, and only then that there are none", () => {
    const { shell, view } = initPageOnAlicesHub({ isListRead: false });

    const unread = view();
    shell.stores.workspaces.applyWorkspacesMessage({
      ...workspacesMessage(),
      workspaces: [],
    });

    expect(allText(byId(unread, "landing-loading-shared"))).toContain("Loading workspaces shared with you");
    expect(allText(unread)).not.toContain("Nothing has been shared with you yet.");
    expect(byId(view(), "landing-loading-shared")).toBeUndefined();
    expect(allText(view())).toContain("Nothing has been shared with you yet.");
  });

  it("says the shares are being read while the list has answered and the listing of them has not", () => {
    const { shell, view } = initPageOnAlicesHub({ isListRead: false });
    shell.stores.workspaces.applyWorkspacesMessage(
      workspacesMessage({ workspaces: [], is_shared_listing_read: false }),
    );

    const unread = view();
    shell.stores.workspaces.applyWorkspacesMessage(
      workspacesMessage({ workspaces: [], is_shared_listing_read: true }),
    );

    // The account's own list is read, and is empty: only the shares are waited for.
    expect(byId(unread, "landing-loading-workspaces")).toBeUndefined();
    expect(allText(byId(unread, "landing-loading-shared"))).toContain("Loading workspaces shared with you");
    expect(allText(unread)).not.toContain("Nothing has been shared with you yet.");
    expect(byId(view(), "landing-loading-shared")).toBeUndefined();
    expect(allText(view())).toContain("Nothing has been shared with you yet.");
  });

  it("reads a list that says nothing of the listing as one whose shares are still being read", () => {
    const { shell, view } = initPageOnAlicesHub({ isListRead: false });
    const { is_shared_listing_read: _unsaid, ...silent } = workspacesMessage({ workspaces: [] });
    shell.stores.workspaces.applyWorkspacesMessage(silent);

    expect(byId(view(), "landing-loading-shared")).toBeDefined();
    expect(allText(view())).not.toContain("Nothing has been shared with you yet.");
  });

  it("says the apps are being read until the list has answered, and only then that there are none", () => {
    const { shell, view } = initPageOnAlicesHub({ isListRead: false });
    selectTab(view(), "apps");

    const unread = view();
    shell.stores.workspaces.applyWorkspacesMessage(workspacesMessage({ workspaces: [] }));

    expect(allText(byId(unread, "landing-loading-own-apps"))).toContain("Loading your apps");
    expect(byId(unread, "landing-no-own-apps")).toBeUndefined();
    expect(byId(view(), "landing-loading-own-apps")).toBeUndefined();
    expect(byId(view(), "landing-no-own-apps")).toBeDefined();
  });

  it("says the apps are being read while a workspace's row has yet to carry them, and that there are none once it carries none", () => {
    const row = workspacesMessage().workspaces[0];
    const { shell, view } = initPageOnAlicesHub({ workspaces: [{ ...row, apps: undefined }] });
    selectTab(view(), "apps");

    const unread = view();
    shell.stores.workspaces.applyWorkspacesMessage(workspacesMessage({ workspaces: [{ ...row, apps: [] }] }));

    expect(allText(byId(unread, "landing-loading-own-apps"))).toContain("Loading your apps");
    expect(byId(unread, "landing-no-own-apps")).toBeUndefined();
    expect(byId(view(), "landing-loading-own-apps")).toBeUndefined();
    expect(byId(view(), "landing-no-own-apps")).toBeDefined();
  });

  it("shows the apps it has while another workspace's are still being read", () => {
    const row = workspacesMessage().workspaces[0];
    const app = { name: "reading-list", display_name: "Reading List", label: "reading-list-k3j9", icon_version: "" };
    const { view } = initPageOnAlicesHub({
      workspaces: [
        { ...row, apps: [app] },
        { ...row, id: "agent-bb22", name: "beta", apps: undefined },
      ],
    });
    selectTab(view(), "apps");

    expect(appIcons(view()).map((icon) => attrsOf(icon).name)).toEqual(["Reading List"]);
    expect(byId(view(), "landing-loading-own-apps")).toBeUndefined();
    expect(byId(view(), "landing-no-own-apps")).toBeUndefined();
  });

  it("waits for the apps of no row but a live workspace of the account's own", () => {
    const row = workspacesMessage().workspaces[0];
    const { view } = initPageOnAlicesHub({
      workspaces: [
        { ...row, apps: [] },
        { ...row, id: "agent-remote", name: "elsewhere", is_remote: true, apps: undefined },
        { ...row, id: "agent-creating", name: "new", create_attempt_state: "creating", apps: undefined },
        sharedWorkspaceEntry({ status: "accepted" }),
      ],
    });
    selectTab(view(), "apps");

    expect(byId(view(), "landing-loading-own-apps")).toBeUndefined();
    expect(byId(view(), "landing-no-own-apps")).toBeDefined();
  });

  it("still offers the settings of a workspace of the user's own", () => {
    const { view } = initPageOnAlicesHub();

    expect(menuLabels(view())).toContain("Workspace settings");
  });

  it("offers a stopped workspace's backups only where this computer reads them, and the destroyed workspaces' everywhere", () => {
    const hidden = initPageOnAlicesHub({ workspaces: STOPPED_ROW });
    expect(menuLabels(hidden.view())).not.toContain("Backups");
    expect(byId(hidden.view(), "landing-destroyed")).toBeDefined();
    clearAppContextForTests();

    runWithoutComputer({ hasBackupServiceCheck: true });
    const shown = initPageOnAlicesHub({ workspaces: STOPPED_ROW });
    expect(menuLabels(shown.view())).toContain("Backups");
    expect(byId(shown.view(), "landing-destroyed")).toBeDefined();
  });

  it("lists the user's own apps on a platform with no computer too", () => {
    const { view } = initPageOnAlicesHub();
    selectTab(view(), "apps");

    expect(
      withAttr(view(), "data-home-section").map(
        (section) => attrsOf(section)["data-home-section"],
      ),
    ).toEqual(["own-apps", "shared-apps"]);
    expect(byId(view(), "landing-no-own-apps")).toBeDefined();
  });

  it("draws no providers panel and no connection form, whether or not the user has providers of their own", () => {
    // Providers are configured in Settings on every platform; the home page stands nothing in for them.
    for (const capabilities of [{}, { hasLocalProviders: true }]) {
      runWithoutComputer(capabilities);
      const { shell, view } = initPageOnAlicesHub();
      shell.stores.providers.applyProvidersMessage(
        providersMessage({
          accounts: [
            accountProvidersEntry({ user_id: ALICE.user_id, email: ALICE.email, connections: [erroredConnectionEntry()] }),
          ],
        }),
      );

      const page = view();
      const drawn = renderDeep(page);

      expect(byId(drawn, "landing-providers")).toBeUndefined();
      expect(withAttr(drawn, "data-provider-name")).toEqual([]);
      expect(withAttr(drawn, "data-connection-instance")).toEqual([]);
      expect(collectVnodes(page).some((vnode) => vnode.tag === CloudAccountsModal)).toBe(false);
      expect(allText(drawn)).not.toMatch(/providers?\b/i);
      expect(requests).toEqual([]);
      clearAppContextForTests();
    }
  });

  it("offers a move to another account's workspaces only where a window can change accounts", () => {
    const otherAccountHasWorkspaces = (
      shell: ReturnType<typeof initPageOnAlicesHub>["shell"],
    ): void => {
      shell.stores.accounts.applyAccountsMessage(
        accountsMessage([ALICE, secondAccountEntry()], ALICE.user_id),
      );
      shell.stores.workspaces.applyWorkspacesMessage({
        ...workspacesMessage(),
        workspaces: [],
        workspace_count_by_account_id: { [secondAccountEntry().user_id]: 2 },
      });
    };
    const hidden = initPageOnAlicesHub({ workspaces: [] });
    otherAccountHasWorkspaces(hidden.shell);
    expect(byId(hidden.view(), "landing-other-accounts")).toBeUndefined();
    clearAppContextForTests();

    runWithoutComputer({ hasMultipleAccounts: true });
    const shown = initPageOnAlicesHub({ workspaces: [] });
    otherAccountHasWorkspaces(shown.shell);
    expect(byId(shown.view(), "landing-other-accounts")).toBeDefined();
  });
});

describe("what a workspace's card says of its backups, with no computer", () => {
  const ROW = workspacesMessage().workspaces[0];

  /** The backup badges of the one workspace's card, the workspace's backups
   * last read as `state`. */
  function backupBadges(state: BackupState | null, liveness = "RUNNING") {
    if (state !== null)
      running.platform = withBackupReadings(
        running.platform as PlatformAdapter,
        { [ROW.id]: { state, isCurrent: true, storageSupplyFailure: null } },
      );
    const { view } = initPageOnAlicesHub({
      workspaces: [{ ...ROW, supports_shutdown: true, liveness }],
    });
    const badges = withAttr(renderDeep(view()), "data-badge").filter(
      (node) => attrsOf(node)["data-badge"] === "backups",
    );
    clearAppContextForTests();
    return badges;
  }

  it.each([
    [
      "its setup failed",
      backupState({
        is_configured: false,
        setup: { state: "FAILED", detail: "restic init failed" },
      }),
    ],
    ["it awaits storage", awaitingStorageState()],
  ])("says that they are not running when %s", (_name, state) => {
    const [badge] = backupBadges(state);

    expect(allText(badge)).toContain("Backups not running");
    expect(String(attrsOf(badge)["data-tooltip"])).toContain(
      "This workspace's backups aren't running",
    );
    expect(requests).toEqual([]);
  });

  it.each([
    ["are set up", backupState()],
    [
      "are being set up",
      backupState({ setup: { state: "INITIALIZING", finished_at: null } }),
    ],
    [
      "are turned off",
      backupState({ destination: "NONE", setup: { state: "NONE" } }),
    ],
    ["were never read", null],
  ])("says nothing of backups that %s", (_name, state) => {
    expect(backupBadges(state)).toEqual([]);
  });

  it("says nothing on the card of a stopped workspace, whose last reading is not of now", () => {
    expect(backupBadges(awaitingStorageState(), "STOPPED")).toEqual([]);
  });
});

describe("the home page opened to create a workspace (?arrive=create) with no computer", () => {
  const HOME = "/account/user-alice/";
  const ASKED = `${HOME}?arrive=create`;
  const FORM = "/account/user-alice/create";
  const OWN_ROW = workspacesMessage().workspaces[0];
  const ALICES_DEFAULTS = createFormDefaults({ account: ALICES_FORM_ACCOUNT });

  /** What the backend took of the page's first workspace: each create's body, and where the page had gone when
   * each was sent. */
  interface CreateBackend {
    bodies: Record<string, unknown>[];
    routesAtSend: unknown[][][];
  }

  /**
   * Run the suite's next page on an adapter with no computer whose create form defaults are `defaults` (Alice's
   * by default) and whose creates `answerCreate` answers (accepted as `create-1` by default).
   */
  function runWithCreateBackend(
    options: { defaults?: () => Promise<Response>; answerCreate?: () => Promise<Response> } = {},
  ): CreateBackend {
    const backend: CreateBackend = { bodies: [], routesAtSend: [] };
    const fetchImpl = (url: string, init?: RequestInit): Promise<Response> => {
      requests.push(url);
      if (url.startsWith("/ui/api/create/form-defaults"))
        return options.defaults?.() ?? Promise.resolve(jsonResponse(ALICES_DEFAULTS));
      if (url === "/api/v1/workspaces") {
        backend.bodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        backend.routesAtSend.push(vi.mocked(m.route.set).mock.calls.map((call) => [...call]));
        return options.answerCreate?.() ?? Promise.resolve(jsonResponse({ operation_id: "create-1" }, 202));
      }
      return Promise.resolve(jsonResponse({}));
    };
    running.platform = withoutComputer(platformOverFetch(fetchImpl));
    return backend;
  }

  /** Run the suite's next page on a backend whose create is accepted as `create-1` only once `accept` is called. */
  function runWithHeldCreate(): CreateBackend & { accept: () => void } {
    let release = (): void => undefined;
    const backend = runWithCreateBackend({
      answerCreate: () =>
        new Promise((resolve) => {
          release = () => resolve(jsonResponse({ operation_id: "create-1" }, 202));
        }),
    });
    return { ...backend, accept: () => release() };
  }

  /** The page opened at `route` before its list was read, mounted as the router would mount it. */
  function openUnread(route: string) {
    routeAt(route);
    const opened = initPageOnAlicesHub({ isListRead: false });
    opened.page.oncreate?.call(opened.page, opened.vnode as m.VnodeDOM);
    const update = (): void => opened.page.onupdate?.call(opened.page, opened.vnode as m.VnodeDOM);
    /** The list answers `workspaces`, and the page redraws. */
    const answer = (workspaces: typeof OWN_ROW[]): void => {
      opened.shell.stores.workspaces.applyWorkspacesMessage(
        workspacesMessage({ workspaces, restorable_workspace_ids: [] }),
      );
      update();
    };
    return { ...opened, answer, update };
  }

  it("starts an empty account's first workspace once, as the desktop's first run would, and follows it", async () => {
    const backend = runWithCreateBackend();
    const { routeSet, answer } = openUnread(ASKED);

    answer([]);

    await vi.waitFor(() => expect(routeSet).toHaveBeenCalledTimes(2));
    expect(backend.bodies).toEqual([firstWorkspaceCreateBody(ALICES_DEFAULTS, ALICE.user_id)]);
    expect(routeSet.mock.calls).toEqual([
      [HOME, undefined, { replace: true }],
      ["/creating/create-1", undefined, { replace: true }],
    ]);
  });

  it("takes the ask out of the address before the create is sent", async () => {
    const backend = runWithCreateBackend();
    const { answer } = openUnread(ASKED);

    answer([]);

    await vi.waitFor(() => expect(backend.bodies).toHaveLength(1));
    expect(backend.routesAtSend).toEqual([[[HOME, undefined, { replace: true }]]]);
  });

  it("sends one create while it is under way, however often the page redraws, and says it is loading", async () => {
    const { accept, ...backend } = runWithHeldCreate();
    const { routeSet, answer, update, view } = openUnread(ASKED);
    answer([]);
    await vi.waitFor(() => expect(backend.bodies).toHaveLength(1));

    update();
    answer([]);
    update();

    expect(byId(view(), "landing-loading-workspaces")).toBeDefined();
    accept();
    await vi.waitFor(() => expect(routeSet).toHaveBeenCalledTimes(2));
    expect(backend.bodies).toHaveLength(1);
    expect(routeSet.mock.calls[1]).toEqual(["/creating/create-1", undefined, { replace: true }]);
  });

  it("follows the create once the router has resolved the address without the ask", async () => {
    const { accept, ...backend } = runWithHeldCreate();
    const { routeSet, answer } = openUnread(ASKED);
    answer([]);
    await vi.waitFor(() => expect(backend.bodies).toHaveLength(1));

    routeAt(HOME);
    accept();

    await vi.waitFor(() => expect(routeSet).toHaveBeenCalledTimes(2));
    expect(routeSet.mock.calls[1]).toEqual(["/creating/create-1", undefined, { replace: true }]);
  });

  it("stays where the window went when it moved to another account's home before the create answered", async () => {
    const { accept, ...backend } = runWithHeldCreate();
    const { shell, routeSet, redraw, answer, view } = openUnread(ASKED);
    answer([]);
    await vi.waitFor(() => expect(backend.bodies).toHaveLength(1));

    shell.accountId = "user-bob";
    redraw.mockClear();
    accept();
    await settle();

    expect(routeSet.mock.calls).toEqual([[HOME, undefined, { replace: true }]]);
    // The home page it stays on no longer reads as loading.
    expect(redraw).toHaveBeenCalled();
    expect(byId(view(), "landing-loading-workspaces")).toBeUndefined();
  });

  it("goes nowhere when the page was left before the create answered", async () => {
    const { accept, ...backend } = runWithHeldCreate();
    const { page, vnode, routeSet, redraw, answer } = openUnread(ASKED);
    answer([]);
    await vi.waitFor(() => expect(backend.bodies).toHaveLength(1));

    page.onremove?.call(page, vnode as m.VnodeDOM);
    redraw.mockClear();
    accept();
    await settle();

    expect(routeSet.mock.calls).toEqual([[HOME, undefined, { replace: true }]]);
    expect(redraw).not.toHaveBeenCalled();
  });

  it("stays on Settings when it was opened over the home page before the create answered", async () => {
    const { accept, ...backend } = runWithHeldCreate();
    const { routeSet, redraw, answer } = openUnread(ASKED);
    answer([]);
    await vi.waitFor(() => expect(backend.bodies).toHaveLength(1));

    // The home page stays mounted behind the Settings overlay.
    routeAt("/settings");
    redraw.mockClear();
    accept();
    await settle();

    expect(routeSet.mock.calls).toEqual([[HOME, undefined, { replace: true }]]);
    expect(redraw).toHaveBeenCalled();
  });

  it("opens the create form in place of the home page's entry when the create is refused", async () => {
    const logged = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const backend = runWithCreateBackend({
      answerCreate: () =>
        Promise.resolve(jsonResponse({ error: "e", code: "master_password_required" }, 409)),
    });
    const { routeSet, answer } = openUnread(ASKED);

    answer([]);

    await vi.waitFor(() => expect(routeSet).toHaveBeenCalledTimes(2));
    expect(backend.bodies).toHaveLength(1);
    expect(routeSet.mock.calls[1]).toEqual([FORM, undefined, { replace: true }]);
    expect(logged).toHaveBeenCalledWith("The first workspace's create was not accepted", 409, {
      error: "e",
      code: "master_password_required",
    });
  });

  it("opens the create form, sending nothing, when its defaults cannot be read", async () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const backend = runWithCreateBackend({
      defaults: () => Promise.resolve(jsonResponse({ error: "down" }, 503)),
    });
    const { routeSet, answer } = openUnread(ASKED);

    answer([]);

    await vi.waitFor(() => expect(routeSet).toHaveBeenCalledTimes(2));
    expect(backend.bodies).toEqual([]);
    expect(routeSet.mock.calls[1]).toEqual([FORM, undefined, { replace: true }]);
    expect(logged).toHaveBeenCalledOnce();
  });

  it("stays on the home page, and sends nothing more, when the create gets no answer", async () => {
    const logged = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const backend = runWithCreateBackend({ answerCreate: () => Promise.reject(new TypeError("Failed to fetch")) });
    const { routeSet, answer, update, view } = openUnread(ASKED);
    answer([]);
    await vi.waitFor(() => expect(backend.bodies).toHaveLength(1));
    await settle();

    answer([]);
    update();

    expect(backend.bodies).toHaveLength(1);
    expect(routeSet.mock.calls).toEqual([[HOME, undefined, { replace: true }]]);
    expect(byId(view(), "landing-loading-workspaces")).toBeUndefined();
    expect(logged).toHaveBeenCalledWith("The first workspace's create was not accepted", 0, {});
  });

  it("keeps an account with a workspace on its home page, takes the ask out of the address, and sends nothing", () => {
    const backend = runWithCreateBackend();
    const { routeSet, answer } = openUnread(ASKED);

    answer([OWN_ROW]);

    expect(routeSet.mock.calls).toEqual([[HOME, undefined, { replace: true }]]);
    expect(backend.bodies).toEqual([]);
  });

  it("goes nowhere while the list is unread, however often the page redraws", () => {
    const backend = runWithCreateBackend();
    const { routeSet, update } = openUnread(ASKED);

    update();
    update();

    expect(routeSet).not.toHaveBeenCalled();
    expect(backend.bodies).toEqual([]);
  });

  it("answers the ask once, whatever the list says afterwards", () => {
    const backend = runWithCreateBackend();
    const { routeSet, answer, update } = openUnread(ASKED);
    answer([OWN_ROW]);

    answer([]);
    update();

    expect(routeSet).toHaveBeenCalledTimes(1);
    expect(backend.bodies).toEqual([]);
  });

  it("counts a create under way as a workspace of the account's own", () => {
    const backend = runWithCreateBackend();
    const { routeSet, answer } = openUnread(ASKED);

    answer([{ ...OWN_ROW, create_attempt_state: "creating" }]);

    expect(routeSet.mock.calls.map((call) => call[0])).toEqual([HOME]);
    expect(backend.bodies).toEqual([]);
  });

  it("counts someone else's share as no workspace of the account's own", async () => {
    const backend = runWithCreateBackend();
    const { answer } = openUnread(ASKED);

    answer([sharedWorkspaceEntry({ status: "accepted" })]);

    await vi.waitFor(() => expect(backend.bodies).toHaveLength(1));
  });

  it("keeps the address's other parameters when it takes the ask out", () => {
    runWithCreateBackend();
    const { routeSet, answer } = openUnread(`${HOME}?shared=key-1&arrive=create`);

    answer([OWN_ROW]);

    expect(routeSet.mock.calls).toEqual([[`${HOME}?shared=key-1`, undefined, { replace: true }]]);
  });

  it("leaves a home page opened without the ask where it is, empty or not", async () => {
    const backend = runWithCreateBackend();
    const { routeSet, answer } = openUnread(HOME);

    answer([]);
    await settle();

    expect(routeSet).not.toHaveBeenCalled();
    expect(backend.bodies).toEqual([]);
  });
});
