// The pages a platform with no computer of the user's behind it still shows
// (create, creating, destroying, recovery, settings): each draws there, and
// offers nothing a missing capability hides.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, registerAppContext } from "../../app-context";
import type { AppContext } from "../../app-context";
import { RecoveryModel } from "../../models/backups";
import type { RecoveryInfo } from "../../models/backups";
import { createEmptyStores } from "../../models/boot";
import { firstRunCover } from "../../models/firstRunCover";
import { getAppQueryClient } from "../../models/queryClient";
import { welcomeChatArrival } from "../../models/welcomeChatArrival";
import { PermissionsModel } from "../../models/workspacePermissions";
import { permissionsView } from "../../models/workspacePermissions.testing";
import type { PlatformAdapter } from "../../platform/adapter";
import type { Capabilities } from "../../platform/capabilities";
import type { CreateEnd, CreateStep } from "../../platform/lifecycle/creation";
import type { Operation } from "../../platform/lifecycle/operation";
import type { AnyVnode } from "../../testing";
import {
  accountEntry,
  accountsMessage,
  allText,
  attrsOf,
  byId,
  classesOf,
  collectVnodes,
  createFormDefaults,
  jsonResponse,
  namedSharedOwner,
  forwardedResponse,
  isWorkspaceStatusRequest,
  olderTemplateStatusResponse,
  platformOverFetch,
  platformOverLifecycleDeps,
  renderDeep,
  required,
  settingsOverview,
  settle,
  sharedWorkspaceEntry,
  withAttr,
  withBackupReadings,
  withCapabilities,
  withoutComputer,
  workspaceOptionsData,
  workspacesMessage,
} from "../../testing";
import {
  awaitingStorageState,
  backupState,
  heldLease,
} from "../../platform/workspace/backups.testing";
import type { BackupReading } from "../../platform/workspace/readings";
import type { WorkspaceSettingsOptions } from "../../platform/workspace/settingsOptions";
import { ShellState } from "../shell/shell-state";
import { CreatePage } from "./CreatePage";
import { CreatingPage } from "./CreatingPage";
import { CloudAccountsModal } from "./create/CloudAccountsModal";
import { HANGING_STATUS_CLASS } from "./create/FirstRunWelcome";
import { PresetCards } from "./create/PresetCards";
import { DestroyingPage } from "./DestroyingPage";
import { RecoveryPage } from "./RecoveryPage";
import { SettingsPage } from "./SettingsPage";
import { AccountCard } from "./settings/AccountCard";
import { AccountProviders } from "./settings/Providers";
import { providersMessage } from "./settings/Providers.testing";
import { BackupGroup } from "./workspace/BackupGroup";
import { permissionsNav } from "./workspace/PermissionsTab";

