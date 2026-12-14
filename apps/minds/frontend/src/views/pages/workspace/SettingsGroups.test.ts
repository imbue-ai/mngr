import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  clearAppContextForTests,
  getAppContext,
  registerAppContext,
} from "../../../app-context";
import { createEmptyStores } from "../../../models/boot";
import { WINDOW_LOGIN_LAPSED_SENTENCE } from "../../../models/errors";
import type { PlatformAdapter } from "../../../platform/adapter";
import { getPlatform } from "../../../platform/current";
import type { UiWorkspaceUpdate } from "../../../platform/feed/messages";
import type { WorkspaceMachineSizeData } from "../../../models/workspaceOptions";
import type { WorkspaceSettingsOptions } from "../../../platform/workspace/settingsOptions";
import { WorkspaceOptionsModel } from "../../../models/workspaceOptions";
import { ShellState } from "../../shell/shell-state";
import type { AnyVnode } from "../../../testing";
import {
  allText,
  attrsOf,
  byId,
  classesOf,
  collectVnodes,
  jsonResponse,
  renderDeep,
  required,
  settle,
  timezoneData,
  timezoneStoreAnswering,
  withMindsNative,
  workspaceOptionsData,
} from "../../../testing";
import { CopyField } from "../../components/Layout";
import type { WorkspaceOwnSettingsGroup } from "../settings/settings-route";
import { BackupGroup } from "./BackupGroup";
import { WorkspaceSettingsGroup, timezoneNavDot, updatesNavDot } from "./SettingsGroups";
import { SuggestionsGroup } from "./SuggestionsGroup";
import { UpdatesGroup } from "./UpdatesGroup";

// The adapter the page finds as the running app's, for a test that replaces a
// part of it; null leaves the real one.
const running = vi.hoisted(() => ({
  platform: null as PlatformAdapter | null,
}));
vi.mock("../../../platform/current", async (importOriginal) => {
  const original =
    await importOriginal<typeof import("../../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

/** The running app's adapter with each closer reading of a workspace, and
 * its end, written to `events` and asked of nothing. */
function recordingWatches(events: string[]): PlatformAdapter {
  const platform = getPlatform();
  const real = platform.workspace.readings;
  const workspace: PlatformAdapter["workspace"] = Object.create(
    platform.workspace,
    {
      readings: {
        value: {
          refreshAll: () => real.refreshAll(),
          refresh: (workspaceId) => real.refresh(workspaceId),
          watch: (workspaceId) => {
            events.push(`watch ${workspaceId}`);
            return () => events.push(`stop ${workspaceId}`);
          },
          subscribe: (listener) => real.subscribe(listener),
          backupsOf: (workspaceId) => real.backupsOf(workspaceId),
        } satisfies PlatformAdapter["workspace"]["readings"],
      },
    },
  );
  return Object.create(platform, {
    workspace: { value: workspace },
  }) as PlatformAdapter;
}

// Two machines, one without backups: the pane's state must be keyed on which
// is being drawn.
const UNBACKED = "agent-" + "a".repeat(8);
const BACKED = "agent-" + "b".repeat(8);
/** Where the pages are drawn: Settings' Workspace & apps tab, on a workspace picked there rather than the one
 * behind Settings. */
const SETTINGS_ROUTE = `/settings?account=local&tab=workspace&settings_workspace=${BACKED}&group=general`;
/** That route after a move to the Account tab, which changes nothing else. */
const ACCOUNT_TAB_ROUTE = `/settings?account=local&tab=account&settings_workspace=${BACKED}&group=general`;

const OUT_OF_DATE: UiWorkspaceUpdate = {
  availability: "OUT_OF_DATE",
  current_version: "minds-v0.3.9",
  supported_version: "minds-v0.4.1",
  activity: "IDLE",
};

interface Harness {
  /** Draw one of a machine's pages against the same component instance, as a
   * change of Settings' rail or picker would. */
  draw: (
    agentId: string,
    group?: WorkspaceOwnSettingsGroup,
    data?: Partial<WorkspaceSettingsOptions>,
  ) => m.Children;
  requests: string[];
  /** The per-machine model the page draws against, keyed by agent id. */
  models: Map<string, WorkspaceOptionsModel>;
  /** Run the component's oncreate or onupdate for a draw, which is where it scrolls. */
  runHook: (
    hook: "oncreate" | "onupdate",
    agentId: string,
    group: WorkspaceOwnSettingsGroup,
    isOwnerSectionAsked: boolean,
  ) => void;
  /** Take the page away, as leaving Settings does. */
  remove: () => void;
}

function pressableWithLabel(
  node: AnyVnode,
  label: string,
): AnyVnode | undefined {
  return collectVnodes(node).find(
    (vnode) =>
      typeof attrsOf(vnode).onclick === "function" &&
      allText(vnode.children).includes(label),
  );
}

function press(node: AnyVnode, label: string): void {
  const pressable = pressableWithLabel(node, label);
  if (pressable === undefined) throw new Error(`no "${label}" to press`);
  if (attrsOf(pressable).disabled === true)
    throw new Error(`"${label}" is disabled`);
  (attrsOf(pressable).onclick as () => void)();
}

function harness(
  respond: (url: string, init?: RequestInit) => Promise<Response> = () =>
    Promise.resolve(jsonResponse({})),
  sshCommandByAgent: Record<string, string> = {},
): Harness {
  const shell = new ShellState(createEmptyStores());
  registerAppContext({ stores: shell.stores, shell });
  shell.stores.updates.applyUpdatesMessage({
    type: "workspace_updates",
    updates: {
      [UNBACKED]: { ...OUT_OF_DATE, is_backup_configured: false },
      [BACKED]: { ...OUT_OF_DATE, is_backup_configured: true },
    },
    update_window: "2:00 AM-5:00 AM",
  });
  const requests: string[] = [];
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
    requests.push(url);
    return respond(url, init);
  });
  // A successful press routes and redraws; there is no mount for either.
  vi.spyOn(m.route, "get").mockReturnValue(SETTINGS_ROUTE);
  vi.spyOn(m.route, "set").mockImplementation(() => undefined);
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);

  const models = new Map<string, WorkspaceOptionsModel>();
  const instance = WorkspaceSettingsGroup() as unknown as m.Component;
  function modelFor(
    agentId: string,
    data: Partial<WorkspaceSettingsOptions> = {},
  ): WorkspaceOptionsModel {
    let model = models.get(agentId);
    if (model === undefined) {
      model = new WorkspaceOptionsModel(agentId);
      model.data = workspaceOptionsData({
        agent_id: agentId,
        host_id: `host-${agentId}`,
        name: agentId,
        palette: { blue: "#aabbcc", pink: "#e8a7a8" },
        whole_service: "",
        ssh_command: sshCommandByAgent[agentId] ?? "",
        ...data,
      });
      model.lastSavedColor = model.data.color;
      models.set(agentId, model);
    }
    return model;
  }
  function vnodeFor(
    agentId: string,
    group: WorkspaceOwnSettingsGroup,
    isOwnerSectionAsked: boolean,
    data: Partial<WorkspaceSettingsOptions> = {},
  ): m.Vnode {
    const attrs = { model: modelFor(agentId, data), group, isOwnerSectionAsked };
    return m(instance, attrs as unknown as m.Attributes) as m.Vnode;
  }
  function draw(
    agentId: string,
    group: WorkspaceOwnSettingsGroup = "updates",
    data: Partial<WorkspaceSettingsOptions> = {},
  ): m.Children {
    return (instance.view as unknown as (v: m.Vnode) => m.Children).call(
      instance,
      vnodeFor(agentId, group, false, data),
    );
  }
  function runHook(
    hook: "oncreate" | "onupdate",
    agentId: string,
    group: WorkspaceOwnSettingsGroup,
    isOwnerSectionAsked: boolean,
  ): void {
    (instance[hook] as unknown as (v: m.Vnode) => void).call(
      instance,
      vnodeFor(agentId, group, isOwnerSectionAsked),
    );
  }
  function remove(): void {
    (instance.onremove as unknown as (v: m.Vnode) => void).call(
      instance,
      vnodeFor(BACKED, "general", false),
    );
  }
  return { draw, requests, models, runHook, remove };
}

