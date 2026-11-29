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
  stubSessionStorage,
  withAttr,
  withBackupReadings,
  withoutComputer,
  workspacesMessage,
} from "../../testing";
import { CloudAccountsModal } from "./create/CloudAccountsModal";
import {
  ALICE,
  initPageOnAlicesHub,
  menuItems,
  selectTab,
} from "./LandingPage.testing";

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
  });

  it("still offers the settings of a workspace of the user's own", () => {
    const { view } = initPageOnAlicesHub();

    expect(menuLabels(view())).toContain("Workspace settings");
  });

  it("offers a workspace's backups and the destroyed workspaces' only where backups can be browsed", () => {
    const hidden = initPageOnAlicesHub({ workspaces: STOPPED_ROW });
    expect(menuLabels(hidden.view())).not.toContain("Backups");
    expect(byId(hidden.view(), "landing-destroyed")).toBeUndefined();
    clearAppContextForTests();

    runWithoutComputer({ hasBackupBrowsing: true });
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

  it("draws the providers panel and its connection form only where the user has providers of their own", () => {
    const hidden = initPageOnAlicesHub();
    expect(byId(hidden.view(), "landing-providers")).toBeUndefined();
    expect(
      collectVnodes(hidden.view()).some(
        (vnode) => vnode.tag === CloudAccountsModal,
      ),
    ).toBe(false);
    clearAppContextForTests();

    runWithoutComputer({ hasLocalProviders: true });
    const shown = initPageOnAlicesHub();
    expect(byId(shown.view(), "landing-providers")).toBeDefined();
    expect(
      collectVnodes(shown.view()).some(
        (vnode) => vnode.tag === CloudAccountsModal,
      ),
    ).toBe(true);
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
