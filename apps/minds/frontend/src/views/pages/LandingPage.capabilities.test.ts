// The home page on a platform with no computer of the user's behind it: it
// draws, asks the computer for nothing, and offers nothing a missing
// capability hides.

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
  jsonResponse,
  platformOverFetch,
  recordingFetch,
  secondAccountEntry,
  renderDeep,
  sharedWorkspaceEntry,
  stubSessionStorage,
  withAttr,
  withBackupReadings,
  withoutComputer,
  workspacesMessage,
} from "../../testing";
import { CloudAccountsModal } from "./create/CloudAccountsModal";
import {
  ALICE,
  appIcons,
  initPageOnAlicesHub,
  menuItems,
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