/** A dispatch answers over several promise hops: the request, its body parse,
 * the store's lock release, then the pane's own callback. */
async function settleDispatch(): Promise<void> {
  for (let index = 0; index < 5; index += 1) await settle();
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  clearAppContextForTests();
  running.platform = null;
});

describe("a workspace's settings pages", () => {
  it("draws only the page asked for, with no nav of its own", () => {
    const { draw } = harness();

    const general = collectVnodes(draw(BACKED, "general"));
    expect(general.some((vnode) => attrsOf(vnode).id === "account-section")).toBe(true);
    expect(
      general.some(
        (vnode) => vnode.tag === BackupGroup || vnode.tag === UpdatesGroup || vnode.tag === SuggestionsGroup,
      ),
    ).toBe(false);

    const backup = collectVnodes(draw(BACKED, "backup"));
    expect(backup.filter((vnode) => vnode.tag === BackupGroup).map((vnode) => attrsOf(vnode).agentId)).toEqual([
      BACKED,
    ]);
    expect(backup.some((vnode) => attrsOf(vnode).id === "account-section")).toBe(false);

    const updates = collectVnodes(draw(BACKED, "updates"));
    expect(updates.filter((vnode) => vnode.tag === UpdatesGroup).map((vnode) => attrsOf(vnode).agentId)).toEqual([
      BACKED,
    ]);

    const suggestions = collectVnodes(draw(BACKED, "suggestions"));
    expect(
      suggestions.filter((vnode) => vnode.tag === SuggestionsGroup).map((vnode) => attrsOf(vnode)),
    ).toEqual([{ agentId: BACKED }]);
    expect(suggestions.some((vnode) => attrsOf(vnode).id === "account-section")).toBe(false);

    // The list of pages is Settings' rail's.
    for (const page of [general, backup, updates, suggestions]) {
      expect(page.some((vnode) => vnode.tag === "nav")).toBe(false);
      expect(page.some((vnode) => attrsOf(vnode)["data-settings-group"] !== undefined)).toBe(false);
    }
  });

  it("draws nothing before the workspace's options have loaded", () => {
    const { draw, models } = harness();
    draw(BACKED, "general");
    const model = models.get(BACKED);
    if (model === undefined) throw new Error("the machine's model was not built");
    model.data = null;

    expect(draw(BACKED, "general")).toBeNull();
  });
});

describe("the closer reading of the workspace whose settings are open", () => {
  it("is held once for the workspace drawn, follows the page to another workspace, and ends when the page is left", () => {
    const events: string[] = [];
    running.platform = recordingWatches(events);
    const { draw, remove } = harness();

    draw(BACKED, "general");
    draw(BACKED, "updates");
    expect(events).toEqual([`watch ${BACKED}`]);

    draw(UNBACKED, "updates");
    expect(events).toEqual([
      `watch ${BACKED}`,
      `stop ${BACKED}`,
      `watch ${UNBACKED}`,
    ]);

    remove();
    expect(events).toEqual([
      `watch ${BACKED}`,
      `stop ${BACKED}`,
      `watch ${UNBACKED}`,
      `stop ${UNBACKED}`,
    ]);
  });

  it("ends once the workspace's options are no longer loaded, with no workspace read in its place", () => {
    const events: string[] = [];
    running.platform = recordingWatches(events);
    const { draw, models } = harness();
    draw(BACKED, "general");
    const model = models.get(BACKED);
    if (model === undefined) throw new Error("the machine's model was not built");

    model.data = null;
    draw(BACKED, "general");

    expect(events).toEqual([`watch ${BACKED}`, `stop ${BACKED}`]);
  });
});

describe("the Updates entry's dot in Settings' rail", () => {
  it("wears the titlebar pill's colour while the pill shows, and nothing otherwise", () => {
    harness();
    // Out of date, nothing handling it: the pill's orange dot.
    expect(classesOf(updatesNavDot(BACKED) as AnyVnode)).toContain("bg-warning");
    expect(attrsOf(updatesNavDot(BACKED) as AnyVnode).id).toBe("updates-nav-dot");

    getAppContext().stores.updates.applyUpdatesMessage({
      type: "workspace_updates",
      updates: { [BACKED]: { ...OUT_OF_DATE, availability: "UP_TO_DATE", verdict: "UPDATED_WITH_REBUILD_ITEMS" } },
      update_window: "2:00 AM-5:00 AM",
    });
    // A landed update with a note: good news, green.
    expect(classesOf(updatesNavDot(BACKED) as AnyVnode)).toContain("bg-success");

    getAppContext().stores.updates.applyUpdatesMessage({
      type: "workspace_updates",
      updates: { [BACKED]: { ...OUT_OF_DATE, is_scheduled: true } },
      update_window: "2:00 AM-5:00 AM",
    });
    // A schedule asks nothing, so there is no pill and no dot.
    expect(updatesNavDot(BACKED)).toBeNull();
  });
});