// The adapter a page finds as the running app's. The singletons a module
// makes as it is imported take the real one, as they do in the app.
const running = vi.hoisted(() => ({
  platform: null as PlatformAdapter | null,
}));
vi.mock("../../platform/current", async (importOriginal) => {
  const original =
    await importOriginal<typeof import("../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

/** A backend answering every request the same way, which records what it was asked. */
interface Backend {
  requests: string[];
  respond: (url: string, init?: RequestInit) => unknown;
}

function backend(respond: Backend["respond"] = () => ({})): Backend {
  return { requests: [], respond };
}

/** The desktop's adapter over `over`, its streams opened and never fed. */
function desktopOver(over: Backend): PlatformAdapter {
  const answer = (method: string, url: string, init?: RequestInit): unknown => {
    over.requests.push(`${method} ${url}`);
    return over.respond(url, init);
  };
  return platformOverLifecycleDeps({
    getJson: async (url) => answer("GET", url),
    postJson: async (url) => ({
      status: 200,
      body: answer("POST", url) as Record<string, unknown>,
    }),
    deleteResource: async (url) => {
      answer("DELETE", url);
      return 200;
    },
    openEventSource: () => ({
      close: () => undefined,
      onmessage: null,
      onerror: null,
    }),
  });
}

/** Run the page under test with no computer, and the capabilities given back. */
function runWithoutComputer(
  over: Backend,
  capabilities: Partial<Capabilities> = {},
): void {
  running.platform = withoutComputer(desktopOver(over), capabilities);
}

/** Every page's cleanup, run when its test ends. */
const cleanups: (() => void)[] = [];

afterEach(() => {
  for (const cleanup of cleanups.splice(0)) cleanup();
  firstRunCover.lower();
  welcomeChatArrival.cancel();
  getAppQueryClient().clear();
  clearAppContextForTests();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  running.platform = null;
});

function shown(view: unknown): AnyVnode[] {
  return collectVnodes(renderDeep(view));
}

function has(view: unknown, component: unknown): boolean {
  return collectVnodes(view).some((vnode) => vnode.tag === component);
}

describe("the create form with no computer", () => {
  /** The routed form, its options loaded, in a window on the options' account. */
  async function createForm(
    capabilities: Partial<Capabilities> = {},
  ): Promise<{ view: () => unknown; over: Backend }> {
    const defaults = createFormDefaults();
    const over = backend(() => defaults);
    runWithoutComputer(over, capabilities);
    registerAppContext({
      stores: {
        accounts: { hasAccounts: true, accounts: [], isSignedIn: () => true },
        providers: { connectionOwnerOptions: () => [] },
      },
      shell: {
        accountId: defaults.account?.user_id ?? "",
        isAccountSignedOut: () => false,
      },
    } as unknown as AppContext);
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    vi.spyOn(m.route, "param").mockImplementation(
      (() => undefined) as typeof m.route.param,
    );
    const vnode = m(CreatePage, {}) as m.Vnode;
    const page = CreatePage(vnode);
    page.oninit?.call(page, vnode);
    cleanups.push(() => (page.onremove as () => void).call(page));
    await settle();
    return { view: () => page.view.call(page, vnode), over };
  }

  it("draws the form, with a name and a way to create", async () => {
    const { view } = await createForm();

    expect(byId(view(), "host_name")).toBeDefined();
    expect(byId(view(), "create-submit")).toBeDefined();
    expect(allText(view())).toContain("Create a workspace");
  });

  it("offers a choice of where to run, and cloud accounts, only where the user has providers of their own", async () => {
    const hidden = await createForm();
    expect(has(hidden.view(), PresetCards)).toBe(false);
    expect(byId(hidden.view(), "launch_mode")).toBeUndefined();
    expect(has(hidden.view(), CloudAccountsModal)).toBe(false);
    expect(allText(hidden.view())).not.toContain("Where should it run?");

    const offered = await createForm({ hasLocalProviders: true });
    expect(has(offered.view(), PresetCards)).toBe(true);
    expect(byId(offered.view(), "launch_mode")).toBeDefined();
    expect(has(offered.view(), CloudAccountsModal)).toBe(true);
  });

  it("checks a typed name against no provider of the user's own", async () => {
    const { view, over } = await createForm();
    const asked = over.requests.length;
    vi.useFakeTimers();

    (
      attrsOf(byId(view(), "host_name") as AnyVnode).oninput as (
        event: unknown,
      ) => void
    )({
      target: { value: "garden" },
    });
    await vi.advanceTimersByTimeAsync(1000);

    expect(over.requests).toHaveLength(asked);
  });

  it("offers where backups go only where that can be chosen", async () => {
    const hidden = await createForm();
    expect(byId(hidden.view(), "backup_provider")).toBeUndefined();

    const offered = await createForm({ hasBackupDestinationChoice: true });
    expect(byId(offered.view(), "backup_provider")).toBeDefined();
  });

  it("offers web access only where a workspace can be given it", async () => {
    const hidden = await createForm();
    expect(byId(hidden.view(), "web-access-row")).toBeUndefined();

    const offered = await createForm({ hasPublishing: true });
    expect(byId(offered.view(), "web-access-row")).toBeDefined();
  });

  it("asks which repository and branch a workspace is made from only where a create names them", async () => {
    const hidden = await createForm();
    expect(byId(hidden.view(), "git_url")).toBeUndefined();
    expect(byId(hidden.view(), "branch")).toBeUndefined();

    const offered = await createForm({ hasTemplateChoice: true });
    // The field is required, so a form that drew it with nothing to put in it could not be sent.
    expect(attrsOf(byId(offered.view(), "git_url") as AnyVnode).required).toBe(true);
    expect(byId(offered.view(), "branch")).toBeDefined();
  });

  it("names a create under no account only where workspaces can have none", async () => {
    const defaults = createFormDefaults({ account: null });
    const forNoAccount = async (
      capabilities: Partial<Capabilities>,
    ): Promise<string> => {
      const over = backend(() => defaults);
      runWithoutComputer(over, capabilities);
      registerAppContext({
        stores: {
          accounts: {
            hasAccounts: false,
            accounts: [],
            isSignedIn: () => false,
          },
          providers: { connectionOwnerOptions: () => [] },
        },
        shell: { accountId: "", isAccountSignedOut: () => false },
      } as unknown as AppContext);
      vi.spyOn(m, "redraw").mockImplementation(() => undefined);
      vi.spyOn(m.route, "param").mockImplementation(
        (() => undefined) as typeof m.route.param,
      );
      const vnode = m(CreatePage, {}) as m.Vnode;
      const page = CreatePage(vnode);
      page.oninit?.call(page, vnode);
      cleanups.push(() => (page.onremove as () => void).call(page));
      await settle();
      return allText(byId(page.view.call(page, vnode), "create-account"));
    };

    expect(await forNoAccount({})).toBe("");
    expect(await forNoAccount({ hasDeviceAccount: true })).toBe(
      "Local account (this device only)",
    );
  });
});

describe("the creating page with no computer", () => {
  const ATTEMPT_ID = "create-attempt-0123abcd";

  /** The page on an attempt whose create answers `status`, or on the create `found` where the platform answers
   * the page with one already under way, once it has been open for `openForMs`. */
  async function creating(
    status: Record<string, unknown>,
    capabilities: Partial<Capabilities> = {},
    {
      isFollowed = true,
      isMotionReduced = false,
      found = null,
      openForMs = 5000,
    }: {
      isFollowed?: boolean;
      isMotionReduced?: boolean;
      found?: Operation<CreateStep, CreateEnd> | null;
      openForMs?: number;
    } = {},
  ) {
    vi.useFakeTimers();
    // The page asks the window whether motion is reduced, for a create it draws with its checklist, and the
    // address it is at, which the address of a workspace it enters is read against.
    vi.stubGlobal("window", {
      matchMedia: () => ({ matches: isMotionReduced }),
      location: { origin: "http://localhost" },
    });
    const over = backend(() => status);
    runWithoutComputer(over, capabilities);
    if (found !== null) {
      const platform = running.platform as PlatformAdapter;
      running.platform = {
        ...platform,
        lifecycle: { ...platform.lifecycle, creation: { ...platform.lifecycle.creation, resume: () => found } },
      };
    }
    if (!isFollowed) {
      // A create the platform cannot follow: its end says nothing of how the
      // create ended.
      const platform = running.platform as PlatformAdapter;
      running.platform = {
        ...platform,
        lifecycle: {
          ...platform.lifecycle,
          creation: {
            ...platform.lifecycle.creation,
            resume: (id) => ({
              id,
              subscribe: () => () => undefined,
              result: Promise.resolve({ ok: false, status: 404, body: null }),
            }),
          },
        },
      };
    }
    // Whether each time the page asked for the create it asked for it to be
    // tried again.
    const tryAgains: boolean[] = [];
    const followed = running.platform as PlatformAdapter;
    running.platform = {
      ...followed,
      lifecycle: {
        ...followed.lifecycle,
        creation: {
          ...followed.lifecycle.creation,
          resume: (id, options) => {
            tryAgains.push(options?.isTryAgain === true);
            return followed.lifecycle.creation.resume(id, options);
          },
        },
      },
    };
    const stores = {
      workspaces: { toAgentScopedId: (id: string) => id },
      accounts: { accounts: [] },
    };
    const hubVisits: number[] = [];
    const entered: string[] = [];
    registerAppContext({
      stores,
      shell: {
        stores,
        enterWorkspace: (id: string) => entered.push(id),
        requestFocusChat: () => undefined,
        routeToHub: () => hubVisits.push(1),
      },
    } as unknown as AppContext);
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    const vnode = m(CreatingPage, {
      agentId: ATTEMPT_ID,
    } as m.Attributes) as m.VnodeDOM;
    const page = CreatingPage(vnode);
    (page.oninit as (v: m.VnodeDOM) => void).call(page, vnode);
    cleanups.push(() => (page.onremove as () => void).call(page));
    await vi.advanceTimersByTimeAsync(openForMs);
    return {
      view: () => (page.view as (v: m.Vnode) => m.Vnode).call(page, vnode),
      over,
      hubVisits,
      entered,
      tryAgains,
    };
  }

  /** The buttons the page draws for a create that ended, by the answer each gives. */
  function answersOf(view: () => m.Vnode): unknown[] {
    return withAttr(renderDeep(view()), "data-answer").map(
      (node) => attrsOf(node)["data-answer"],
    );
  }

  /** The state of each item of the checklist the page draws, in the list's order. */
  function checklistStates(view: () => m.Vnode): unknown[] {
    return withAttr(byId(shown(view()), "creating-checklist"), "data-item").map((item) => attrsOf(item)["data-state"]);
  }

  /** Whether the page marks its progress for the opening animation. */
  function isOpeningMarked(view: () => m.Vnode): boolean {
    return classesOf(required(byId(shown(view()), "creating-progress"))).includes("create-intro");
  }

  /** A create under way on `step`, which began that step `stepAgeMs` before the page first looks. */
  function createFoundOn(step: CreateStep, stepAgeMs: number): Operation<CreateStep, CreateEnd> {
    return {
      id: ATTEMPT_ID,
      subscribe: (listener) => {
        listener({
          step,
          earlierSteps: [],
          logLines: [],
          isLogUnavailable: false,
          weighted: {
            progress: {
              percent: 0,
              percent_cap: 40,
              percent_per_second: 4,
              remaining_text: "",
              is_over_a_minute_left: false,
              current_label: "",
              steps: [],
            },
            readAtMs: Date.now() - stepAgeMs,
          },
        });
        return () => undefined;
      },
      result: new Promise(() => undefined),
    };
  }

  it("follows the create itself, reading no record of the attempt, and shows its progress without its log", async () => {
    const { view, over, hubVisits } = await creating({ status: "RUNNING" });

    expect(over.requests).not.toContain(
      `GET /ui/api/create/attempts/${ATTEMPT_ID}`,
    );
    expect(hubVisits).toEqual([]);
    expect(byId(shown(view()), "creating-welcome-bar")).toBeDefined();
    expect(allText(renderDeep(view()))).not.toContain("Show details");
  });

  it("offers the log's lines where the platform has them", async () => {
    const { view } = await creating(
      { status: "RUNNING" },
      { hasOperationLogs: true },
    );

    expect(allText(renderDeep(view()))).toContain("Show details");
  });

  it("says a create failed without offering the record's retry or dismissal, or a bug report", async () => {
    const { view } = await creating({
      status: "FAILED",
      error: "boom",
      error_kind: "",
    });

    const text = allText(renderDeep(view()));
    expect(byId(renderDeep(view()), "failure-view")).toBeDefined();
    expect(text).not.toContain("Retry");
    expect(text).not.toContain("Dismiss");
    expect(text).not.toContain("Run on this computer");
    expect(text).not.toContain("Report a bug");
  });

  it("offers a bug report for a create that failed wherever one can be filed", async () => {
    const { view } = await creating(
      { status: "FAILED", error: "boom", error_kind: "" },
      { hasBugReports: true },
    );

    expect(allText(renderDeep(view()))).toContain("Report a bug");
  });

  it("offers to try a failed create again and a way back to the home page, and no discard, in the record's place", async () => {
    const { view, over, hubVisits, tryAgains } = await creating({
      status: "FAILED",
      error: "boom",
      error_kind: "",
    });
    const actionOf = (id: string): (() => void) =>
      attrsOf(
        withAttr(renderDeep(view()), "data-answer").find(
          (node) => attrsOf(node)["data-answer"] === id,
        ) as AnyVnode,
      ).onclick as () => void;
    const text = allText(renderDeep(view()));
    expect(text).toContain("Try again");
    expect(text).toContain("Back to home");
    expect(text).not.toContain("Discard");

    // Loading the page asked for the create as it stands, and began nothing.
    expect(tryAgains).toEqual([false]);
    const asked = over.requests.length;
    actionOf("resume")();
    await vi.advanceTimersByTimeAsync(5000);
    // Only the button asks for the create to be tried again.
    expect(tryAgains).toEqual([false, true]);
    expect(over.requests.length).toBeGreaterThan(asked);
    expect(over.requests.some((request) => request.endsWith("/discard"))).toBe(false);

    actionOf("creating-leave")();
    expect(hubVisits).toEqual([1]);
  });

  it("says what a workspace that did not take its settings is owed, and offers no second try at a create that made it", async () => {
    const { view } = await creating({
      status: "FAILED",
      error: "The new workspace could not apply the settings it was created with: the backup part was refused",
      error_kind: "INITIAL_DATA_NOT_APPLIED",
    });

    const text = allText(renderDeep(view()));
    expect(text).toContain("was created, but it didn't take the settings it was created with");
    expect(text).toContain("open it there to give it your settings");
    expect(text).toContain("Back to home");
    expect(text).not.toContain("Try again");
    expect(text).not.toContain("Discard");
    expect(text).not.toContain("Dismiss");
    expect(answersOf(view)).not.toContain("resume");
  });

  it("offers to wait again for a workspace that was made and has not answered", async () => {
    const { view } = await creating({
      status: "FAILED",
      error: "nothing answered",
      error_kind: "WORKSPACE_NOT_ANSWERING",
    });

    const text = allText(renderDeep(view()));
    expect(text).toContain("was created, but it hasn't answered yet");
    // The sentence names the button, so the button is looked for itself.
    expect(text).toContain("select Try again to wait for it");
    expect(answersOf(view)).toContain("resume");
  });

  it("words a refused claim by the button this platform has, and offers no run on a computer it lacks", async () => {
    for (const errorKind of [
      "EMAIL_NOT_VERIFIED",
      "QUOTA_EXCEEDED",
      "NO_CLOUD_CAPACITY",
      "WAITLISTED",
    ]) {
      const { view } = await creating({
        status: "FAILED",
        error: "refused",
        error_kind: errorKind,
      });

      const text = allText(renderDeep(view()));
      expect(text).toContain("Couldn't create");
      expect(text).toContain("Try again");
      expect(text).not.toContain("Retry");
      expect(text).not.toContain("this computer");
      // A sentence can hold the words "Try again" itself, so the button is looked for itself.
      expect(answersOf(view), errorKind).toContain("resume");
    }
  });

  it("leaves for the home page when the create is one it cannot follow, and stays on one it can", async () => {
    const followed = await creating({ status: "RUNNING" });
    expect(followed.hubVisits).toEqual([]);

    const lost = await creating({ status: "RUNNING" }, {}, { isFollowed: false });

    expect(lost.hubVisits).toEqual([1]);
  });

  it("keeps the checklist to the height the welcome keeps under its heading, so the heading stands where the cover's does", async () => {
    const { view } = await creating({ status: "CREATING_WORKSPACE" });

    expect(classesOf(required(byId(shown(view()), "creating-progress"))).split(" ")).toContain(HANGING_STATUS_CLASS);
  });

  it("draws a checklist of what the create does where it has no log to show, and leaves that to the log where it has one", async () => {
    const { view } = await creating({ status: "CREATING_WORKSPACE" });
    const list = byId(shown(view()), "creating-checklist");
    expect(withAttr(list, "data-item").map((item) => attrsOf(item)["data-item"])).toEqual([
      "keys",
      "workspace",
      "encryption",
      "connection",
    ]);
    expect(allText(list)).toContain("Start your workspace");
    expect(byId(shown(view()), "creating-welcome-bar")).toBeDefined();

    const logged = await creating({ status: "CREATING_WORKSPACE" }, { hasOperationLogs: true });
    expect(byId(shown(logged.view()), "creating-checklist")).toBeUndefined();
    expect(byId(shown(logged.view()), "creating-welcome-bar")).toBeDefined();
  });

  it("moves the checklist on with time, and with the steps the create reports", async () => {
    const status = { status: "CREATING_WORKSPACE" };
    const { view } = await creating(status);
    // The page has had the five seconds of its opening.
    expect(checklistStates(view)).toEqual(["active", "planned", "planned", "planned"]);

    await vi.advanceTimersByTimeAsync(60_000);
    // The workspace is taken as started on time alone. Encryption waits for the claim's answer.
    expect(checklistStates(view)).toEqual(["done", "done", "active", "planned"]);

    status.status = "WAITING_FOR_READY";
    await vi.advanceTimersByTimeAsync(10_000);
    expect(checklistStates(view)).toEqual(["done", "done", "done", "active"]);
  });

  it("marks its progress for the opening for a create it sees begin, and not where motion is reduced", async () => {
    const opened = await creating({ status: "CREATING_WORKSPACE" });
    expect(isOpeningMarked(opened.view)).toBe(true);

    const reduced = await creating({ status: "CREATING_WORKSPACE" }, {}, { isMotionReduced: true });
    expect(isOpeningMarked(reduced.view)).toBe(false);
    // With no opening the list started as the create did, so it is five seconds further on.
    expect(checklistStates(reduced.view)).toEqual(["done", "active", "planned", "planned"]);
  });

  it("starts the checklist of a create it finds some way in where that create stands, with no opening", async () => {
    const { view } = await creating({}, {}, { found: createFoundOn("creating-workspace", 8000) });

    expect(isOpeningMarked(view)).toBe(false);
    // The claim began eight seconds before the page looked, which was five seconds ago: the workspace is taken as
    // started, and encryption waits for the claim's answer.
    expect(checklistStates(view)).toEqual(["done", "done", "active", "planned"]);
  });

  it("shows a create's failure in the checklist's place at once, though its opening is still playing", async () => {
    const status: Record<string, unknown> = { status: "CREATING_WORKSPACE" };
    const { view } = await creating(status, {}, { openForMs: 1000 });
    expect(isOpeningMarked(view)).toBe(true);
    expect(checklistStates(view)).toEqual(["planned", "planned", "planned", "planned"]);

    Object.assign(status, { status: "FAILED", error: "boom", error_kind: "" });
    // Long enough for the create's status to be read again, and a second and a half short of the opening's end.
    await vi.advanceTimersByTimeAsync(2500);

    expect(byId(renderDeep(view()), "failure-view")).toBeDefined();
    expect(byId(shown(view()), "creating-checklist")).toBeUndefined();
  });

  it("leaves for the workspace of a create that is done at once, though the checklist's opening is still playing", async () => {
    const status: Record<string, unknown> = { status: "CREATING_WORKSPACE" };
    const { view, entered } = await creating(status, {}, { openForMs: 1000 });
    expect(isOpeningMarked(view)).toBe(true);
    expect(checklistStates(view)).toEqual(["planned", "planned", "planned", "planned"]);
    expect(entered).toEqual([]);

    Object.assign(status, { status: "DONE", redirect_url: "/goto/agent-0123abcd/" });
    // Long enough for the create's status to be read again, and a second and a half short of the opening's end.
    await vi.advanceTimersByTimeAsync(2500);

    expect(entered).toEqual(["agent-0123abcd"]);
    expect(firstRunCover.state).toMatchObject({ createAttemptId: ATTEMPT_ID });
  });

  it("starts the checklist of a create that is tried again from its opening, wherever the failed one stood", async () => {
    const status: Record<string, unknown> = { status: "CREATING_WORKSPACE" };
    const { view } = await creating(status, {}, { openForMs: 20_000 });
    expect(checklistStates(view)).toEqual(["done", "done", "active", "planned"]);
    Object.assign(status, { status: "FAILED", error: "boom", error_kind: "" });
    await vi.advanceTimersByTimeAsync(2500);
    const tryAgain = required(
      withAttr(renderDeep(view()), "data-answer").find((node) => attrsOf(node)["data-answer"] === "resume"),
    );

    Object.assign(status, { status: "CREATING_WORKSPACE" });
    (attrsOf(tryAgain).onclick as () => void)();
    await vi.advanceTimersByTimeAsync(1000);

    expect(isOpeningMarked(view)).toBe(true);
    expect(checklistStates(view)).toEqual(["planned", "planned", "planned", "planned"]);
  });
});

describe("the destroying page with no computer", () => {
  function destroying(capabilities: Partial<Capabilities> = {}): unknown {
    runWithoutComputer(
      backend(() => ({ status: "RUNNING" })),
      capabilities,
    );
    const stores = createEmptyStores();
    registerAppContext({ stores, shell: new ShellState(stores) });
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    vi.spyOn(m.route, "param").mockReturnValue("agent-22");
    const vnode = { state: {} } as Parameters<
      NonNullable<typeof DestroyingPage.oninit>
    >[0];
    DestroyingPage.oninit?.call(vnode.state, vnode);
    cleanups.push(() =>
      DestroyingPage.onremove?.call(vnode.state, vnode as never),
    );
    return renderDeep(DestroyingPage.view.call(vnode.state, vnode as never));
  }

  it("shows the removal under way, without its log", () => {
    const page = destroying();

    expect(allText(page)).toContain("Destroying workspace");
    expect(allText(page)).toContain("Running...");
    expect(collectVnodes(page).some((vnode) => vnode.tag === "pre")).toBe(
      false,
    );
  });

  it("shows the log's lines where the platform has them", () => {
    expect(
      collectVnodes(destroying({ hasOperationLogs: true })).some(
        (vnode) => vnode.tag === "pre",
      ),
    ).toBe(true);
  });
});

describe("the recovery page with no computer", () => {
  const NOT_ANSWERING: RecoveryInfo = {
    agent_id: "agent-aa11",
    workspace_name: "alpha",
    health: "stuck",
    health_error: "",
    recovery_kind: "restart",
    ssh_command: "",
    is_host_offline: false,
    device_environment: "NONE",
    is_backend_unreachable: false,
    provider_label: "",
    unreachable_reason: "",
    is_device_cannot_connect: false,
    device_error_detail: "",
  };

  /** The page on a restart under way that has reported its first step. */
  function recovering(capabilities: Partial<Capabilities> = {}): unknown {
    runWithoutComputer(backend(), capabilities);
    const stores = createEmptyStores();
    registerAppContext({ stores, shell: new ShellState(stores) });
    vi.spyOn(m.route, "get").mockReturnValue("/agents/agent-aa11/recovery");
    const model = Object.assign(
      new RecoveryModel("agent-aa11", {
        platform: running.platform as PlatformAdapter,
        schedule: () => undefined,
        redraw: () => undefined,
      }),
      {
        info: NOT_ANSWERING,
        isRecoveryRunning: true,
        logLines: ["Stopping the system-services agent."],
      },
    );
    const vnode = {
      state: {
        model,
        returnTo: null,
        hasReturned: false,
        isDispatchSettled: true,
        heldMessage: null,
      },
    };
    return renderDeep(
      (RecoveryPage.view as (vnode: unknown) => m.Vnode)(vnode),
    );
  }

  it("shows the steps of a restart, without the log behind them", () => {
    const page = recovering();

    expect(allText(page)).toContain("Stopping the workspace.");
    expect(byId(page, "recovery-log-details")).toBeUndefined();
  });

  it("offers the log's lines where the platform has them", () => {
    const page = recovering({ hasOperationLogs: true });

    expect(allText(page)).toContain("Stopping the workspace.");
    expect(byId(page, "recovery-log-details")).toBeDefined();
  });

  it("offers to report the problem only where a bug report can be filed", () => {
    expect(allText(recovering())).not.toContain("Report a problem");
    clearAppContextForTests();

    expect(allText(recovering({ hasBugReports: true }))).toContain(
      "Report a problem",
    );
  });
});

describe("Settings with no computer, and with a capability missing", () => {
  const ALICE = accountEntry();
  const ALPHA = workspacesMessage().workspaces[0];
  const SHARED = sharedWorkspaceEntry({
    status: "accepted",
    owner: namedSharedOwner(),
  });

  interface Opened {
    view: () => AnyVnode[];
    over: Backend;
  }

  /** Settings opened on `route` in a window on Alice's account (or on `accountId`), over `platform`. The
   * workspace's sharing is off and its settings are `options` over the usual ones. */
  function openSettings(
    route: string,
    platformOver: (over: Backend) => PlatformAdapter,
    entries = [ALPHA],
    options: Partial<WorkspaceSettingsOptions> = {},
    accountId: string = ALICE.user_id,
  ): Opened {
    const over = backend((url) => {
      if (url.startsWith("/ui/api/settings")) return settingsOverview();
      if (url.startsWith("/ui/api/accounts/"))
        return { trim_status: null, privacy_policy_url: "" };
      if (url.startsWith("/api/v1/workspace-sharing/"))
        return { enabled: false, url: null, grants: null };
      if (url.endsWith("/options"))
        return workspaceOptionsData({ app_services: ["web"], ...options });
      if (url.endsWith("/permissions")) return permissionsView();
      return {};
    });
    running.platform = platformOver(over);
    const shell = new ShellState(createEmptyStores());
    shell.accountId = accountId;
    shell.stores.workspaces.applyWorkspacesMessage(
      workspacesMessage({ workspaces: entries }),
    );
    shell.stores.accounts.applyAccountsMessage(
      accountsMessage([ALICE], accountId),
    );
    shell.stores.providers.applyProvidersMessage(providersMessage());
    registerAppContext({ stores: shell.stores, shell });
    vi.stubGlobal("window", {});
    vi.spyOn(m.route, "get").mockReturnValue(route);
    vi.spyOn(m.route, "set").mockImplementation(() => undefined);
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    const page = SettingsPage() as unknown as {
      oninit: () => void;
      onremove: () => void;
      view: () => AnyVnode[];
    };
    page.oninit();
    cleanups.push(() => page.onremove());
    return { view: () => page.view(), over };
  }

  const bare = (over: Backend): PlatformAdapter =>
    withoutComputer(platformOverFetchOf(over));
  const desktopWithout =
    (capabilities: Partial<Capabilities>) =>
    (over: Backend): PlatformAdapter =>
      withCapabilities(platformOverFetchOf(over), capabilities);

  /** The desktop's adapter over `over` as a `fetch`, which the share panel's own routes travel on. Its
   * workspaces are on a template from before the workspace routes, so the backend answers for them. */
  function platformOverFetchOf(over: Backend): PlatformAdapter {
    return platformOverFetch((url, init) => {
      over.requests.push(`${init?.method ?? "GET"} ${url}`);
      return Promise.resolve(
        isWorkspaceStatusRequest(url)
          ? olderTemplateStatusResponse()
          : jsonResponse(over.respond(url, init)),
      );
    });
  }

  function tabIds(view: AnyVnode[]): string[] {
    return collectVnodes(view)
      .filter((vnode) => attrsOf(vnode).role === "tab")
      .map((tab) => String(attrsOf(tab).id));
  }

  function groups(view: AnyVnode[]): string[] {
    return withAttr(view, "data-settings-group").map((entry) =>
      String(attrsOf(entry)["data-settings-group"]),
    );
  }

  const OVER_ALPHA = `/settings?account=${ALICE.user_id}&workspace=${ALPHA.id}&tab=workspace`;

  it("opens on Account, with no settings of the app's own, and does not ask the computer for them", async () => {
    const { view, over } = openSettings(
      `/settings?account=${ALICE.user_id}`,
      bare,
    );
    view();
    await settle();

    expect(tabIds(view())).toEqual([
      "settings-tab-account",
      "settings-tab-workspace",
    ]);
    expect(
      withAttr(view(), "aria-selected")
        .filter((tab) => attrsOf(tab)["aria-selected"] === "true")
        .map((tab) => attrsOf(tab).id),
    ).toEqual(["settings-tab-account"]);
    expect(
      over.requests.some((request) => request.includes("/ui/api/settings")),
    ).toBe(false);
    expect(byId(view(), "settings-load-error")).toBeUndefined();
  });

  it("lists the pages of a workspace of the user's own with no computer, and reads them from the workspace's settings", async () => {
    const { view, over } = openSettings(OVER_ALPHA, bare);
    view();
    await settle();

    // Permissions are the machine's, hidden by a capability of their own, and Timezone compares the workspace
    // with this computer.
    expect(groups(view())).toEqual([
      "general",
      "sharing",
      "backup",
      "updates",
      "suggestions",
    ]);
    expect(over.requests.some((request) => request.endsWith("/options"))).toBe(
      true,
    );
    expect(byId(view(), "options-load-error")).toBeUndefined();
  });

  it("offers the machine's SSH command, and linking it to another account, only where there is a computer", async () => {
    const drawn = async (
      platformOver: (over: Backend) => PlatformAdapter,
    ): Promise<unknown> => {
      const { view } = openSettings(
        `${OVER_ALPHA}&group=general`,
        platformOver,
        [ALPHA],
        {
          ssh_command: "ssh user@alpha.example",
          has_account: true,
          account_email: ALICE.email,
          current_account: {
            user_id: ALICE.user_id,
            email: ALICE.email,
            display_name: null,
          },
        },
      );
      view();
      await settle();
      return renderDeep(view());
    };

    const withoutComputer = await drawn(bare);
    expect(byId(withoutComputer, "ssh-section")).toBeUndefined();
    expect(byId(withoutComputer, "disassociate-btn")).toBeUndefined();
    // Whose the workspace is is still said.
    expect(
      allText(byId(withoutComputer, "account-section") as AnyVnode),
    ).toContain(ALICE.email);

    const withComputer = await drawn(desktopWithout({}));
    expect(byId(withComputer, "ssh-section")).toBeDefined();
    expect(byId(withComputer, "disassociate-btn")).toBeDefined();
  });

  /** The Account tab of a window on the local account. */
  function localAccountTab(platformOver: (over: Backend) => PlatformAdapter): AnyVnode[] {
    return openSettings("/settings?account=local&tab=account", platformOver, [ALPHA], {}, "local").view();
  }

  it("offers a second account, from the local account's tab, only where a window can hold more than one", () => {
    const single = localAccountTab(desktopWithout({ hasMultipleAccounts: false }));
    expect(byId(single, "settings-local-account")).toBeDefined();
    expect(byId(single, "settings-add-account")).toBeUndefined();

    expect(byId(localAccountTab(desktopWithout({})), "settings-add-account")).toBeDefined();
  });

  it("draws an account's providers only where the user has providers of their own", () => {
    const ACCOUNT_TAB = `/settings?account=${ALICE.user_id}&tab=account`;

    for (const platformOver of [bare, desktopWithout({ hasLocalProviders: false })]) {
      const hidden = openSettings(ACCOUNT_TAB, platformOver).view();
      expect(has(hidden, AccountCard)).toBe(true);
      expect(has(hidden, AccountProviders)).toBe(false);
      expect(allText(renderDeep(hidden))).not.toContain("Where this account's workspaces can run.");
    }

    const shownOnDesktop = openSettings(ACCOUNT_TAB, desktopWithout({})).view();
    expect(has(shownOnDesktop, AccountCard)).toBe(true);
    expect(has(shownOnDesktop, AccountProviders)).toBe(true);
  });

  it("points the local account at This computer for its connections only where the user has providers of their own", () => {
    const hidden = localAccountTab(desktopWithout({ hasLocalProviders: false }));
    expect(byId(hidden, "settings-local-account")).toBeDefined();
    expect(byId(hidden, "local-account-show-computer")).toBeUndefined();

    const pointed = localAccountTab(desktopWithout({}));
    expect(byId(pointed, "local-account-show-computer")).toBeDefined();
  });

  it("offers no channel for new workspaces where the build decides which one a create is made on", () => {
    const desktop = openSettings(
      `/settings?account=${ALICE.user_id}&tab=account`,
      desktopWithout({}),
    );

    expect(has(desktop.view(), AccountCard)).toBe(true);
    expect(byId(desktop.view(), "settings-new-workspaces")).toBeUndefined();
  });

  it("offers no choice of the account's on reporting errors where the app's own settings hold that choice", () => {
    const desktop = openSettings(
      `/settings?account=${ALICE.user_id}&tab=account`,
      desktopWithout({}),
    );

    expect(has(desktop.view(), AccountCard)).toBe(true);
    expect(byId(desktop.view(), "settings-error-reporting")).toBeUndefined();
    expect(byId(desktop.view(), "web-report-errors-toggle")).toBeUndefined();
  });

  it("still says who shared a workspace with the account", () => {
    const { view } = openSettings(
      `/settings?account=${ALICE.user_id}&tab=workspace`,
      bare,
      [SHARED],
    );

    expect(tabIds(view())).toEqual([
      "settings-tab-account",
      "settings-tab-workspace",
    ]);
    expect(allText(view())).toContain("About");
    expect(groups(view())).toEqual([]);
  });

  it("lists a workspace's Permissions page only where its permissions can be read", () => {
    const hidden = openSettings(
      `${OVER_ALPHA}&group=permissions`,
      desktopWithout({ hasMachinePermissions: false }),
    );
    expect(groups(hidden.view())).toEqual([
      "general",
      "sharing",
      "backup",
      "updates",
      "timezone",
      "suggestions",
    ]);
    // The page asked for is not one this platform lists, so General stands in for it.
    expect(
      withAttr(hidden.view(), "data-settings-group")
        .filter((entry) => attrsOf(entry)["aria-pressed"] === "true")
        .map((entry) => attrsOf(entry)["data-settings-group"]),
    ).toEqual(["general"]);

    const listed = openSettings(
      `${OVER_ALPHA}&group=permissions`,
      desktopWithout({}),
    );
    expect(groups(listed.view())).toContain("permissions");
  });

  it("lists a workspace's Suggestions page on a platform with no computer too", () => {
    const listed = openSettings(`${OVER_ALPHA}&group=suggestions`, bare);

    expect(groups(listed.view())).toContain("suggestions");
  });

  it("offers the switch that gives a workspace web access only where that can be done", async () => {
    const drawn = async (
      capabilities: Partial<Capabilities>,
    ): Promise<unknown> => {
      const { view } = openSettings(
        `${OVER_ALPHA}&group=sharing`,
        desktopWithout(capabilities),
      );
      view();
      await settle();
      return renderDeep(view());
    };

    // The page is there either way: who the workspace is shared with is read and changed on every platform.
    const elsewhere = await drawn({ hasPublishing: false });
    expect(byId(elsewhere, "ws-share-invite")).toBeDefined();
    expect(byId(elsewhere, "ws-share-publish")).toBeUndefined();
    expect(byId(elsewhere, "ws-share-turn-on")).toBeUndefined();
    expect(allText(byId(elsewhere, "ws-share-off-notice") as AnyVnode)).toBe(
      "Sharing is off for this workspace. It can be turned on from the Imbue Studio desktop app.",
    );

    const here = await drawn({});
    expect(byId(here, "ws-share-publish")).toBeDefined();
    expect(byId(here, "ws-share-turn-on")).toBeDefined();
  });

  it("offers the app's own update on the Sharing page of a workspace that is too new, only where the app updates itself", async () => {
    const tooNew =
      (capabilities: Partial<Capabilities>) =>
      (over: Backend): PlatformAdapter =>
        withCapabilities(
          platformOverFetch((url, init) => {
            over.requests.push(`${init?.method ?? "GET"} ${url}`);
            return Promise.resolve(
              isWorkspaceStatusRequest(url)
                ? forwardedResponse({
                    schema: 1,
                    template_ref: "minds-v99.0.0",
                    operations: [],
                    compatibility: 99,
                  })
                : jsonResponse(over.respond(url, init)),
            );
          }),
          capabilities,
        );
    const buttonLabels = async (
      capabilities: Partial<Capabilities>,
    ): Promise<string[]> => {
      const { view } = openSettings(
        `${OVER_ALPHA}&group=sharing`,
        tooNew(capabilities),
      );
      view();
      await settle();
      const page = renderDeep(view());
      expect(allText(page)).toContain(
        "newer version than this copy of Imbue Studio",
      );
      return collectVnodes(page)
        .filter((vnode) => vnode.tag === "button")
        .map((button) => allText(button));
    };

    expect(await buttonLabels({ hasAppUpdates: true })).toContain(
      "Update Imbue Studio",
    );
    expect(await buttonLabels({ hasAppUpdates: false })).not.toContain(
      "Update Imbue Studio",
    );
  });

  it("lists a workspace's Sharing page with no computer, and offers no web access there", async () => {
    const { view } = openSettings(`${OVER_ALPHA}&group=sharing`, bare);
    view();
    await settle();
    const page = renderDeep(view());

    expect(byId(page, "ws-share-invite")).toBeDefined();
    expect(byId(page, "ws-share-publish")).toBeUndefined();
    expect(byId(page, "ws-share-turn-on")).toBeUndefined();
  });

  it("offers where a workspace's backups go on every platform, and the check of its backup service only where the platform has one", async () => {
    const drawn = async (
      capabilities: Partial<Capabilities>,
    ): Promise<{ text: string; requests: string[] }> => {
      const over = backend();
      // What is kept of a destroyed workspace's backups is said of Imbue Cloud's storage alone.
      running.platform = withBackupReadings(
        withCapabilities(platformOverFetchOf(over), capabilities),
        {
          "agent-aa11": {
            state: backupState(),
            isCurrent: true,
            storageSupplyFailure: null,
          },
        },
      );
      const shell = new ShellState(createEmptyStores());
      registerAppContext({ stores: shell.stores, shell });
      vi.spyOn(m, "redraw").mockImplementation(() => undefined);
      const group = BackupGroup();
      const vnode = { attrs: { agentId: "agent-aa11" }, state: {} };
      (group.oninit as (vnode: unknown) => void)(vnode);
      cleanups.push(() => (group.onremove as (vnode: unknown) => void)(vnode));
      await settle();
      // The form is folded until asked for.
      (vnode.state as { isStorageFormOpen: boolean }).isStorageFormOpen = true;
      return {
        text: allText((group.view as (vnode: unknown) => m.Vnode)(vnode)),
        requests: over.requests,
      };
    };

    const all = await drawn({});
    expect(all.text).toContain("Where your backups are stored");
    expect(all.text).toContain("My own storage");
    expect(all.text).toContain("Recently destroyed workspaces page");
    expect(all.requests.some((request) => request.includes("/backups"))).toBe(
      true,
    );

    // Where a new workspace's backups go is a choice of the create form's
    // alone; a workspace's own storage form offers every destination.
    const noChoice = await drawn({ hasBackupDestinationChoice: false });
    expect(noChoice.text).toContain("Where your backups are stored");
    expect(noChoice.text).toContain("Imbue Studio");
    expect(noChoice.text).toContain("My own storage");
    expect(noChoice.text).toContain("Nowhere -- turn backups off");
    expect(noChoice.text).toContain("Recently destroyed workspaces page");

    const noCheck = await drawn({ hasBackupServiceCheck: false });
    expect(noCheck.text).toContain("Where your backups are stored");
    // The heading stands over the workspace's own account of its backups,
    // which every platform shows, as it shows the backups themselves.
    expect(noCheck.text.startsWith("Backups")).toBe(true);
    expect(all.text.startsWith("Backups")).toBe(true);
    expect(noCheck.text).toContain("Recent backups");
    expect(noCheck.text).toContain("kept for 30 days, then deleted");
    expect(noCheck.text).not.toContain("Recently destroyed workspaces page");
    // The check of the backup service, and what it offers to fix, are this
    // computer's.
    expect(noCheck.text).not.toContain("Backup service verification");
    expect(noCheck.text).not.toContain("Fix backup problems");
    expect(all.text).toContain("Backup service verification");
    expect(all.text).toContain("Fix backup problems");
    expect(
      noCheck.requests.some((request) => request.includes("/backup-check")),
    ).toBe(false);
    expect(
      all.requests.some((request) => request.includes("/backup-check")),
    ).toBe(true);
  });

  it("draws a workspace's backups from the workspace's own account of them, with no computer", async () => {
    const drawn = async (
      reading: BackupReading | null,
    ): Promise<{ page: AnyVnode; text: string; requests: string[] }> => {
      const over = backend();
      const platform = withoutComputer(platformOverFetchOf(over));
      running.platform =
        reading === null
          ? platform
          : withBackupReadings(platform, { "agent-aa11": reading });
      const shell = new ShellState(createEmptyStores());
      registerAppContext({ stores: shell.stores, shell });
      vi.spyOn(m, "redraw").mockImplementation(() => undefined);
      const group = BackupGroup();
      const vnode = { attrs: { agentId: "agent-aa11" }, state: {} };
      (group.oninit as (vnode: unknown) => void)(vnode);
      cleanups.push(() => (group.onremove as (vnode: unknown) => void)(vnode));
      await settle();
      const page = (group.view as (vnode: unknown) => m.Vnode)(
        vnode,
      ) as unknown as AnyVnode;
      return { page, text: allText(page), requests: over.requests };
    };
    /** The sentence and the details of the notice that the backups are not running. */
    const problemOf = (page: AnyVnode): { message: string; details: string } =>
      attrsOf(byId(page, "backup-setup-problem") as AnyVnode).error as {
        message: string;
        details: string;
      };

    const ready = await drawn({
      state: backupState(),
      isCurrent: true,
      storageSupplyFailure: null,
    });
    expect(allText(byId(ready.page, "backup-destination"))).toBe(
      "This workspace's backups are kept in Imbue Studio's storage.",
    );
    expect(byId(ready.page, "backup-setup-progress")).toBeUndefined();
    expect(byId(ready.page, "backup-setup-problem")).toBeUndefined();
    expect(byId(ready.page, "backup-task-running")).toBeUndefined();
    // The workspace's own account is drawn from what was last read of it,
    // and its backups are listed on every platform. The check of its backup
    // service is asked of no computer here.
    expect(
      ready.requests.some((request) => request.includes("/backup-check")),
    ).toBe(false);

    // Imbue Cloud's storage keeps a destroyed workspace's backups for a time and then deletes them.
    expect(allText(byId(ready.page, "backup-retention"))).toBe(
      "If this workspace is destroyed, its backups are kept for 30 days, then deleted automatically.",
    );

    // Nothing of the kind is true of storage of the user's own, so nothing is said of it.
    const ownStorage = await drawn({
      state: backupState({
        destination: "OWN_STORAGE",
        repository: "s3:s3.example.com/bucket/workspace",
      }),
      isCurrent: true,
      storageSupplyFailure: null,
    });
    expect(allText(byId(ownStorage.page, "backup-destination"))).toContain(
      "kept in storage of your own",
    );
    expect(byId(ownStorage.page, "backup-retention")).toBeUndefined();
    expect(ownStorage.text).not.toContain("kept for 30 days");

    const off = await drawn({
      state: backupState({
        destination: "NONE",
        is_configured: false,
        setup: { state: "NONE" },
      }),
      isCurrent: true,
      storageSupplyFailure: null,
    });
    expect(off.text).toContain("Backups are turned off for this workspace.");
    expect(byId(off.page, "backup-retention")).toBeUndefined();

    const settingUp = await drawn({
      state: backupState({
        destination: "OWN_STORAGE",
        repository: "s3:https://s3.example/mine",
        is_configured: false,
        setup: { state: "INITIALIZING", finished_at: null },
      }),
      isCurrent: true,
      storageSupplyFailure: null,
    });
    expect(settingUp.text).toContain(
      "kept in storage of your own (s3:https://s3.example/mine)",
    );
    expect(allText(byId(settingUp.page, "backup-setup-progress"))).toContain(
      "This workspace is setting up its backups...",
    );

    const failed = await drawn({
      state: backupState({
        is_configured: false,
        setup: {
          state: "FAILED",
          detail: "restic init failed (exit 1): permission denied",
          retry_at: 1_800_000_120,
        },
      }),
      isCurrent: true,
      storageSupplyFailure: null,
    });
    expect(problemOf(failed.page).message).toMatch(
      /^This workspace's backups aren't running: it couldn't set them up, and tries again at \d/,
    );
    expect(problemOf(failed.page).details).toBe(
      "restic init failed (exit 1): permission denied",
    );

    const awaiting = await drawn({
      state: awaitingStorageState(),
      isCurrent: true,
      storageSupplyFailure: { outcome: "NO_ROOM", detail: "no room" },
    });
    expect(problemOf(awaiting.page).message).toContain(
      "Your Imbue Cloud plan has no room for this workspace's backups.",
    );

    const restoring = await drawn({
      state: backupState({
        lease: heldLease("restore"),
      }),
      isCurrent: true,
      storageSupplyFailure: null,
    });
    expect(allText(byId(restoring.page, "backup-task-running"))).toBe(
      "A restore is running in this workspace.",
    );

    // A workspace that gives no account of its backups draws none.
    const unread = await drawn(null);
    expect(byId(unread.page, "backup-state")).toBeUndefined();
    expect(byId(unread.page, "backup-retention")).toBeUndefined();
    expect(unread.text).toContain("Where your backups are stored");
  });

  it("says that a workspace's backups are off while this computer's listing still shows its last backup, and leaves it to the listing's status once that says so", async () => {
    const drawn = async (
      listing: Record<string, unknown>,
    ): Promise<{ page: AnyVnode; text: string }> => {
      const over = backend((url) =>
        /\/workspaces\/agent-aa11\/backups(\?|$)/.test(url) ? listing : {},
      );
      running.platform = withBackupReadings(platformOverFetchOf(over), {
        "agent-aa11": {
          state: backupState({
            destination: "NONE",
            is_configured: false,
            setup: { state: "NONE" },
          }),
          isCurrent: true,
          storageSupplyFailure: null,
        },
      });
      const shell = new ShellState(createEmptyStores());
      registerAppContext({ stores: shell.stores, shell });
      vi.spyOn(m, "redraw").mockImplementation(() => undefined);
      const group = BackupGroup();
      const vnode = { attrs: { agentId: "agent-aa11" }, state: {} };
      (group.oninit as (vnode: unknown) => void)(vnode);
      cleanups.push(() => (group.onremove as (vnode: unknown) => void)(vnode));
      await settle();
      const page = (group.view as (vnode: unknown) => m.Vnode)(
        vnode,
      ) as unknown as AnyVnode;
      return { page, text: allText(page) };
    };
    const OFF = "Backups are turned off for this workspace.";

    // This computer's copy of the credentials has not followed the workspace yet.
    const ahead = await drawn({
      is_configured: true,
      snapshots: [{ snapshot_id: "snap-1", time: "2026-01-01T00:00:00Z" }],
      snapshots_total: 1,
    });
    expect(ahead.text).toContain("Last backup:");
    expect(allText(byId(ahead.page, "backup-destination"))).toBe(OFF);

    const followed = await drawn({ is_configured: false, snapshots: [] });
    expect(byId(followed.page, "backup-destination")).toBeUndefined();
    expect(followed.text).toContain(`Backups ${OFF}`);
  });

  it("lists a new connection on every platform, and this computer's sections only where there is one", () => {
    const sections = (capabilities: Partial<Capabilities>): string[] => {
      running.platform = withCapabilities(
        platformOverFetchOf(backend()),
        capabilities,
      );
      const model = Object.assign(new PermissionsModel("agent-aa11"), {
        status: "ready",
        data: permissionsView(),
      });
      const nav = permissionsNav(model, null, () => undefined);
      return withAttr(nav, "data-perm-nav").map((entry) =>
        String(attrsOf(entry)["data-perm-nav"]),
      );
    };

    expect(sections({})).toEqual(
      expect.arrayContaining([
        "add-connection",
        "local-files",
        "this-computer",
        "client-permissions",
      ]),
    );
    // A platform with no browser to sign in with connects a service by its
    // typed credentials, from the same section.
    expect(sections({ hasServiceSignIn: false })).toContain("add-connection");
    const withoutThisComputer = sections({ hasComputer: false });
    expect(withoutThisComputer).not.toContain("local-files");
    expect(withoutThisComputer).not.toContain("this-computer");
    expect(withoutThisComputer).not.toContain("client-permissions");
    expect(withoutThisComputer).toContain("add-connection");
    // The account keeps what each workspace's pages may use where there is
    // no computer to keep it on.
    const inTheAccount = sections({ hasComputer: false, keepsClientPermissionsInAccount: true });
    expect(inTheAccount).toContain("client-permissions");
    expect(inTheAccount).not.toContain("this-computer");
  });
});