describe("the Timezone entry's dot in Settings' rail", () => {
  async function readTimezoneAnswering(answer: ReturnType<typeof timezoneData>): Promise<void> {
    const stores = getAppContext().stores;
    stores.timezones = timezoneStoreAnswering(answer);
    await stores.timezones.refresh(BACKED);
  }

  it("wears the titlebar pill's colour while a switch is offered, and nothing otherwise", async () => {
    harness();
    expect(timezoneNavDot(BACKED)).toBeNull();

    await readTimezoneAnswering(timezoneData());
    expect(classesOf(timezoneNavDot(BACKED) as AnyVnode)).toContain("bg-warning");

    await readTimezoneAnswering(timezoneData({ is_chosen_by_user: true, is_switch_offered: false }));
    expect(timezoneNavDot(BACKED)).toBeNull();
  });
});

describe("General's Owner section on a workspace on an account-owned provider", () => {
  /** The drawn Owner section's text, whitespace collapsed, and whether it offers an Unlink. */
  function ownerSection(root: m.Children): {
    text: string;
    hasUnlink: boolean;
  } {
    const section = collectVnodes(root).find(
      (vnode) => attrsOf(vnode).id === "account-section",
    );
    if (section === undefined)
      throw new Error("the Owner section was not drawn");
    return {
      text: allText(section.children)
        .replace(/\s+/g, " ")
        .replace(/ ([.,])/g, "$1")
        .trim(),
      hasUnlink: collectVnodes(section).some(
        (vnode) => attrsOf(vnode).id === "disassociate-btn",
      ),
    };
  }

  it("says the account cannot change and names the owner, with no Unlink to press", () => {
    const { draw } = harness();
    const section = ownerSection(
      draw(UNBACKED, "general", {
        is_account_owned_provider: true,
        leased_owner_email: "owner@example.com",
      }),
    );

    expect(section.text).toBe(
      "This workspace is owned by owner@example.com. This workspace runs on a provider owned by its account (Imbue Cloud, or one of the account's cloud connections), so its account link is fixed and cannot be changed.",
    );
    expect(section.hasUnlink).toBe(false);
  });

  it("names the linked account for a workspace on its own account's provider, with no Unlink", () => {
    const { draw } = harness();
    const section = ownerSection(
      draw(UNBACKED, "general", {
        is_account_owned_provider: true,
        has_account: true,
        account_email: "me@example.com",
        current_account: {
          user_id: "user-1",
          email: "me@example.com",
          display_name: null,
        },
        leased_owner_email: "",
      }),
    );

    expect(section.text).toBe(
      "Linked to me@example.com. This workspace runs on a provider owned by its account (Imbue Cloud, or one of the account's cloud connections), so its account link is fixed and cannot be changed.",
    );
    expect(section.hasUnlink).toBe(false);
  });

  it("leaves the owner out when it is not known", () => {
    const { draw } = harness();
    const section = ownerSection(
      draw(UNBACKED, "general", {
        is_account_owned_provider: true,
        leased_owner_email: "",
      }),
    );

    expect(section.text).toBe(
      "This workspace runs on a provider owned by its account (Imbue Cloud, or one of the account's cloud connections), so its account link is fixed and cannot be changed.",
    );
    expect(section.hasUnlink).toBe(false);
  });
});

describe("General's Owner section", () => {
  it("sits in General under the heading Owner, after the workspace's own settings and before the danger zone", () => {
    const text = allText(harness().draw(UNBACKED, "general"));

    const owner = text.indexOf("Owner");
    expect(owner).toBeGreaterThan(text.indexOf("Color"));
    expect(owner).toBeLessThan(text.indexOf("Danger zone"));
    // The section is headed "Owner", never "Account".
    expect(text).not.toContain("Account");
  });

  it("sends a workspace with no account to link to Settings' Account tab, keeping the workspace's place", () => {
    const root = harness().draw(UNBACKED, "general");
    const section = required(collectVnodes(root).find((vnode) => attrsOf(vnode).id === "account-section"));

    press(section, "Sign in or create an account");

    expect(vi.mocked(m.route.set).mock.calls).toEqual([[ACCOUNT_TAB_ROUTE, undefined, { replace: true }]]);
  });

  describe("when the arrival asked for it", () => {
    /** A document holding the Owner section (or not yet), recording each scroll to it. */
    function stubOwnerSection(): { scrolls: unknown[]; setIsDrawn: (isDrawn: boolean) => void } {
      const scrolls: unknown[] = [];
      let isSectionDrawn = true;
      vi.stubGlobal("document", {
        getElementById: (id: string) =>
          id === "account-section" && isSectionDrawn
            ? { scrollIntoView: (options: unknown) => scrolls.push(options) }
            : null,
      });
      return { scrolls, setIsDrawn: (isDrawn) => (isSectionDrawn = isDrawn) };
    }

    it("scrolls the Owner section into view once, and not again on every redraw", () => {
      const { runHook } = harness();
      const { scrolls } = stubOwnerSection();

      runHook("oncreate", UNBACKED, "general", true);
      runHook("onupdate", UNBACKED, "general", true);
      runHook("onupdate", UNBACKED, "general", true);

      expect(scrolls).toEqual([{ block: "start" }]);
    });

    it("leaves the page where it is for an arrival that did not ask", () => {
      const { runHook } = harness();
      const { scrolls } = stubOwnerSection();

      runHook("oncreate", UNBACKED, "general", false);
      runHook("onupdate", UNBACKED, "general", false);

      expect(scrolls).toEqual([]);
    });

    it("waits for General, and for the section to be on the page", () => {
      const { runHook } = harness();
      const { scrolls, setIsDrawn } = stubOwnerSection();

      runHook("oncreate", UNBACKED, "backup", true);
      expect(scrolls).toEqual([]);

      // General, but its options are still loading: nothing to scroll to yet.
      setIsDrawn(false);
      runHook("onupdate", UNBACKED, "general", true);
      expect(scrolls).toEqual([]);

      setIsDrawn(true);
      runHook("onupdate", UNBACKED, "general", true);
      expect(scrolls).toHaveLength(1);
    });

    it("scrolls again for a later ask, after the first was left behind", () => {
      const { runHook } = harness();
      const { scrolls } = stubOwnerSection();

      runHook("oncreate", UNBACKED, "general", true);
      // Choosing a rail entry drops the ask from the URL.
      runHook("onupdate", UNBACKED, "backup", false);
      runHook("onupdate", UNBACKED, "general", true);

      expect(scrolls).toHaveLength(2);
    });
  });
});

describe("General's Owner section's link to an account", () => {
  const OFFERED = {
    user_id: "user-1",
    email: "me@example.com",
    display_name: null,
  };

  /** A pane whose PATCH of the association answers `patchStatus`, and whose options reload answers the drawn data. */
  function linkingHarness(patchStatus: number): Harness {
    let drawn: Harness | null = null;
    const pane = harness((url, init) => {
      if (init?.method === "PATCH")
        return Promise.resolve(
          jsonResponse(
            patchStatus === 200 ? {} : { error: "refused" },
            patchStatus,
          ),
        );
      const model = drawn?.models.get(UNBACKED);
      return Promise.resolve(jsonResponse(model?.data ?? {}));
    });
    drawn = pane;
    return pane;
  }

  it("leaves for the window's account's hub once the workspace belongs to the account", async () => {
    const { draw, requests } = linkingHarness(200);
    const routeSet = vi.spyOn(m.route, "set");
    const root = draw(UNBACKED, "general", { accounts: [OFFERED] });

    press(root as AnyVnode, `Link to ${OFFERED.email}`);
    await settleDispatch();

    // The association is patched, then the options reloaded (which fetches the panes' own data too).
    expect(requests.slice(0, 2)).toEqual([
      `/api/v1/workspaces/${UNBACKED}`,
      `/ui/api/workspaces/${UNBACKED}/options`,
    ]);
    expect(routeSet.mock.calls.map((call) => call[0])).toEqual([
      "/account/local/",
    ]);
  });

  it("stays put and shows the refusal when the association is refused", async () => {
    const { draw, models } = linkingHarness(400);
    const routeSet = vi.spyOn(m.route, "set");
    const root = draw(UNBACKED, "general", { accounts: [OFFERED] });

    press(root as AnyVnode, `Link to ${OFFERED.email}`);
    await settleDispatch();

    expect(routeSet).not.toHaveBeenCalled();
    expect(models.get(UNBACKED)?.accountError?.message).toBe("refused");
  });
});

describe("the General settings group's color picker", () => {
  function swatch(root: m.Children, hex: string): AnyVnode {
    const found = collectVnodes(root).find(
      (vnode) => attrsOf(vnode).hex === hex,
    );
    if (found === undefined) throw new Error(`no ${hex} swatch was drawn`);
    return found;
  }

  function hexInput(root: m.Children): AnyVnode {
    const found = collectVnodes(root).find(
      (vnode) => attrsOf(vnode).id === "color-hex-input",
    );
    if (found === undefined) throw new Error("the hex input was not drawn");
    return found;
  }

  /** A pane whose color saves record the sent color and stay unanswered until released, oldest first. */
  function heldSaveHarness(): {
    draw: Harness["draw"];
    sentColors: string[];
    releaseOldest: () => void;
  } {
    const sentColors: string[] = [];
    const heldReplies: (() => void)[] = [];
    const { draw } = harness((_url, init) => {
      sentColors.push(
        (JSON.parse(String(init?.body)) as { color: string }).color,
      );
      return new Promise<Response>((resolve) =>
        heldReplies.push(() => resolve(jsonResponse({}))),
      );
    });
    const releaseOldest = (): void => {
      const release = heldReplies.shift();
      if (release === undefined) throw new Error("no color save is in flight");
      release();
    };
    return { draw, sentColors, releaseOldest };
  }

  it("keeps the swatches live and sends each pick at once while a save is still running", async () => {
    const { draw, sentColors, releaseOldest } = heldSaveHarness();

    (
      attrsOf(swatch(draw(UNBACKED, "general"), "#e8a7a8"))
        .onclick as () => void
    )();
    const whileSaving = draw(UNBACKED, "general");

    expect(attrsOf(swatch(whileSaving, "#e8a7a8")).selected).toBe(true);
    expect(attrsOf(swatch(whileSaving, "#aabbcc")).disabled).toBe(false);
    expect(allText(whileSaving)).not.toContain("Saving");

    (attrsOf(hexInput(whileSaving)).oninput as (text: string) => void)("#12");
    expect(attrsOf(swatch(draw(UNBACKED, "general"), "#e8a7a8")).selected).toBe(
      true,
    );

    (attrsOf(swatch(whileSaving, "#aabbcc")).onclick as () => void)();
    expect(attrsOf(swatch(draw(UNBACKED, "general"), "#aabbcc")).selected).toBe(
      true,
    );
    expect(sentColors).toEqual(["#e8a7a8", "#aabbcc"]);

    releaseOldest();
    await settleDispatch();
    expect(attrsOf(swatch(draw(UNBACKED, "general"), "#aabbcc")).selected).toBe(
      true,
    );
  });

  it("saves a valid hex draft on commit and then shows the normalized pick", () => {
    const { draw, sentColors } = heldSaveHarness();

    (attrsOf(hexInput(draw(UNBACKED, "general"))).oninput as (text: string) => void)("#123");
    (attrsOf(hexInput(draw(UNBACKED, "general"))).oncommit as () => void)();
    const afterCommit = draw(UNBACKED, "general");

    expect(sentColors).toEqual(["#112233"]);
    expect(attrsOf(hexInput(afterCommit)).value).toBe("#112233");
    expect(allText(afterCommit)).not.toContain("not valid");
  });

  it("drops an unsaved draft on cancel and shows the color in effect again", () => {
    const { draw, sentColors } = heldSaveHarness();
    const shown = attrsOf(hexInput(draw(UNBACKED, "general"))).value;

    (attrsOf(hexInput(draw(UNBACKED, "general"))).oninput as (text: string) => void)("#123456");
    expect(attrsOf(hexInput(draw(UNBACKED, "general"))).color).toBe("#123456");
    (attrsOf(hexInput(draw(UNBACKED, "general"))).oncancel as () => void)();
    (attrsOf(hexInput(draw(UNBACKED, "general"))).oncommit as () => void)();

    expect(sentColors).toEqual([]);
    expect(attrsOf(hexInput(draw(UNBACKED, "general"))).value).toBe(shown);
  });
});

describe("the General settings group's rename", () => {
  it("sends the same name again from a failed rename's Try again", async () => {
    let isHostUnreachable = true;
    const { draw, requests } = harness(() =>
      Promise.resolve(
        isHostUnreachable
          ? jsonResponse({ error: "Failed to rename workspace host: ssh timed out" }, 502)
          : jsonResponse({}),
      ),
    );
    press(renderDeep(draw(BACKED, "general")) as AnyVnode, "Save");
    await settleDispatch();
    const failed = renderDeep(draw(BACKED, "general")) as AnyVnode;
    expect(allText(byId(failed, "rename-error"))).toContain(
      "Couldn't rename this workspace. Try again. If this persists, report a bug.",
    );

    isHostUnreachable = false;
    press(byId(failed, "rename-error") as AnyVnode, "Try again");
    await settleDispatch();

    const renames = requests.filter((url) => url.endsWith("/rename"));
    expect(renames).toEqual([
      `/api/v1/workspaces/${BACKED}/rename`,
      `/api/v1/workspaces/${BACKED}/rename`,
    ]);
    expect(byId(renderDeep(draw(BACKED, "general")), "rename-error")).toBeUndefined();
  });

  it("asks for a restart, not another try, when this window's login lapsed", async () => {
    const retry = vi.fn();
    await withMindsNative({ retry }, async () => {
      const { draw } = harness(() =>
        Promise.resolve(jsonResponse({ error: "Unauthorized" }, 401)),
      );
      press(renderDeep(draw(BACKED, "general")) as AnyVnode, "Save");
      await settleDispatch();

      const notice = collectVnodes(draw(BACKED, "general")).find(
        (vnode) => attrsOf(vnode).id === "rename-error",
      );
      if (notice === undefined) throw new Error("the failure was not drawn");
      expect(attrsOf(notice).error).toEqual(
        expect.objectContaining({ message: WINDOW_LOGIN_LAPSED_SENTENCE }),
      );
      const actions = attrsOf(notice).actions as {
        label: string;
        onclick: () => void;
      }[];
      expect(actions.map((action) => action.label)).toEqual([
        "Restart Imbue Studio",
      ]);
      expect(attrsOf(notice).isBugReportOffered).toBe(false);
      actions[0].onclick();
    });

    expect(retry).toHaveBeenCalledOnce();
  });
});

describe("the General settings group's SSH command", () => {
  it("offers a remote machine's SSH command outside recovery, and nothing for a machine without one", () => {
    const command = "ssh -i /k/id -p 2222 root@203.0.113.7";
    const { draw } = harness(undefined, { [BACKED]: command });

    const copyValues = (root: m.Children): unknown[] =>
      collectVnodes(root)
        .filter((vnode) => vnode.tag === CopyField)
        .map((vnode) => attrsOf(vnode).value);

    expect(copyValues(draw(BACKED, "general"))).toEqual([command]);
    expect(allText(draw(UNBACKED, "general"))).not.toContain(
      "Connect over SSH",
    );
    expect(copyValues(draw(UNBACKED, "general"))).toEqual([]);
  });
});

describe("the General settings group while its provider is erroring", () => {
  it("offers Sign in for an expired Imbue Cloud sign-in, and says it can't check otherwise", () => {
    const signedOut = harness().draw(BACKED, "general", {
      is_stale: true,
      is_provider_signed_out: true,
    });
    expect(allText(signedOut)).toContain(
      "Sign in to Imbue Cloud again  to rename this workspace or change its color.",
    );
    const signInButton = (root: m.Children): AnyVnode | undefined =>
      collectVnodes(root).find(
        (vnode) =>
          typeof attrsOf(vnode).onclick === "function" &&
          allText(vnode.children) === "Sign in",
      );
    const signIn = signInButton(signedOut);
    if (signIn === undefined) throw new Error("no Sign in button");
    (attrsOf(signIn).onclick as () => void)();
    // Settings' Account tab, where the sign-in lives.
    expect(vi.mocked(m.route.set).mock.calls).toEqual([[ACCOUNT_TAB_ROUTE, undefined, { replace: true }]]);

    const otherwise = harness().draw(BACKED, "general", { is_stale: true });
    expect(allText(otherwise)).toContain(
      "Imbue Studio can't check on this workspace right now",
    );
    expect(allText(otherwise)).not.toContain("Sign in to Imbue Cloud again");
    expect(signInButton(otherwise)).toBeUndefined();
  });
});

describe("the General settings group of a workspace another computer runs", () => {
  it("offers neither the machine's size nor its removal, and says where both are done", () => {
    const h = harness();

    const elsewhere = collectVnodes(
      h.draw(UNBACKED, "general", { run_on_other_device: "Josh's laptop" }),
    );
    const idsOf = (vnodes: AnyVnode[]): unknown[] =>
      vnodes.map((vnode) => attrsOf(vnode).id);
    expect(idsOf(elsewhere)).not.toContain("machine-size-section");
    expect(idsOf(elsewhere)).not.toContain("destroy-btn");
    const line = elsewhere.find(
      (vnode) => attrsOf(vnode).id === "machine-on-other-device",
    );
    expect(allText(line)).toBe(
      "This workspace runs on Josh's laptop. Restart, resize or remove it from the Imbue Studio desktop app.",
    );
    // Its name and colour are the record's, which this client changes.
    expect(idsOf(elsewhere)).toContain("rename-section");
    expect(idsOf(elsewhere)).toContain("color-section");

    const here = collectVnodes(h.draw(BACKED, "general"));
    expect(idsOf(here)).toContain("machine-size-section");
    expect(idsOf(here)).toContain("destroy-btn");
    expect(idsOf(here)).not.toContain("machine-on-other-device");
  });
});

describe("the General settings group's Machine size section", () => {
  const RECORDED: WorkspaceMachineSizeData = {
    is_available: true,
    cpu_count: 4,
    memory_gb: 8,
    disk_gb: null,
    is_resizable: false,
    is_disk_resizable: false,
    target_memory_gb: null,
    target_disk_gb: null,
    is_restart_needed_to_apply: false,
  };

  /** Draw the General group for one machine whose size has loaded as `size`. */
  function drawWithSize(
    h: Harness,
    agentId: string,
    size: WorkspaceMachineSizeData | null,
  ): m.Children {
    h.draw(agentId, "general");
    const model = h.models.get(agentId);
    if (model === undefined)
      throw new Error("the machine's model was not built");
    model.machineSize = size;
    return h.draw(agentId, "general");
  }

  function machineSizeSection(root: m.Children): AnyVnode | undefined {
    return collectVnodes(root).find(
      (vnode) => attrsOf(vnode).id === "machine-size-section",
    );
  }

  /** The dimensions of the resize fields drawn in the section, in order. */
  function sizeFields(section: AnyVnode): AnyVnode[] {
    return collectVnodes(section).filter(
      (vnode) => attrsOf(vnode).dimension !== undefined,
    );
  }

  function typeSize(section: AnyVnode, dimension: string, value: string): void {
    const field = sizeFields(section).find(
      (vnode) => attrsOf(vnode).dimension === dimension,
    );
    if (field === undefined)
      throw new Error(`no ${dimension} field to type into`);
    (attrsOf(field).oninput as (text: string) => void)(value);
  }

  it("says the size is being read, not reported, or not readable before it is known, and shows it read-only for a machine that cannot be resized", () => {
    const h = harness();

    const reading = machineSizeSection(drawWithSize(h, UNBACKED, null));
    if (reading === undefined) throw new Error("the section was not drawn");
    expect(allText(reading)).toContain("Reading the machine's size");

    const model = h.models.get(UNBACKED);
    if (model === undefined)
      throw new Error("the machine's model was not built");
    model.machineSizeState = "unavailable";
    const unreported = machineSizeSection(h.draw(UNBACKED, "general"));
    if (unreported === undefined) throw new Error("the section was not drawn");
    expect(allText(unreported)).toContain("does not report its size");

    // A read that failed is not a machine without a size.
    model.machineSizeState = "load_failed";
    const unread = machineSizeSection(h.draw(UNBACKED, "general"));
    if (unread === undefined) throw new Error("the section was not drawn");
    expect(allText(unread)).toContain("could not be read");
    expect(allText(unread)).not.toContain("does not report its size");

    const section = machineSizeSection(drawWithSize(h, UNBACKED, RECORDED));
    if (section === undefined) throw new Error("the section was not drawn");
    expect(allText(section)).toContain("4 CPUs · 8 GB RAM");
    expect(allText(section)).not.toContain("Reading the machine's size");
    expect(sizeFields(section)).toEqual([]);
    expect(pressableWithLabel(section, "Apply and restart")).toBeUndefined();
  });

  it("shows the size with a loading state in place of the controls until the resize offer is read", () => {
    const section = machineSizeSection(
      drawWithSize(harness(), UNBACKED, {
        ...RECORDED,
        cpu_count: null,
        disk_gb: 28,
        is_resize_offer_pending: true,
      }),
    );
    if (section === undefined) throw new Error("the section was not drawn");

    expect(allText(section)).toContain("8 GB RAM · 28 GB disk");
    expect(allText(section)).toContain(
      "Checking whether this machine's size can be changed",
    );
    expect(pressableWithLabel(section, "Save size")).toBeUndefined();
    expect(pressableWithLabel(section, "Apply and restart")).toBeUndefined();
  });

  it("notes an Imbue Cloud machine's pending size and the restart that applies it", () => {
    const section = machineSizeSection(
      drawWithSize(harness(), UNBACKED, {
        ...RECORDED,
        cpu_count: null,
        disk_gb: 28,
        target_memory_gb: 16,
        is_restart_needed_to_apply: true,
      }),
    );
    if (section === undefined) throw new Error("the section was not drawn");

    expect(allText(section)).toContain("8 GB RAM · 28 GB disk");
    expect(allText(section)).toContain(
      "A new size is pending (16 GB RAM · 28 GB disk). Restart this workspace's machine to apply it.",
    );
  });

  it("offers CPUs and memory for a docker machine, and the disk too for a lima machine", () => {
    const h = harness();

    const docker = machineSizeSection(
      drawWithSize(h, UNBACKED, { ...RECORDED, is_resizable: true }),
    );
    if (docker === undefined)
      throw new Error("the docker section was not drawn");
    expect(sizeFields(docker).map((field) => attrsOf(field).dimension)).toEqual(
      ["cpu_count", "memory_gb"],
    );
    expect(pressableWithLabel(docker, "Apply and restart")).toBeDefined();

    const lima = machineSizeSection(
      drawWithSize(h, BACKED, {
        ...RECORDED,
        disk_gb: 100,
        is_resizable: true,
        is_disk_resizable: true,
      }),
    );
    if (lima === undefined) throw new Error("the lima section was not drawn");
    expect(sizeFields(lima).map((field) => attrsOf(field).dimension)).toEqual([
      "cpu_count",
      "memory_gb",
      "disk_gb",
    ]);
  });

  it("posts the typed size on Apply and keeps the draft while the machine restarts", async () => {
    const docker = { ...RECORDED, is_resizable: true };
    const posted: unknown[] = [];
    const h = harness((url, init) => {
      if (url.startsWith("/api/v1/")) {
        posted.push(JSON.parse(String(init?.body)));
        return Promise.resolve(
          jsonResponse({ is_restart_dispatched: true, operation_id: UNBACKED }),
        );
      }
      // Discovery has not caught up: the re-read still reports the old size.
      return Promise.resolve(jsonResponse(docker));
    });
    const section = machineSizeSection(drawWithSize(h, UNBACKED, docker));
    if (section === undefined) throw new Error("the section was not drawn");

    typeSize(section, "memory_gb", "16");
    const typed = machineSizeSection(h.draw(UNBACKED, "general"));
    if (typed === undefined) throw new Error("the section was not redrawn");
    press(typed, "Apply and restart");
    await settleDispatch();
    const after = machineSizeSection(h.draw(UNBACKED, "general"));
    if (after === undefined) throw new Error("the section was not redrawn");

    expect(posted).toEqual([{ memory_gb: 16 }]);
    expect(h.requests).toEqual([
      `/api/v1/workspaces/${UNBACKED}/machine-size`,
      `/ui/api/workspaces/${UNBACKED}/machine-size`,
    ]);
    expect(allText(after)).toContain(
      "The machine is restarting to apply the new size.",
    );
    // No second resize while the restart runs.
    const apply = pressableWithLabel(after, "Apply and restart");
    expect(apply === undefined ? undefined : attrsOf(apply).disabled).toBe(
      true,
    );
    const memoryField = sizeFields(after).find(
      (field) => attrsOf(field).dimension === "memory_gb",
    );
    expect(
      memoryField === undefined ? undefined : attrsOf(memoryField).value,
    ).toBe("16");
  });

  const CLOUD: WorkspaceMachineSizeData = {
    ...RECORDED,
    cpu_count: null,
    disk_gb: 28,
    is_resizable: true,
    is_disk_resizable: true,
    is_running: true,
    is_transitioning: false,
    memory_choices_gb: [8, 16, 24, 32],
    is_memory_capped_by_plan: true,
    plan_memory_limit_gb: 40,
    other_machines_memory_gb: 8,
    max_disk_gb: 200,
    plan_disk_limit_gb: 280,
    other_machines_disk_gb: 28,
  };

  /** The RAM select of a drawn section, rendered through its component. */
  function memorySelect(section: AnyVnode): AnyVnode {
    const select = collectVnodes(renderDeep(section) as m.Children).find(
      (vnode) => vnode.tag === "select" && attrsOf(vnode).name === "memory_gb",
    );
    if (select === undefined) throw new Error("the RAM select was not drawn");
    return select;
  }

  it("offers an Imbue Cloud machine the RAM sizes its plan allows, a bounded disk, and no CPUs", () => {
    const section = machineSizeSection(
      drawWithSize(harness(), UNBACKED, CLOUD),
    );
    if (section === undefined) throw new Error("the section was not drawn");

    expect(allText(section)).toContain("8 GB RAM · 28 GB disk");
    const options = collectVnodes(memorySelect(section)).filter(
      (vnode) => vnode.tag === "option",
    );
    expect(options.map((option) => attrsOf(option).value)).toEqual([
      "8",
      "16",
      "24",
      "32",
    ]);
    expect(allText(options[options.length - 1])).toBe("32 GB (plan limit)");
    expect(
      sizeFields(section).map((field) => attrsOf(field).dimension),
    ).toEqual(["disk_gb"]);
    const disk = sizeFields(section)[0];
    expect(attrsOf(disk).min).toBe("28");
    expect(attrsOf(disk).max).toBe("200");
    expect(pressableWithLabel(section, "Save size")).toBeDefined();
    expect(pressableWithLabel(section, "Apply and restart")).toBeUndefined();
    expect(allText(section)).toContain(
      "Your plan allows 40 GB of RAM across running machines",
    );
    expect(allText(section)).toContain("other running machines use 8 GB");
    expect(allText(section)).toContain("The disk can grow to 200 GB");

    // The quota leaves no disk headroom: the bound is floored at the current disk.
    const full = machineSizeSection(
      drawWithSize(harness(), UNBACKED, { ...CLOUD, max_disk_gb: 28 }),
    );
    if (full === undefined) throw new Error("the section was not drawn");
    expect(allText(full)).toContain(
      "The plan leaves no room to grow the disk.",
    );
    expect(allText(full)).not.toContain("can grow to");
  });

  it("offers a running Imbue Cloud machine with a pending size a restart, and a stopped one only a note", () => {
    const h = harness();
    const pending = {
      ...CLOUD,
      target_memory_gb: 16,
      is_restart_needed_to_apply: true,
    };

    const running = machineSizeSection(drawWithSize(h, UNBACKED, pending));
    if (running === undefined)
      throw new Error("the running section was not drawn");
    expect(allText(running)).toContain(
      "A new size is pending (16 GB RAM · 28 GB disk)",
    );
    expect(allText(running)).toContain("backs up the machine's disks first");
    expect(pressableWithLabel(running, "Restart now")).toBeDefined();

    const stopped = machineSizeSection(
      drawWithSize(h, BACKED, { ...pending, is_running: false }),
    );
    if (stopped === undefined)
      throw new Error("the stopped section was not drawn");
    expect(pressableWithLabel(stopped, "Restart now")).toBeUndefined();
    expect(allText(stopped)).toContain(
      "Restart this workspace's machine to apply it.",
    );
  });

  it("holds the Imbue Cloud controls while the machine is starting or stopping", () => {
    const section = machineSizeSection(
      drawWithSize(harness(), UNBACKED, {
        ...CLOUD,
        is_running: false,
        is_transitioning: true,
      }),
    );
    if (section === undefined) throw new Error("the section was not drawn");

    expect(allText(section)).toContain("starting or stopping");
    const save = pressableWithLabel(section, "Save size");
    expect(save === undefined ? undefined : attrsOf(save).disabled).toBe(true);
    expect(attrsOf(memorySelect(section)).disabled).toBe(true);
  });

  it("saves a picked Imbue Cloud size without a restart, then offers the restart", async () => {
    const posted: unknown[] = [];
    let recorded: WorkspaceMachineSizeData = CLOUD;
    const h = harness((url, init) => {
      if (url.startsWith("/api/v1/")) {
        posted.push(JSON.parse(String(init?.body)));
        recorded = {
          ...CLOUD,
          target_memory_gb: 16,
          is_restart_needed_to_apply: true,
        };
        return Promise.resolve(
          jsonResponse({ is_restart_dispatched: false, operation_id: null }),
        );
      }
      return Promise.resolve(jsonResponse(recorded));
    });
    const section = machineSizeSection(drawWithSize(h, UNBACKED, CLOUD));
    if (section === undefined) throw new Error("the section was not drawn");

    const onchange = attrsOf(memorySelect(section)).onchange as (
      event: Event,
    ) => void;
    onchange({ target: { value: "16" } } as unknown as Event);
    const picked = machineSizeSection(h.draw(UNBACKED, "general"));
    if (picked === undefined) throw new Error("the section was not redrawn");
    press(picked, "Save size");
    await settleDispatch();
    const after = machineSizeSection(h.draw(UNBACKED, "general"));
    if (after === undefined) throw new Error("the section was not redrawn");

    expect(posted).toEqual([{ memory_gb: 16 }]);
    expect(h.requests).toEqual([
      `/api/v1/workspaces/${UNBACKED}/machine-size`,
      `/ui/api/workspaces/${UNBACKED}/machine-size`,
    ]);
    // The pending size is the one notice about it; no second "saved" line.
    expect(allText(after)).toContain(
      "A new size is pending (16 GB RAM · 28 GB disk)",
    );
    expect(
      collectVnodes(after).find(
        (vnode) => attrsOf(vnode).id === "machine-resize-notice",
      ),
    ).toBeUndefined();
    expect(pressableWithLabel(after, "Restart now")).toBeDefined();
  });

  it("saves a RAM pick and a disk size made one after the other with no redraw in between", async () => {
    const posted: unknown[] = [];
    const h = harness((url, init) => {
      if (url.startsWith("/api/v1/")) {
        posted.push(JSON.parse(String(init?.body)));
        return Promise.resolve(
          jsonResponse({ is_restart_dispatched: false, operation_id: null }),
        );
      }
      return Promise.resolve(jsonResponse(CLOUD));
    });
    const section = machineSizeSection(drawWithSize(h, UNBACKED, CLOUD));
    if (section === undefined) throw new Error("the section was not drawn");

    // Both handlers are the ones of the same drawing, as two changes a script makes in one tick find them.
    const onchange = attrsOf(memorySelect(section)).onchange as (
      event: Event,
    ) => void;
    onchange({ target: { value: "16" } } as unknown as Event);
    typeSize(section, "disk_gb", "56");
    const changed = machineSizeSection(h.draw(UNBACKED, "general"));
    if (changed === undefined) throw new Error("the section was not redrawn");
    press(changed, "Save size");
    await settleDispatch();

    expect(posted).toEqual([{ memory_gb: 16, disk_gb: 56 }]);
  });

  it("saves two typed fields of a docker machine changed with no redraw in between", async () => {
    const docker = { ...RECORDED, is_resizable: true };
    const posted: unknown[] = [];
    const h = harness((url, init) => {
      if (url.startsWith("/api/v1/")) {
        posted.push(JSON.parse(String(init?.body)));
        return Promise.resolve(
          jsonResponse({ is_restart_dispatched: true, operation_id: UNBACKED }),
        );
      }
      return Promise.resolve(jsonResponse(docker));
    });
    const section = machineSizeSection(drawWithSize(h, UNBACKED, docker));
    if (section === undefined) throw new Error("the section was not drawn");

    typeSize(section, "cpu_count", "6");
    typeSize(section, "memory_gb", "16");
    const changed = machineSizeSection(h.draw(UNBACKED, "general"));
    if (changed === undefined) throw new Error("the section was not redrawn");
    press(changed, "Apply and restart");
    await settleDispatch();

    expect(posted).toEqual([{ cpu_count: 6, memory_gb: 16 }]);
  });

  it("gives the size line an id of its own, so the loading line's id is replaced and not only taken away", () => {
    const h = harness();
    const loading = machineSizeSection(drawWithSize(h, UNBACKED, null));
    if (loading === undefined) throw new Error("the section was not drawn");
    const sized = machineSizeSection(drawWithSize(h, UNBACKED, CLOUD));
    if (sized === undefined) throw new Error("the section was not drawn");

    // Mithril redraws the size line into the loading line's element, and an
    // id it only takes away is left on the element as the text "null".
    const firstParagraphId = (section: AnyVnode): unknown =>
      attrsOf(
        collectVnodes(section).find((vnode) => vnode.tag === "p") as AnyVnode,
      ).id;
    expect(firstParagraphId(loading)).toBe("machine-size-loading");
    expect(firstParagraphId(sized)).toBe("machine-size-current");
  });

  it("sends a resize refused for want of a linked account to General's Owner section, asking no bug report", async () => {
    const h = harness((url) =>
      url.startsWith("/api/v1/")
        ? Promise.resolve(
            jsonResponse(
              {
                error: "This workspace is not linked to a signed-in Imbue Cloud account.",
                reason: "NOT_LINKED",
              },
              409,
            ),
          )
        : Promise.resolve(jsonResponse(CLOUD)),
    );
    const section = machineSizeSection(drawWithSize(h, UNBACKED, CLOUD));
    if (section === undefined) throw new Error("the section was not drawn");
    const onchange = attrsOf(memorySelect(section)).onchange as (event: Event) => void;
    onchange({ target: { value: "16" } } as unknown as Event);
    const picked = machineSizeSection(h.draw(UNBACKED, "general"));
    if (picked === undefined) throw new Error("the section was not redrawn");
    press(picked, "Save size");
    await settleDispatch();

    const notice = collectVnodes(h.draw(UNBACKED, "general")).find(
      (vnode) => attrsOf(vnode).id === "machine-resize-error",
    );
    if (notice === undefined) throw new Error("the refusal was not drawn");
    expect((attrsOf(notice).error as { message: string }).message).toBe(
      "Link this workspace to your Imbue Cloud account before resizing its machine.",
    );
    expect(attrsOf(notice).isBugReportOffered).toBe(false);
    const [openAccount] = attrsOf(notice).actions as { label: string; onclick: () => void }[];
    expect(openAccount.label).toBe("Open account settings");
    const openSettings = vi
      .spyOn(getAppContext().shell, "openSettings")
      .mockImplementation(() => undefined);
    openAccount.onclick();
    expect(openSettings.mock.calls).toEqual([
      [{ tab: "workspace", group: "general", settings_workspace: UNBACKED, focus: "owner" }],
    ]);
  });

  it("says the machine is restarting, offers no second restart, and holds the controls", () => {
    const h = harness();
    const pending = {
      ...CLOUD,
      target_memory_gb: 16,
      is_restart_needed_to_apply: true,
    };

    // Dispatched from this page: the connector still reports the machine
    // running with its size pending, which must not offer the restart again.
    drawWithSize(h, UNBACKED, pending);
    const model = h.models.get(UNBACKED);
    if (model === undefined)
      throw new Error("the machine's model was not built");
    model.isRestartDispatched = true;
    const dispatched = machineSizeSection(h.draw(UNBACKED, "general"));
    if (dispatched === undefined) throw new Error("the section was not drawn");
    expect(allText(dispatched)).toContain(
      "The machine is restarting to apply the new size (16 GB RAM · 28 GB disk)",
    );
    expect(allText(dispatched)).not.toContain("A new size is pending");
    expect(pressableWithLabel(dispatched, "Restart now")).toBeUndefined();
    const save = pressableWithLabel(dispatched, "Save size");
    expect(save === undefined ? undefined : attrsOf(save).disabled).toBe(true);

    // Reported by the app (a restart under way from anywhere, or the page reopened mid-restart).
    const reported = machineSizeSection(
      drawWithSize(h, BACKED, { ...pending, is_restart_in_progress: true }),
    );
    if (reported === undefined) throw new Error("the section was not drawn");
    expect(allText(reported)).toContain("The machine is restarting");
    expect(pressableWithLabel(reported, "Restart now")).toBeUndefined();

    // A recovery the app reports with no size pending and nothing dispatched
    // from this page (a stopped machine's start, the recovery card's restart)
    // is not applying a size: the section only waits it out.
    const plain = machineSizeSection(
      drawWithSize(h, BACKED, { ...CLOUD, is_restart_in_progress: true }),
    );
    if (plain === undefined) throw new Error("the section was not drawn");
    expect(allText(plain)).toContain("The machine is starting or restarting");
    expect(allText(plain)).not.toContain("apply the new size");
    expect(allText(plain)).not.toContain("backs up");
    const plainSave = pressableWithLabel(plain, "Save size");
    expect(
      plainSave === undefined ? undefined : attrsOf(plainSave).disabled,
    ).toBe(true);
  });
});
