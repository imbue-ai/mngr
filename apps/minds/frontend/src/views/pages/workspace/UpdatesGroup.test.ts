import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  clearAppContextForTests,
  getAppContext,
  registerAppContext,
} from "../../../app-context";
import type { PlatformAdapter } from "../../../platform/adapter";
import { getPlatform } from "../../../platform/current";
import type { UiWorkspaceUpdate } from "../../../platform/feed/messages";
import type { MachineUpdateRow } from "../../../platform/workspace/machineUpdateRow";
import type { GettingCurrent } from "../../../platform/workspace/routes";
import { updateStateDocument } from "../../../platform/workspace/updateState.testing";
import { AutoUpdatePromptModel } from "../../../models/autoUpdatePrompt";
import { MACHINE_RECREATION_TITLE } from "../../../models/updateSurfaces";
import { createEmptyStores } from "../../../models/boot";
import { recoveryRoute } from "../../../models/create";
import { UpdatesStore } from "../../../models/updates";
import { ShellState } from "../../shell/shell-state";
import type { AnyVnode } from "../../../testing";
import {
  allText,
  attrsOf,
  byId,
  classTokensOf,
  classesOf,
  collectVnodes,
  errorMarks,
  forwardedResponse,
  jsonResponse,
  platformOverFetch,
  publishWorkspaceLiveness,
  renderDeep,
  scheduleWindowAtLocalHour,
  settingsOverview,
  settle,
  withMindsNative,
} from "../../../testing";
import { UpdatesGroup } from "./UpdatesGroup";

// Two machines, one without backups: the tab's state must be keyed on which is being drawn.
const UNBACKED = "agent-" + "a".repeat(8);
const BACKED = "agent-" + "b".repeat(8);
/** Where the page lives: Settings, floated over the workspace, on its Updates page. */
const SETTINGS_ROUTE = `/settings?workspace=${BACKED}&tab=workspace&group=updates`;
const NO_BACKUP_QUESTION = "This workspace has no backups.";

const OUT_OF_DATE: UiWorkspaceUpdate = {
  availability: "OUT_OF_DATE",
  current_version: "minds-v0.3.9",
  supported_version: "minds-v0.4.1",
  activity: "IDLE",
};

interface Harness {
  /** Draw the tab for one machine against the same component instance, as a route change would. */
  draw: (agentId: string) => AnyVnode;
  /** Take the tab down, as closing the panel or opening another section does. */
  leave: () => void;
  requests: string[];
  bodies: Record<string, unknown>;
  routeSet: ReturnType<typeof vi.fn>;
  shell: ShellState;
}

interface HarnessOptions {
  respond?: (url: string) => Promise<Response>;
  isAutoUpdateEnabled?: boolean;
  /** The one-time offer's recorded answer, read before the first draw; undefined leaves it unread. */
  promptDecision?: "accepted" | "declined" | null;
  /** Draw before the first updates frame has arrived. */
  isBeforeFirstFrame?: boolean;
  /** How the platform's client gets current; the desktop's own way, when not given. */
  gettingCurrent?: GettingCurrent;
}

/** `platform` as one whose client gets current by `gettingCurrent`, and everything else as it was. */
function gettingCurrentBy(
  platform: PlatformAdapter,
  gettingCurrent: GettingCurrent,
): PlatformAdapter {
  const updates: PlatformAdapter["workspace"]["updates"] = Object.create(
    platform.workspace.updates,
    { gettingCurrent: { value: gettingCurrent } },
  );
  const workspace: PlatformAdapter["workspace"] = Object.create(
    platform.workspace,
    { updates: { value: updates } },
  );
  return Object.create(platform, {
    workspace: { value: workspace },
  }) as PlatformAdapter;
}

async function harness(options: HarnessOptions = {}): Promise<Harness> {
  const respond = options.respond ?? (() => Promise.resolve(jsonResponse({})));
  const requests: string[] = [];
  const bodies: Record<string, unknown> = {};
  const fetchImpl = (url: string, init?: RequestInit): Promise<Response> => {
    requests.push(url);
    if (init?.body !== undefined) bodies[url] = JSON.parse(String(init.body));
    // The prompt reads the window's account's record, so the path alone is matched.
    if (url.split("?")[0] === "/ui/api/settings")
      return Promise.resolve(
        jsonResponse(
          settingsOverview({
            auto_update_prompt_decision: options.promptDecision ?? null,
          }),
        ),
      );
    return respond(url);
  };
  vi.stubGlobal("fetch", fetchImpl);
  const prompt = new AutoUpdatePromptModel(
    platformOverFetch(fetchImpl as typeof fetch),
    () => Promise.resolve(false),
    () => undefined,
  );
  const stores = createEmptyStores();
  if (options.gettingCurrent !== undefined)
    stores.updates = new UpdatesStore(
      (agentId) => stores.workspaces.entryByAnyId(agentId)?.liveness ?? "",
      gettingCurrentBy(
        platformOverFetch(fetchImpl as typeof fetch),
        options.gettingCurrent,
      ),
    );
  const shell = new ShellState(stores, undefined, prompt);
  registerAppContext({ stores: shell.stores, shell });
  if (!(options.isBeforeFirstFrame ?? false))
    applyUpdates(
      shell,
      {
        [UNBACKED]: { ...OUT_OF_DATE, is_backup_configured: false },
        [BACKED]: { ...OUT_OF_DATE, is_backup_configured: true },
      },
      options.isAutoUpdateEnabled ?? false,
    );
  vi.spyOn(m.route, "get").mockReturnValue(SETTINGS_ROUTE);
  const routeSet = vi.spyOn(m.route, "set").mockImplementation(() => undefined);
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);
  if (options.promptDecision !== undefined) {
    await prompt.load();
    requests.length = 0;
  }
  const instance = UpdatesGroup() as unknown as m.Component;
  let drawn: m.Vnode | null = null;
  const draw = (agentId: string): AnyVnode => {
    const vnode = m(instance, {
      agentId,
    } as unknown as m.Attributes) as m.Vnode;
    if (drawn !== null)
      (instance.onbeforeupdate as (v: m.Vnode, old: m.Vnode) => boolean).call(
        instance,
        vnode,
        drawn,
      );
    drawn = vnode;
    return renderDeep(
      (instance.view as unknown as (v: m.Vnode) => m.Children).call(
        instance,
        vnode,
      ),
    ) as AnyVnode;
  };
  const leave = (): void =>
    (instance.onremove as (v: m.Vnode) => void).call(instance, drawn as m.Vnode);
  return {
    draw,
    leave,
    requests,
    bodies,
    routeSet: routeSet as unknown as ReturnType<typeof vi.fn>,
    shell,
  };
}

function applyUpdates(
  shell: ShellState,
  updates: Record<string, UiWorkspaceUpdate>,
  isAutoUpdateEnabled = false,
): void {
  shell.stores.updates.applyUpdatesMessage({
    type: "workspace_updates",
    updates: Object.fromEntries(
      Object.entries(updates).map(([agentId, update]) => [
        agentId,
        {
          is_auto_update_enabled: isAutoUpdateEnabled,
          update_window: "2:00 AM-5:00 AM",
          ...update,
        },
      ]),
    ),
    update_window: "2:00 AM-5:00 AM",
    is_auto_update_enabled: isAutoUpdateEnabled,
  });
}

function republish(
  updates: Record<string, UiWorkspaceUpdate>,
  isAutoUpdateEnabled = false,
): void {
  applyUpdates(getAppContext().shell, updates, isAutoUpdateEnabled);
}

function pressableWithLabel(
  node: unknown,
  label: string,
): AnyVnode | undefined {
  return collectVnodes(node).find(
    (vnode) =>
      typeof attrsOf(vnode).onclick === "function" &&
      allText(vnode.children).trim() === label,
  );
}

/** The labels of the pressable buttons drawn as primary under `node`. */
function primaryLabels(node: unknown): string[] {
  return collectVnodes(node)
    .filter(
      (vnode) =>
        typeof attrsOf(vnode).onclick === "function" &&
        classTokensOf(vnode).includes("bg-surface-inverse"),
    )
    .map((vnode) => allText(vnode.children).trim());
}

function press(node: unknown, label: string): void {
  const pressable = pressableWithLabel(node, label);
  if (pressable === undefined) throw new Error(`no "${label}" to press`);
  if (attrsOf(pressable).disabled === true)
    throw new Error(`"${label}" is disabled`);
  (attrsOf(pressable).onclick as () => void)();
}

/** Press a control by id: the collapsibles' triggers carry a chevron beside their words. */
function pressId(node: unknown, id: string): void {
  (attrsOf(byId(node, id) as AnyVnode).onclick as () => void)();
}

function typeSpecificVersion(node: unknown, value: string): void {
  const field = byId(node, "update-override-input");
  if (field === undefined)
    throw new Error("the specific-version field was not drawn");
  (attrsOf(field).oninput as (event: InputEvent) => void)({
    target: { value },
  } as unknown as InputEvent);
}

function choose(node: unknown, choice: string): void {
  const option = collectVnodes(node).find(
    (vnode) => attrsOf(vnode)["data-auto-update-choice"] === choice,
  );
  const radio = collectVnodes(option).find(
    (vnode) => attrsOf(vnode).type === "radio",
  );
  if (radio === undefined) throw new Error(`no "${choice}" choice`);
  (attrsOf(radio).onchange as () => void)();
}

/** The automatic-update choice drawn as chosen. */
function chosen(node: unknown): unknown {
  const option = collectVnodes(byId(node, "ws-auto-update-choices")).find(
    (vnode) =>
      attrsOf(vnode)["data-auto-update-choice"] !== undefined &&
      collectVnodes(vnode).some(
        (inner) =>
          attrsOf(inner).type === "radio" && attrsOf(inner).checked === true,
      ),
  );
  return option === undefined
    ? undefined
    : attrsOf(option)["data-auto-update-choice"];
}

/** The quiet hours the workspace's picker shows, as [start, end]. */
function quietHoursShown(node: unknown): unknown[] {
  return ["start", "end"].map(
    (side) =>
      attrsOf(byId(node, `update-window-${side}-workspace`) as AnyVnode).value,
  );
}

/** Pick an hour in one of the workspace's quiet-hours selects. */
function pickQuietHour(node: unknown, side: "start" | "end", hour: number): void {
  const select = byId(node, `update-window-${side}-workspace`);
  if (select === undefined) throw new Error("no quiet hours picker");
  (attrsOf(select).onchange as (event: Event) => void)({
    target: { value: String(hour) },
  } as unknown as Event);
}

function statusOf(node: unknown): Record<string, unknown> {
  return attrsOf(byId(node, "update-status") as AnyVnode);
}

/** A press answers over several promise hops: the request, its body parse, the store, the tab's own callback. */
async function settleAll(): Promise<void> {
  for (let index = 0; index < 5; index += 1) await settle();
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  clearAppContextForTests();
});

describe("what the Updates tab says of the machine's software", () => {
  const CURRENT: UiWorkspaceUpdate = {
    availability: "UP_TO_DATE",
    current_version: "minds-v0.4.1",
    supported_version: "minds-v0.4.1",
    activity: "IDLE",
  };
  const ON_0_3_0: MachineUpdateRow = {
    installed_version: "0.3.0",
    activity: "IDLE",
    last_outcome: "UPDATED",
    last_reason: null,
    last_log_tail: "",
  };
  const LOG =
    "Setting up the new version ...\nthe update to 0.3.0 ended as ROLLED_BACK";
  const WENT_BACK: MachineUpdateRow = {
    installed_version: "0.2.0",
    activity: "IDLE",
    last_outcome: "ROLLED_BACK",
    last_reason: "NOT_SERVING_AFTER_INSTALL",
    last_log_tail: LOG,
  };

  /** The ids the tab draws, in the order it draws them. */
  function idsOf(tab: AnyVnode): string[] {
    return collectVnodes(tab)
      .map((vnode) => attrsOf(vnode).id)
      .filter((id): id is string => typeof id === "string");
  }

  it("names the version under the workspace's own, with nothing to press", async () => {
    const { draw } = await harness();
    republish({ [BACKED]: { ...CURRENT, machine: ON_0_3_0 } });

    const tab = draw(BACKED);
    const lines = byId(tab, "ws-machine-software") as AnyVnode;

    expect(allText(lines)).toBe(
      "This workspace's machine software is on version 0.3.0.",
    );
    expect(
      collectVnodes(lines).filter(
        (vnode) => typeof attrsOf(vnode).onclick === "function",
      ),
    ).toEqual([]);
    const ids = idsOf(tab);
    expect(ids.indexOf("ws-update-versions")).toBeGreaterThanOrEqual(0);
    expect(ids.indexOf("ws-machine-software")).toBeGreaterThan(
      ids.indexOf("ws-update-versions"),
    );
  });

  it("says a last update didn't apply, and shows what it printed behind See details", async () => {
    const { draw } = await harness();
    republish({ [BACKED]: { ...CURRENT, machine: WENT_BACK } });

    const closed = draw(BACKED);
    expect(allText(byId(closed, "ws-machine-version"))).toBe(
      "This workspace's machine software is on version 0.2.0.",
    );
    expect(
      allText(byId(closed, "ws-machine-unapplied")).replace(/\s+/g, " "),
    ).toBe("Its last update didn't apply. See details");
    expect(byId(closed, "ws-machine-details-panel")).toBeUndefined();
    // See details is all there is to press: nothing starts an update, and nothing puts the line away.
    const pressable = collectVnodes(byId(closed, "ws-machine-software")).filter(
      (vnode) => typeof attrsOf(vnode).onclick === "function",
    );
    expect(pressable.map((vnode) => attrsOf(vnode).id)).toEqual([
      "ws-machine-details",
    ]);

    pressId(closed, "ws-machine-details");

    expect(allText(byId(draw(BACKED), "ws-machine-details-panel"))).toContain(
      "the update to 0.3.0 ended as ROLLED_BACK",
    );
  });

  it("drops the line, and what was open under it, once a later update of the machine applied", async () => {
    const { draw } = await harness();
    republish({ [BACKED]: { ...CURRENT, machine: WENT_BACK } });
    pressId(draw(BACKED), "ws-machine-details");
    expect(byId(draw(BACKED), "ws-machine-details-panel")).toBeDefined();

    republish({ [BACKED]: { ...CURRENT, machine: ON_0_3_0 } });
    const applied = draw(BACKED);

    expect(allText(byId(applied, "ws-machine-software"))).toBe(
      "This workspace's machine software is on version 0.3.0.",
    );
    expect(byId(applied, "ws-machine-unapplied")).toBeUndefined();
    expect(byId(applied, "ws-machine-details-panel")).toBeUndefined();

    // The details of a later update that did not apply start closed.
    republish({ [BACKED]: { ...CURRENT, machine: WENT_BACK } });
    expect(byId(draw(BACKED), "ws-machine-details-panel")).toBeUndefined();
  });

  it("offers no details for an update that printed nothing", async () => {
    const { draw } = await harness();
    republish({
      [BACKED]: { ...CURRENT, machine: { ...WENT_BACK, last_log_tail: "" } },
    });

    const tab = draw(BACKED);

    expect(allText(byId(tab, "ws-machine-unapplied"))).toBe(
      "Its last update didn't apply.",
    );
    expect(byId(tab, "ws-machine-details")).toBeUndefined();
  });

  it.each([
    ["whose machine was not read", { ...CURRENT }],
    ["whose row names no machine", { ...CURRENT, machine: null }],
  ])("draws nothing for a workspace %s", async (_what, update) => {
    const { draw } = await harness();
    republish({ [BACKED]: update });

    expect(byId(draw(BACKED), "ws-machine-software")).toBeUndefined();
  });

  it("draws nothing on a workspace this build is too old for, where nothing else is offered either", async () => {
    const { draw } = await harness();
    republish({
      [BACKED]: {
        ...CURRENT,
        availability: "UNKNOWN",
        unknown_reason: "NEWER_WORKSPACE",
        machine: ON_0_3_0,
      },
    });

    expect(byId(draw(BACKED), "ws-machine-software")).toBeUndefined();
  });
});

describe("the Updates tab's kernel card", () => {
  it("draws its own restart secondary beside a refusal whose restart of Imbue Studio is the fix", async () => {
    // Restarting the machine would meet the same lapsed login.
    await withMindsNative({}, async () => {
      const { draw } = await harness({
        respond: (url) =>
          Promise.resolve(
            url.endsWith("/kernel-fix")
              ? jsonResponse({ error: "Unauthorized" }, 401)
              : jsonResponse({}),
          ),
      });
      republish({
        [BACKED]: {
          ...OUT_OF_DATE,
          is_backup_configured: true,
          kernel: {
            status: "VULNERABLE",
            running_kernel: "6.12.96+deb13-cloud-arm64",
            fixed_version: "6.12.113-1",
            is_fix_offered: true,
            activity: "IDLE",
            failure: "",
            is_fix_landed: false,
          },
        },
      });
      expect(primaryLabels(byId(draw(BACKED), "ws-kernel-card"))).toEqual(["Restart machine"]);

      press(byId(draw(BACKED), "ws-kernel-card"), "Restart machine");
      press(byId(draw(BACKED), "ws-kernel-card"), "Restart now");
      await settleAll();

      expect(primaryLabels(byId(draw(BACKED), "ws-kernel-card"))).toEqual(["Restart Imbue Studio"]);
    });
  });
});

describe("the Updates tab of a workspace too new for this build", () => {
  function autoUpdateChoices(node: unknown): AnyVnode[] {
    return collectVnodes(node).filter(
      (vnode) => attrsOf(vnode)["data-auto-update-choice"] !== undefined,
    );
  }

  it("offers no automatic updates choice, where any other workspace's tab does", async () => {
    const { draw } = await harness({});
    expect(autoUpdateChoices(draw(BACKED))).not.toHaveLength(0);

    republish({
      [BACKED]: {
        availability: "UNKNOWN",
        unknown_reason: "NEWER_WORKSPACE",
        current_version: "",
        supported_version: "minds-v0.4.1",
        activity: "IDLE",
      },
    });

    const tab = draw(BACKED);
    expect(autoUpdateChoices(tab)).toHaveLength(0);
    expect(allText(tab)).not.toContain("Automatic updates");
  });

  it("offers no release channel, though its row still names the one it followed", async () => {
    const { draw } = await harness({});
    republish({ [BACKED]: { ...OUT_OF_DATE, release_channel: "beta" } });
    expect(byId(draw(BACKED), "ws-release-channel-section")).toBeDefined();

    republish({
      [BACKED]: {
        availability: "UNKNOWN",
        unknown_reason: "NEWER_WORKSPACE",
        current_version: "",
        supported_version: "minds-v0.4.1",
        activity: "IDLE",
        release_channel: "beta",
      },
    });

    expect(byId(draw(BACKED), "ws-release-channel-section")).toBeUndefined();
  });

  it("says to reload the page where that is how this platform's client gets current", async () => {
    const { draw } = await harness({ gettingCurrent: "RELOAD_PAGE" });
    republish({
      [BACKED]: {
        availability: "UNKNOWN",
        unknown_reason: "NEWER_WORKSPACE",
        current_version: "",
        supported_version: "",
        activity: "IDLE",
      },
    });

    expect(allText(byId(draw(BACKED), "update-status-line"))).toBe(
      "This workspace is on a newer version than this copy of Imbue Studio can work with. Reload this page, then try again.",
    );
  });
});

describe("the Updates tab of a workspace nothing has been read of yet", () => {
  it("says it is checking, with no version and nothing to press, until the workspace's row arrives", async () => {
    const { draw, shell } = await harness({ isBeforeFirstFrame: true });

    const unread = draw(BACKED);
    expect(statusOf(unread)["data-situation"]).toBe("checking");
    expect(allText(unread)).toContain("Checking for updates");
    expect(allText(unread)).not.toContain("Version unknown");
    expect(byId(unread, "ws-update-versions")).toBeUndefined();
    expect(pressableWithLabel(unread, "Schedule update")).toBeUndefined();
    expect(pressableWithLabel(unread, "Update now")).toBeUndefined();
    expect(byId(unread, "update-override")).toBeUndefined();

    applyUpdates(shell, { [BACKED]: { ...OUT_OF_DATE, is_backup_configured: true } });
    const read = draw(BACKED);
    expect(statusOf(read)["data-situation"]).toBe("offered");
    expect(pressableWithLabel(read, "Update now")).toBeDefined();
    expect(byId(read, "update-override")).toBeDefined();
  });

  it("says so of the one workspace whose row has not arrived, beside others that have", async () => {
    const { draw } = await harness();

    expect(statusOf(draw("agent-not-read-yet"))["data-situation"]).toBe("checking");
    expect(statusOf(draw(BACKED))["data-situation"]).toBe("offered");
  });
});

describe("the Updates tab's no-backup question", () => {
  it("holds a press on a machine without backups and asks in place of the actions", async () => {
    const { draw, requests } = await harness();

    press(draw(UNBACKED), "Update now");

    const asked = draw(UNBACKED);
    expect(allText(asked)).toContain(NO_BACKUP_QUESTION);
    // A live "Update now" under "Go ahead?" would be a second way to answer.
    expect(pressableWithLabel(asked, "Update now")).toBeUndefined();
    expect(requests).toEqual([]);
  });

  it("is dropped when the workspace stops, so starting it again does not bring it back", async () => {
    const { draw } = await harness();
    publishWorkspaceLiveness(UNBACKED, "RUNNING");
    press(draw(UNBACKED), "Update now");

    publishWorkspaceLiveness(UNBACKED, "STOPPED");
    draw(UNBACKED);
    publishWorkspaceLiveness(UNBACKED, "RUNNING");

    expect(
      pressableWithLabel(draw(UNBACKED), "Go ahead without backups"),
    ).toBeUndefined();
  });

  it("dispatches only once answered, for the machine it asked about, then takes the reader into it", async () => {
    const { draw, requests, routeSet } = await harness();

    press(draw(UNBACKED), "Update now");
    press(draw(UNBACKED), "Go ahead without backups");
    await settleAll();

    expect(requests).toEqual([`/ui/api/updates/${UNBACKED}/now`]);
    expect(routeSet).toHaveBeenCalledWith(`/workspace/${UNBACKED}`, {});
    expect(allText(draw(UNBACKED))).not.toContain(NO_BACKUP_QUESTION);
  });

  it("takes back the press when the question is cancelled", async () => {
    const { draw, requests } = await harness();

    press(draw(UNBACKED), "Update now");
    press(draw(UNBACKED), "Cancel");

    const settled = draw(UNBACKED);
    expect(allText(settled)).not.toContain(NO_BACKUP_QUESTION);
    expect(pressableWithLabel(settled, "Update now")).toBeDefined();
    expect(requests).toEqual([]);
  });

  it("never puts one machine's question in front of another, nor answers it for one", async () => {
    // A route change between machines keeps this instance, so A's question
    // must neither stand over B nor dispatch to it.
    const { draw, requests } = await harness();
    press(draw(UNBACKED), "Update now");

    const other = draw(BACKED);
    expect(allText(other)).not.toContain(NO_BACKUP_QUESTION);
    press(other, "Update now");
    await settleAll();

    expect(requests).toEqual([`/ui/api/updates/${BACKED}/now`]);
    // Unanswered, not discarded: the machine it was raised for still has it.
    expect(allText(draw(UNBACKED))).toContain(NO_BACKUP_QUESTION);
  });
});

describe("the Updates tab's recreation prompt", () => {
  /** A workspace on a current template whose machine the forward left on its gateway. */
  const KEPT_MACHINE: UiWorkspaceUpdate = {
    availability: "NEEDS_RECREATION",
    current_version: "minds-v0.4.1",
    supported_version: "minds-v0.4.1",
    activity: "IDLE",
  };
  const PROMPT = "/migrate-workspace from this workspace";

  it("names the machine's reason and holds the prompt for the new workspace's agent, with no tooltip", async () => {
    const { draw } = await harness();
    republish({ [BACKED]: KEPT_MACHINE });

    const root = draw(BACKED);

    expect(allText(byId(root, "update-status-title")).trim()).toBe(MACHINE_RECREATION_TITLE);
    expect(allText(byId(root, "ws-recreate-prompt-box"))).toContain(
      "Paste this into the chat of the new workspace.",
    );
    const prompt = attrsOf(byId(root, "ws-recreate-prompt") as AnyVnode);
    expect(prompt.value).toBe(PROMPT);
    expect(prompt.readonly).toBe(true);
    expect(attrsOf(byId(root, "ws-update-create-workspace") as AnyVnode)["data-tooltip"]).toBeUndefined();
    expect(primaryLabels(root)).toContain("Copy the prompt");
  });

  it("copies the prompt and reads Copied for 1,200 ms", async () => {
    const written: string[] = [];
    const { draw } = await harness();
    vi.stubGlobal("navigator", {
      clipboard: {
        writeText: (text: string) => {
          written.push(text);
          return Promise.resolve();
        },
      },
    });
    republish({ [BACKED]: KEPT_MACHINE });
    vi.useFakeTimers();
    try {
      press(draw(BACKED), "Copy the prompt");
      await vi.advanceTimersByTimeAsync(0);

      expect(written).toEqual([PROMPT]);
      expect(allText(byId(draw(BACKED), "ws-recreate-copy")).trim()).toBe("Copied");
      await vi.advanceTimersByTimeAsync(1199);
      expect(allText(byId(draw(BACKED), "ws-recreate-copy")).trim()).toBe("Copied");
      await vi.advanceTimersByTimeAsync(1);
      expect(allText(byId(draw(BACKED), "ws-recreate-copy")).trim()).toBe("Copy the prompt");
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ["the clipboard refuses the write", { clipboard: { writeText: () => Promise.reject(new Error("denied")) } }],
    ["the page has no clipboard", {}],
  ])("keeps reading Copy the prompt when %s", async (_reason, navigatorStub) => {
    // The prompt is on screen and selectable, so a refusal costs the confirmation and nothing else.
    const { draw } = await harness();
    vi.stubGlobal("navigator", navigatorStub);
    republish({ [BACKED]: KEPT_MACHINE });
    vi.useFakeTimers();
    try {
      press(draw(BACKED), "Copy the prompt");
      await vi.advanceTimersByTimeAsync(0);
      expect(allText(byId(draw(BACKED), "ws-recreate-copy")).trim()).toBe("Copy the prompt");
      await vi.advanceTimersByTimeAsync(1200);
      expect(allText(byId(draw(BACKED), "ws-recreate-copy")).trim()).toBe("Copy the prompt");
    } finally {
      vi.useRealTimers();
    }
  });

  it("holds the same prompt under a template too old to update in place", async () => {
    const { draw } = await harness();
    republish({ [BACKED]: { ...KEPT_MACHINE, current_version: "minds-v0.3.4" } });

    const root = draw(BACKED);

    expect(allText(byId(root, "update-status-title")).trim()).toBe("Too old to update in place");
    expect(attrsOf(byId(root, "ws-recreate-prompt") as AnyVnode).value).toBe(PROMPT);
  });
});

describe("the Updates tab's presses", () => {
  it("keeps a dispatch's spinner and its refusal on the machine the dispatch was made for", async () => {
    // A dispatch can take minutes, so the reader may switch machines while it is out.
    let answer: ((response: Response) => void) | null = null;
    const { draw, requests, routeSet } = await harness({
      respond: () =>
        new Promise<Response>((resolve) => {
          answer = resolve;
        }),
    });
    press(draw(BACKED), "Update now");
    expect(requests).toEqual([`/ui/api/updates/${BACKED}/now`]);

    const otherButton = pressableWithLabel(draw(UNBACKED), "Update now");
    expect(attrsOf(otherButton as AnyVnode).disabled).toBe(false);

    (answer as unknown as (response: Response) => void)(
      jsonResponse(
        {
          error: "An update is already running in this workspace.",
          code: "ALREADY_RUNNING",
        },
        409,
      ),
    );
    await settleAll();

    expect(allText(draw(UNBACKED))).not.toContain(
      "An update is already running",
    );
    expect(allText(draw(BACKED))).toContain("An update is already running");
    // A refusal keeps the reader on the tab that explains it.
    expect(routeSet).not.toHaveBeenCalled();
  });

  it("says once that a refused Update now needs a sign-in", async () => {
    const refusal =
      "Sign in to an AI account in this workspace, then try again.";
    const { draw } = await harness({
      respond: () =>
        Promise.resolve(
          jsonResponse({ error: refusal, code: "NEEDS_SIGN_IN" }, 409),
        ),
    });
    press(draw(BACKED), "Update now");
    await settleAll();
    // The refusal also lands on the row, as the next updates frame carries it.
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        is_backup_configured: true,
        needs_sign_in: true,
      },
    });

    const text = allText(draw(BACKED));
    expect(text).toContain(refusal);
    expect(text).not.toContain("so its update can't start");
  });

  it("draws what a machine with no AI account asks of the reader as an ask, with none of its markup showing", async () => {
    const { draw } = await harness({});
    republish({
      [BACKED]: { ...OUT_OF_DATE, is_backup_configured: true, needs_sign_in: true },
    });

    const line = byId(draw(BACKED), "update-status-line");

    expect(allText(line).replace(/\s+/g, " ").trim()).toBe(
      "No AI account is signed in to this workspace, so its update can't start. Sign in, then try again.",
    );
    expect(collectVnodes(line).filter((node) => node.tag === "em").map((node) => allText(node))).toEqual([
      "Sign in, then try again.",
    ]);
  });

  it("keeps the machine's own verdict behind See details, with Report a bug for a failure it can't explain", async () => {
    // The reason a wedged machine gives is what tells a technical reader why,
    // so it reaches the tab, folded away.
    const verdict =
      "Error: Unknown fields in agent_types.opencode: ['auto_allow_permissions']";
    const { draw } = await harness({
      respond: () =>
        Promise.resolve(
          jsonResponse(
            {
              error:
                "Couldn't start the update agent in this workspace. Try again. If this persists, report a bug.",
              detail: verdict,
              code: "SPAWN_FAILED",
            },
            502,
          ),
        ),
    });

    press(draw(BACKED), "Update now");
    await settleAll();

    const refused = allText(byId(draw(BACKED), "ws-update-error"));
    expect(refused).toContain(
      "Couldn't start the update agent in this workspace.",
    );
    expect(refused).toContain("See details");
    expect(refused).toContain("Report a bug");
    expect(refused).not.toContain(verdict);
  });

  it("offers a too-old workspace its agent and a new workspace, and no bug report", async () => {
    const { draw, routeSet } = await harness({
      respond: (url) =>
        Promise.resolve(
          url.endsWith("/now")
            ? jsonResponse(
                {
                  error: "This workspace is too old to update itself.",
                  code: "UNSUPPORTED",
                },
                409,
              )
            : jsonResponse({}),
        ),
    });

    press(draw(BACKED), "Update now");
    await settleAll();

    const refused = draw(BACKED);
    const text = allText(byId(refused, "ws-update-error"));
    expect(text).toContain("This workspace is too old to update itself.");
    expect(text).not.toContain("Report a bug");
    // The remedies are the error's buttons, in its row, asking the agent the
    // one main button on the tab: the tab's own Schedule update would be
    // refused the same way.
    expect(text).toMatch(/Ask its agent\s+Create a new workspace/);
    expect(primaryLabels(refused)).toEqual(["Ask its agent"]);
    press(refused, "Create a new workspace");
    expect(routeSet).toHaveBeenCalledWith(
      "/account/local/create",
      undefined,
      undefined,
    );
  });

  it("offers to start a stopped workspace whose schedule found it not running", async () => {
    const { draw, routeSet } = await harness({
      respond: (url) =>
        Promise.resolve(
          url.endsWith("/schedule")
            ? jsonResponse(
                {
                  error:
                    "Couldn't reach this workspace to schedule its update. Make sure it's running, then try again.",
                  detail: "host is stopped",
                  code: "NOT_RUNNING",
                },
                409,
              )
            : jsonResponse({}),
        ),
    });
    press(draw(BACKED), "Schedule update");
    await settleAll();
    expect(pressableWithLabel(byId(draw(BACKED), "ws-update-error"), "Start workspace")).toBeUndefined();

    publishWorkspaceLiveness(BACKED, "STOPPED");
    press(byId(draw(BACKED), "ws-update-error"), "Start workspace");

    expect(routeSet).toHaveBeenLastCalledWith(
      recoveryRoute(BACKED, SETTINGS_ROUTE, "start"),
    );
  });

  it("says Imbue Studio didn't respond to a press that got no answer, without a bug report", async () => {
    const { draw } = await harness({
      respond: () => Promise.reject(new TypeError("Failed to fetch")),
    });

    press(draw(BACKED), "Update now");
    await settleAll();

    const text = allText(byId(draw(BACKED), "ws-update-error"));
    expect(text).toContain("Imbue Studio didn't respond. Try again in a moment.");
    expect(text).not.toContain("Report a bug");
  });

  it("schedules a press past the no-backup question", async () => {
    const { draw, requests } = await harness();

    press(draw(UNBACKED), "Schedule update");
    expect(allText(draw(UNBACKED))).toContain(NO_BACKUP_QUESTION);
    expect(requests).toEqual([]);
    press(draw(UNBACKED), "Go ahead without backups");
    await settleAll();

    expect(requests).toEqual([`/ui/api/updates/${UNBACKED}/schedule`]);
  });

  it("offers to cancel a scheduled machine's run in place of scheduling it again", async () => {
    const { draw, requests } = await harness();
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        is_backup_configured: true,
        is_scheduled: true,
      },
    });

    const tab = draw(BACKED);
    expect(allText(tab)).toContain(
      "Scheduled to update during the next quiet hours (2:00 AM-5:00 AM)",
    );
    expect(pressableWithLabel(tab, "Schedule update")).toBeUndefined();
    press(tab, "Cancel schedule");
    await settleAll();

    expect(requests).toEqual([`/ui/api/updates/${BACKED}/schedule/cancel`]);
  });

  it("sends a sign-in into the workspace, and comes back here to say why one could not open", async () => {
    const { draw, requests, routeSet, shell } = await harness({
      respond: () =>
        Promise.resolve(
          jsonResponse(
            { error: "Couldn't open a chat in this workspace to sign in." },
            502,
          ),
        ),
    });
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        is_backup_configured: true,
        needs_sign_in: true,
      },
    });

    press(draw(BACKED), "Sign in");
    await settleAll();

    expect(requests).toEqual([`/ui/api/updates/${BACKED}/sign-in`]);
    expect(routeSet).toHaveBeenCalledWith(`/workspace/${BACKED}`, {});
    expect(shell.takeUpdatesTabArrival(BACKED)).not.toBeNull();
    expect(allText(draw(BACKED))).toContain(
      "Couldn't open a chat in this workspace to sign in.",
    );
  });
});

describe("the Updates tab's Update now on a stopped workspace", () => {
  it("enters the workspace before its update goes out, and comes back here to explain a refusal", async () => {
    let answer: ((response: Response) => void) | null = null;
    const { draw, routeSet } = await harness({
      respond: () =>
        new Promise<Response>((resolve) => {
          answer = resolve;
        }),
    });
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        is_backup_configured: true,
        dispatch_failure: "Couldn't start this workspace to run the update.",
      },
    });
    publishWorkspaceLiveness(BACKED, "STOPPED");

    press(draw(BACKED), "Try again");

    // Entered while the dispatch is still out: the run's chat tab opens only for a connected client.
    expect(routeSet).toHaveBeenCalledWith(`/workspace/${BACKED}`, {});
    (answer as unknown as (response: Response) => void)(
      jsonResponse(
        {
          error: "Couldn't start this workspace to run the update.",
          detail: "box gone",
          code: "START_FAILED",
        },
        502,
      ),
    );
    await settleAll();

    const refused = allText(byId(draw(BACKED), "ws-update-error"));
    expect(refused).toContain("Couldn't start this workspace to run the update.");
    expect(refused).toContain("See details");
  });
});

describe("the Updates tab's specific-version field", () => {
  it("starts empty, with no prefill, even on a build pinned to a branch", async () => {
    const { draw } = await harness();
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        supported_version: "gabriel/some-branch",
        availability: "UNKNOWN",
      },
    });

    pressId(draw(BACKED), "update-override-trigger");

    expect(
      attrsOf(byId(draw(BACKED), "update-override-input") as AnyVnode).value,
    ).toBe("");
    expect(
      attrsOf(byId(draw(BACKED), "update-override-btn") as AnyVnode).disabled,
    ).toBe(true);
  });

  it("keeps a typed ref on the machine it was typed for", async () => {
    const { draw } = await harness();

    pressId(draw(UNBACKED), "update-override-trigger");
    typeSpecificVersion(draw(UNBACKED), "upstream/some-branch");

    expect(byId(draw(BACKED), "update-override-input")).toBeUndefined();
    expect(
      attrsOf(byId(draw(UNBACKED), "update-override-input") as AnyVnode).value,
    ).toBe("upstream/some-branch");
  });

  it("starts no run over a decision the last one is waiting on", async () => {
    const { draw } = await harness();
    republish({
      [UNBACKED]: {
        ...OUT_OF_DATE,
        verdict: "NEEDS_DECISION",
        is_decision_pending: true,
      },
    });

    pressId(draw(UNBACKED), "update-override-trigger");
    typeSpecificVersion(draw(UNBACKED), "minds-v0.9.1");

    const tab = draw(UNBACKED);
    for (const id of ["update-override-btn", "update-override-schedule-btn"]) {
      expect(attrsOf(byId(tab, id) as AnyVnode).disabled).toBe(true);
    }
  });

  it("schedules the named version, its own Schedule spinning rather than the plain one", async () => {
    const { draw, requests, bodies } = await harness({
      respond: () => new Promise<Response>(() => undefined),
    });

    pressId(draw(BACKED), "update-override-trigger");
    typeSpecificVersion(draw(BACKED), "upstream/some-branch");
    (
      attrsOf(byId(draw(BACKED), "update-override-schedule-btn") as AnyVnode)
        .onclick as () => void
    )();

    const tab = draw(BACKED);
    expect(requests).toEqual([`/ui/api/updates/${BACKED}/schedule`]);
    expect(bodies[`/ui/api/updates/${BACKED}/schedule`]).toEqual({
      target_ref: "upstream/some-branch",
    });
    expect(allText(byId(tab, "update-override-schedule-btn")?.children)).toBe(
      "",
    );
    expect(allText(byId(tab, "ws-update-schedule")?.children)).toBe(
      "Schedule update",
    );
  });
});

describe("the Updates tab after an update that never went out", () => {
  function recordFailureOnBacked(): void {
    republish({
      [UNBACKED]: { ...OUT_OF_DATE, is_backup_configured: false },
      [BACKED]: {
        ...OUT_OF_DATE,
        is_backup_configured: true,
        dispatch_failure: "Couldn't start this workspace to run the update.",
        dispatch_failure_detail: "ERROR: The box behind host-5821 is gone",
      },
    });
  }

  it("shows the machine's recorded reason under its line, on that machine only, with Try again", async () => {
    const { draw } = await harness();
    recordFailureOnBacked();

    const backed = draw(BACKED);
    expect(allText(byId(backed, "update-status-title"))).toBe(
      "Update didn't start",
    );
    expect(allText(backed)).toContain(
      "Couldn't start this workspace to run the update.",
    );
    // The machine's words are folded behind See details, with Report a bug
    // beside them: a workspace that would not start is not explained.
    expect(allText(backed)).not.toContain(
      "ERROR: The box behind host-5821 is gone",
    );
    expect(allText(byId(backed, "ws-update-not-started-details"))).toContain(
      "See details",
    );
    // Under the details, Try again leads the row, with Report a bug beside it.
    expect(allText(byId(backed, "ws-update-not-started"))).toMatch(
      /See details Try again Report a bug$/,
    );
    expect(pressableWithLabel(backed, "Try again")).toBeDefined();
    expect(allText(draw(UNBACKED))).not.toContain(
      "Couldn't start this workspace",
    );
  });

  it("marks the failure once: the heading carries the mark, the sentence under it sits flush", async () => {
    const { draw } = await harness();
    recordFailureOnBacked();

    const block = byId(renderDeep(draw(BACKED)), "update-status");
    const heading = collectVnodes(block).find((vnode) => vnode.tag === "h3");
    expect(allText(heading)).toBe("Update didn't start");
    expect(collectVnodes(heading).filter((vnode) => vnode.tag === "svg")).toHaveLength(1);
    expect(errorMarks(byId(block, "ws-update-not-started"))).toHaveLength(0);
  });

  it("leads a stopped workspace's refused schedule with Start workspace, Try again beside it", async () => {
    // The background check's arm of a stopped workspace is refused NOT_RUNNING
    // and recorded on the row, which the tab shows as an update that didn't start.
    const { draw } = await harness();
    publishWorkspaceLiveness(BACKED, "STOPPED");
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        is_backup_configured: true,
        dispatch_failure:
          "Couldn't reach this workspace to schedule its update. Make sure it's running, then try again.",
        dispatch_failure_detail: "host is stopped",
        dispatch_failure_code: "NOT_RUNNING",
      },
    });

    const row = byId(draw(BACKED), "ws-update-not-started");
    expect(allText(row)).toMatch(/See details Start workspace Try again$/);
    const isPrimary = (label: string): boolean =>
      classTokensOf(pressableWithLabel(row, label) as AnyVnode).includes(
        "bg-surface-inverse",
      );
    expect([isPrimary("Start workspace"), isPrimary("Try again")]).toEqual([true, false]);
  });

  it("leads a too-old workspace's recorded failure with its remedies, offering no Try again", async () => {
    // Trying the update again cannot work on a workspace too old to run it.
    const { draw } = await harness();
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        is_backup_configured: true,
        dispatch_failure: "This workspace is too old to update itself.",
        dispatch_failure_detail: "update-self: no update skill",
        dispatch_failure_code: "UNSUPPORTED",
      },
    });

    const tab = draw(BACKED);
    const row = byId(tab, "ws-update-not-started");
    expect(allText(row)).toMatch(/See details Ask its agent Create a new workspace$/);
    expect(primaryLabels(tab)).toEqual(["Ask its agent"]);
  });

  it("draws a refused press once when the row records the same failure", async () => {
    const tooOld = "This workspace is too old to update itself.";
    const { draw } = await harness({
      respond: (url) =>
        Promise.resolve(
          url.endsWith("/now")
            ? jsonResponse({ error: tooOld, code: "UNSUPPORTED" }, 409)
            : jsonResponse({}),
        ),
    });

    press(draw(BACKED), "Update now");
    await settleAll();
    // The dispatch records its refusal on the row, which the next frame carries.
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        is_backup_configured: true,
        dispatch_failure: tooOld,
        dispatch_failure_code: "UNSUPPORTED",
      },
    });

    const tab = draw(BACKED);
    expect(byId(tab, "ws-update-error")).toBeUndefined();
    expect(primaryLabels(tab)).toEqual(["Ask its agent"]);
  });

  it("holds the recorded reason back while a new press is out", async () => {
    // The press is the newer question; the old answer beside its spinner would read as its reply.
    const { draw } = await harness({
      respond: () => new Promise<Response>(() => undefined),
    });
    recordFailureOnBacked();

    press(draw(BACKED), "Try again");

    expect(allText(draw(BACKED))).not.toContain(
      "Couldn't start this workspace",
    );
  });
});

describe("leaving the Updates tab", () => {
  const LANDED = {
    ...OUT_OF_DATE,
    availability: "UP_TO_DATE",
    current_version: "minds-v0.4.1",
    success_note_version: "minds-v0.4.1",
  } as const;
  const dismissals = (requests: string[]): string[] =>
    requests.filter((url) => url.endsWith("/dismiss"));

  it.each<[string, UiWorkspaceUpdate, string[]]>([
    [
      "didn't start",
      { ...OUT_OF_DATE, dispatch_failure: "Couldn't start this workspace to run the update." },
      ["dismiss"],
    ],
    ["didn't finish", { ...OUT_OF_DATE, verdict: "STUCK" }, ["dismiss"]],
    ["updated, with a note", { ...LANDED, verdict: "UPDATED_WITH_REBUILD_ITEMS" }, ["dismiss", "note/dismiss"]],
    ["updated", { ...LANDED, verdict: "UPDATED" }, ["dismiss", "note/dismiss"]],
    ["already up to date", { ...LANDED, verdict: "ALREADY_CURRENT" }, ["dismiss"]],
  ])("settles a run that %s, read there", async (_, update, dismissed) => {
    const { draw, leave, requests } = await harness();
    republish({ [BACKED]: update });

    draw(BACKED);
    expect(dismissals(requests)).toEqual([]);
    leave();
    await settleAll();

    expect(dismissals(requests)).toEqual(dismissed.map((path) => `/ui/api/updates/${BACKED}/${path}`));
  });

  it.each<[string, UiWorkspaceUpdate]>([
    ["waits on a decision, whose dismissal is a skip", { ...OUT_OF_DATE, is_decision_pending: true }],
    ["is under way", { ...OUT_OF_DATE, activity: "RUNNING", chat_agent_id: "agent-chat" }],
    ["is on offer", OUT_OF_DATE],
  ])("leaves an update that %s", async (_, update) => {
    const { draw, leave, requests } = await harness();
    republish({ [BACKED]: update });

    draw(BACKED);
    leave();
    await settleAll();

    expect(dismissals(requests)).toEqual([]);
  });

  it("leaves a stopped workspace's outcome, which the tab does not show", async () => {
    const { draw, leave, requests } = await harness();
    republish({ [BACKED]: { ...OUT_OF_DATE, verdict: "STUCK" } });
    publishWorkspaceLiveness(BACKED, "STOPPED");

    expect(allText(byId(draw(BACKED), "update-status-title"))).toBe("Workspace stopped");
    leave();
    await settleAll();

    expect(dismissals(requests)).toEqual([]);
  });

  it("settles the machine it moves away from, and only that one", async () => {
    const { draw, requests } = await harness();
    republish({
      [BACKED]: { ...OUT_OF_DATE, verdict: "STUCK" },
      [UNBACKED]: { ...OUT_OF_DATE, verdict: "STUCK" },
    });

    draw(BACKED);
    draw(BACKED);
    expect(dismissals(requests)).toEqual([]);
    draw(UNBACKED);
    await settleAll();

    expect(dismissals(requests)).toEqual([`/ui/api/updates/${BACKED}/dismiss`]);
  });

  it("leaves the outcome a Try again on the way out is replacing", async () => {
    // Update now on a stopped workspace enters it at once, so the tab goes before it redraws.
    const { draw, leave, requests } = await harness({
      respond: () => new Promise<Response>(() => undefined),
    });
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        is_backup_configured: true,
        dispatch_failure: "Couldn't start this workspace to run the update.",
      },
    });
    publishWorkspaceLiveness(BACKED, "STOPPED");

    press(draw(BACKED), "Try again");
    leave();
    await settleAll();

    expect(requests).toEqual([`/ui/api/updates/${BACKED}/now`]);
  });
});

describe("the Updates tab under auto-update", () => {
  const readable = {
    ...OUT_OF_DATE,
    is_backup_configured: true,
    is_workspace_readable: true,
    will_self_arm: true,
  };

  it("offers a schedule auto-update armed a skip, not a cancel, and asks before skipping", async () => {
    const { draw, requests } = await harness({ isAutoUpdateEnabled: true });
    republish(
      {
        [BACKED]: {
          ...readable,
          is_scheduled: true,
          is_schedule_auto_armed: true,
        },
      },
      true,
    );

    const armed = draw(BACKED);
    expect(allText(armed)).toContain(
      "Studio will update this workspace during the next quiet hours",
    );
    expect(allText(armed)).toContain("No action is needed.");
    expect(byId(armed, "ws-update-schedule")).toBeUndefined();
    expect(pressableWithLabel(armed, "Cancel schedule")).toBeUndefined();
    press(armed, "Skip v0.4.1");
    const asking = draw(BACKED);
    expect(pressableWithLabel(asking, "Cancel")).toBeDefined();
    expect(requests).toEqual([]);
    press(asking, "Skip v0.4.1");
    await settleAll();

    expect(requests).toEqual([`/ui/api/updates/${BACKED}/skip`]);
  });

  it("offers an ordinary Cancel schedule for that same schedule once the workspace is set to manual", async () => {
    // Switching to manual leaves the schedule auto-update armed; it is the user's to cancel now.
    const { draw } = await harness({ isAutoUpdateEnabled: true });
    republish(
      {
        [BACKED]: {
          ...readable,
          is_scheduled: true,
          is_schedule_auto_armed: true,
          is_auto_update_enabled: false,
          auto_update_override: { mode: "manual" },
        },
      },
      true,
    );

    const tab = draw(BACKED);
    expect(allText(tab)).toContain(
      "Scheduled to update during the next quiet hours",
    );
    expect(pressableWithLabel(tab, "Cancel schedule")).toBeDefined();
    expect(pressableWithLabel(tab, "Skip v0.4.1")).toBeUndefined();
  });

  it.each([
    ["auto-update has not armed yet", OUT_OF_DATE],
    [
      "only a patch behind",
      {
        ...OUT_OF_DATE,
        availability: "PATCH_AVAILABLE",
        current_version: "minds-v0.4.0",
      },
    ],
    [
      "of unknown version",
      { ...OUT_OF_DATE, availability: "UNKNOWN", current_version: "" },
    ],
    ["whose release was skipped", { ...OUT_OF_DATE, is_update_skipped: true }],
  ] as const)("offers to schedule a machine %s", async (_case, update) => {
    const { draw, requests } = await harness({ isAutoUpdateEnabled: true });
    republish(
      {
        [BACKED]: {
          ...(update as UiWorkspaceUpdate),
          is_backup_configured: true,
          is_workspace_readable: true,
        },
      },
      true,
    );

    press(draw(BACKED), "Schedule update");
    await settleAll();

    expect(requests).toEqual([`/ui/api/updates/${BACKED}/schedule`]);
  });

  it("says Studio will schedule a behind machine it will arm, and still offers the presses", async () => {
    const { draw } = await harness({ isAutoUpdateEnabled: true });
    republish({ [BACKED]: readable }, true);

    const tab = draw(BACKED);
    expect(allText(byId(tab, "update-status-line"))).toBe(
      "v0.4.1 is ready for this workspace. Studio will schedule it for the next quiet hours, or schedule or update it yourself.",
    );
    expect(pressableWithLabel(tab, "Schedule update")).toBeDefined();
  });

  it("does not say Studio will schedule a machine a patch behind that nothing arms", async () => {
    const { draw } = await harness({ isAutoUpdateEnabled: true });
    republish(
      {
        [BACKED]: {
          ...readable,
          availability: "PATCH_AVAILABLE",
          current_version: "minds-v0.4.0",
          will_self_arm: false,
        },
      },
      true,
    );

    expect(allText(byId(draw(BACKED), "update-status-line"))).toBe(
      "v0.4.1 is ready for this workspace. Schedule it for quiet hours, or update now.",
    );
  });

  it("offers no schedule for a machine the user scheduled to the supported version by name", async () => {
    const { draw } = await harness({ isAutoUpdateEnabled: true });
    republish(
      {
        [BACKED]: {
          ...readable,
          is_scheduled: true,
          override_ref: "minds-v0.4.1",
        },
      },
      true,
    );

    const tab = draw(BACKED);
    expect(byId(tab, "ws-update-schedule")).toBeUndefined();
    expect(pressableWithLabel(tab, "Cancel schedule")).toBeDefined();
  });

  it("replaces a schedule for another version with one naming the supported version", async () => {
    const { draw, requests, bodies } = await harness({
      isAutoUpdateEnabled: true,
    });
    republish(
      {
        [BACKED]: {
          ...readable,
          is_scheduled: true,
          override_ref: "upstream/some-branch",
        },
      },
      true,
    );

    const tab = draw(BACKED);
    expect(pressableWithLabel(tab, "Cancel schedule")).toBeDefined();
    press(tab, "Schedule update");
    await settleAll();

    expect(requests).toEqual([`/ui/api/updates/${BACKED}/schedule`]);
    // A bare press keeps the armed version, so this one names the app's.
    expect(bodies[`/ui/api/updates/${BACKED}/schedule`]).toEqual({
      target_ref: "minds-v0.4.1",
    });
  });

  it("lets the user cancel a schedule they armed, which says it is scheduled rather than that nothing is asked", async () => {
    const { draw, requests } = await harness({ isAutoUpdateEnabled: true });
    republish(
      {
        [BACKED]: {
          ...readable,
          is_scheduled: true,
          is_schedule_auto_armed: false,
          override_ref: "upstream/some-branch",
          ...scheduleWindowAtLocalHour(1, 3),
        },
      },
      true,
    );

    const tab = draw(BACKED);
    expect(allText(tab)).toContain(
      "Scheduled to update to upstream/some-branch during the next quiet hours",
    );
    expect(allText(tab)).not.toContain("No action is needed.");
    expect(byId(tab, "ws-update-skip")).toBeUndefined();
    press(tab, "Cancel schedule");
    await settleAll();

    expect(requests).toEqual([`/ui/api/updates/${BACKED}/schedule/cancel`]);
  });
});

describe("the Updates tab's skip question", () => {
  function armBacked(isScheduled: boolean): void {
    republish(
      {
        [BACKED]: {
          ...OUT_OF_DATE,
          is_backup_configured: true,
          is_scheduled: isScheduled,
          is_schedule_auto_armed: isScheduled,
        },
      },
      true,
    );
  }

  it("stays up, held, while the skip is out, and gives way to its answer", async () => {
    let answer: ((response: Response) => void) | null = null;
    const { draw } = await harness({
      isAutoUpdateEnabled: true,
      respond: () =>
        new Promise<Response>((resolve) => {
          answer = resolve;
        }),
    });
    armBacked(true);
    press(draw(BACKED), "Skip v0.4.1");
    press(draw(BACKED), "Skip v0.4.1");
    // The skip cancels the schedule first, so the unscheduled row arrives before its answer.
    armBacked(false);

    const cancel = pressableWithLabel(draw(BACKED), "Cancel");
    expect(attrsOf(cancel as AnyVnode).disabled).toBe(true);

    const refusal =
      "Couldn't reach this workspace to skip its update. Make sure it's running, then try again.";
    (answer as unknown as (response: Response) => void)(
      jsonResponse({ error: refusal, code: "SKIP_UNREACHED" }, 502),
    );
    await settleAll();

    const answered = draw(BACKED);
    expect(pressableWithLabel(answered, "Cancel")).toBeUndefined();
    expect(allText(answered)).toContain(refusal);
  });

  it("is dropped once the schedule it asks about is gone, so it does not come back unasked", async () => {
    const { draw } = await harness({ isAutoUpdateEnabled: true });
    armBacked(true);
    press(draw(BACKED), "Skip v0.4.1");
    expect(pressableWithLabel(draw(BACKED), "Cancel")).toBeDefined();

    armBacked(false);
    draw(BACKED);
    armBacked(true);

    expect(pressableWithLabel(draw(BACKED), "Cancel")).toBeUndefined();
  });

  it("is dropped when the workspace stops, so starting it again does not bring it back", async () => {
    const { draw } = await harness({ isAutoUpdateEnabled: true });
    armBacked(true);
    publishWorkspaceLiveness(BACKED, "RUNNING");
    press(draw(BACKED), "Skip v0.4.1");
    expect(pressableWithLabel(draw(BACKED), "Cancel")).toBeDefined();

    publishWorkspaceLiveness(BACKED, "STOPPED");
    draw(BACKED);
    publishWorkspaceLiveness(BACKED, "RUNNING");

    expect(pressableWithLabel(draw(BACKED), "Cancel")).toBeUndefined();
  });

  it("asks to skip the release when a pending decision is dismissed", async () => {
    // Dismissing a decision lets a fresh run set the kept work aside, so it is a skip.
    const { draw, requests } = await harness();
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        verdict: "NEEDS_DECISION",
        verdict_detail:
          "Your Recipes app edits the chat page this update replaces.",
        is_decision_pending: true,
        chat_agent_id: "agent-update-chat",
      },
    });

    const tab = draw(BACKED);
    expect(allText(byId(tab, "update-status-title"))).toBe(
      "Needs your decision",
    );
    expect(allText(byId(tab, "ws-update-quote"))).toBe(
      "Your Recipes app edits the chat page this update replaces.",
    );
    press(tab, "Dismiss");
    expect(allText(draw(BACKED))).toContain(
      "Imbue Studio won't update this workspace to v0.4.1, and won't remind you",
    );
    expect(requests).toEqual([]);
  });
});

describe("the Updates tab over a run under way", () => {
  it.each([true, false])(
    "drops the schedule's controls, which would not stop the run (auto-update %s)",
    async (isAuto) => {
      const { draw } = await harness({ isAutoUpdateEnabled: isAuto });
      republish(
        {
          [BACKED]: {
            ...OUT_OF_DATE,
            is_backup_configured: true,
            is_scheduled: true,
            activity: "RUNNING",
            chat_agent_id: "agent-chat",
          },
        },
        isAuto,
      );

      const tab = draw(BACKED);
      expect(allText(byId(tab, "update-status-title"))).toBe(
        "Preparing the update",
      );
      expect(byId(tab, "ws-update-skip")).toBeUndefined();
      expect(byId(tab, "ws-update-cancel-schedule")).toBeUndefined();
      expect(pressableWithLabel(tab, "Open chat")).toBeDefined();
    },
  );
});

describe("the Updates tab of a stopped workspace", () => {
  it("says to start it, claims no version state, offers nothing to do, and keeps its automatic-updates setting", async () => {
    const { draw } = await harness();
    publishWorkspaceLiveness(BACKED, "STOPPED");

    const tab = draw(BACKED);
    expect(allText(byId(tab, "update-status-title"))).toBe("Workspace stopped");
    expect(allText(tab)).toContain("Start this workspace to see its updates.");
    expect(byId(tab, "ws-update-versions")).toBeUndefined();
    expect(allText(tab)).not.toContain("v0.3.9");
    expect(byId(tab, "update-override")).toBeUndefined();
    expect(byId(tab, "ws-auto-update-choices")).toBeDefined();
  });

  it("still shows the release channel it follows", async () => {
    const { draw } = await harness();
    republish({ [BACKED]: { ...OUT_OF_DATE, release_channel: "beta" } });
    publishWorkspaceLiveness(BACKED, "STOPPED");

    const tab = draw(BACKED);
    expect(allText(byId(tab, "update-status-title"))).toBe("Workspace stopped");
    expect(attrsOf(byId(tab, "ws-release-channel") as AnyVnode).value).toBe("beta");
  });
});

describe("the Updates tab's status block", () => {
  it("shows the version jump, the line, and the costs for an update on offer", async () => {
    const { draw } = await harness();

    const tab = draw(BACKED);
    expect(allText(byId(tab, "update-status-title"))).toBe("Update available");
    expect(allText(byId(tab, "ws-update-versions"))).toBe("v0.3.9 → v0.4.1");
    expect(allText(byId(tab, "update-status-line"))).toBe(
      "v0.4.1 is ready for this workspace. Schedule it for quiet hours, or update now.",
    );
    expect(allText(byId(tab, "ws-update-costs"))).toContain(
      "which uses tokens",
    );
    expect(byId(tab, "ws-update-security")).toBeUndefined();
  });

  it("keeps a release tag whole in the version jump but lets a dev build's branch truncate", async () => {
    const { draw } = await harness();
    expect(
      classTokensOf(byId(draw(BACKED), "ws-update-versions-supported") as AnyVnode),
    ).toContain("shrink-0");

    republish({
      [BACKED]: { ...OUT_OF_DATE, supported_version: "gabriel/a-very-long-branch-name-for-a-dev-build" },
    });
    const supported = byId(draw(BACKED), "ws-update-versions-supported") as AnyVnode;
    expect(allText(supported)).toBe("gabriel/a-very-long-branch-name-for-a-dev-build");
    expect(classTokensOf(supported)).toContain("truncate");
    expect(classTokensOf(supported)).not.toContain("shrink-0");
  });

  it("cards a release's security fix, folds its details, and makes Update now the main action", async () => {
    const { draw } = await harness();
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        availability: "SECURITY_UPDATE",
        current_version: "minds-v0.4.0",
        is_backup_configured: true,
      },
    });

    const tab = draw(BACKED);
    expect(allText(byId(tab, "ws-update-security"))).toContain(
      "This update includes a critical security fix.",
    );
    expect(allText(tab)).not.toContain("eMudhra");
    const buttons = collectVnodes(tab).filter((vnode) =>
      String(attrsOf(vnode).id ?? "").startsWith("ws-update-"),
    );
    expect(
      buttons
        .map((vnode) => attrsOf(vnode).id)
        .filter((id) => id === "ws-update-now" || id === "ws-update-schedule"),
    ).toEqual(["ws-update-now", "ws-update-schedule"]);
    pressId(tab, "security-fix-details-trigger");
    expect(allText(draw(BACKED))).toContain("eMudhra");
  });

  it("flashes on arrival from another surface, takes the arrival once, and only for the machine it was asked for", async () => {
    const { draw, shell } = await harness({ isAutoUpdateEnabled: true });
    republish(
      {
        [BACKED]: {
          ...OUT_OF_DATE,
          is_scheduled: true,
          is_schedule_auto_armed: true,
        },
      },
      true,
    );
    expect(
      classesOf(byId(draw(BACKED), "update-status") as AnyVnode),
    ).not.toContain("update-status-arrive");

    shell.openUpdatesTab(UNBACKED);
    // Another machine's tab does not take it.
    expect(
      classesOf(byId(draw(BACKED), "update-status") as AnyVnode),
    ).not.toContain("update-status-arrive");
    expect(shell.takeUpdatesTabArrival(UNBACKED)).not.toBeNull();

    shell.openUpdatesTab(BACKED);
    const arrived = draw(BACKED);
    expect(classesOf(byId(arrived, "update-status") as AnyVnode)).toContain(
      "update-status-arrive",
    );
    expect(statusOf(arrived).style).toBe("--flash: var(--c-info)");
    // Taken, so a later opening of the tab does not replay it.
    expect(shell.takeUpdatesTabArrival(BACKED)).toBeNull();
  });

  it("explains a press made elsewhere that failed, which it was opened to explain", async () => {
    const { draw, shell } = await harness();

    shell.openUpdatesTab(BACKED, {
      failure: {
        isOk: false,
        status: 502,
        error: "Couldn't reach this workspace to start the update. Try again in a moment.",
        detail: "ssh: timeout",
        code: "UNREACHABLE",
      },
    });

    const text = allText(byId(draw(BACKED), "ws-update-error"));
    expect(text).toContain(
      "Couldn't reach this workspace to start the update. Try again in a moment.",
    );
    expect(text).toContain("See details");
    expect(text).not.toContain("ssh: timeout");
  });
});

describe("the Updates tab's automatic updates", () => {
  it("pitches the one-time offer while it is unanswered and Studio's switch is off, and either answer answers it", async () => {
    const { draw, requests, bodies } = await harness({ promptDecision: null });

    const tab = draw(BACKED);
    expect(byId(tab, "ws-auto-update-pitch")).toBeDefined();
    expect(byId(tab, "ws-auto-update-choices")).toBeUndefined();
    press(tab, "Not now");
    await settleAll();

    expect(requests).toEqual(["/ui/api/settings/local"]);
    expect(bodies["/ui/api/settings/local"]).toEqual({
      auto_update_prompt_decision: "declined",
    });
    expect(byId(draw(BACKED), "ws-auto-update-pitch")).toBeUndefined();
    expect(byId(draw(BACKED), "ws-auto-update-choices")).toBeDefined();
  });

  it("pitches nothing before the first frame says whether Studio's switch is on", async () => {
    // Turning the switch on in Studio settings records no answer to the offer.
    const { draw, shell } = await harness({
      promptDecision: null,
      isBeforeFirstFrame: true,
    });

    expect(byId(draw(BACKED), "ws-auto-update-pitch")).toBeUndefined();
    applyUpdates(shell, { [BACKED]: OUT_OF_DATE }, true);
    const tab = draw(BACKED);
    expect(byId(tab, "ws-auto-update-pitch")).toBeUndefined();
    expect(byId(tab, "ws-auto-update-choices")).toBeDefined();
  });

  it("shows a workspace's own setting rather than the pitch, though the offer is unanswered", async () => {
    // Studio's switch, turned on and off again in Studio settings, never answers the offer.
    const { draw } = await harness({ promptDecision: null });
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        is_auto_update_enabled: true,
        update_window: "1:00 AM-4:00 AM",
        auto_update_override: {
          mode: "custom_window",
          window_start_hour: 1,
          window_end_hour: 4,
        },
      },
      [UNBACKED]: OUT_OF_DATE,
    });

    const tab = draw(BACKED);
    expect(byId(tab, "ws-auto-update-pitch")).toBeUndefined();
    expect(chosen(tab)).toBe("automatic");
    expect(byId(draw(UNBACKED), "ws-auto-update-pitch")).toBeDefined();
  });

  it("opens Studio's own update settings from Change as a move inside Settings that keeps the workspace's place", async () => {
    const { draw, routeSet } = await harness({ promptDecision: "declined" });

    pressId(draw(BACKED), "ws-auto-update-change");

    // One replaced entry, with the workspace and its Updates entry still named for the way back to the tab.
    expect(routeSet.mock.calls).toEqual([
      [`/settings?workspace=${BACKED}&tab=studio&group=updates&section=updates`, undefined, { replace: true }],
    ]);
  });

  it("shows the three choices once the offer is answered, with Studio's own state", async () => {
    const { draw } = await harness({ promptDecision: "declined" });

    const tab = draw(BACKED);
    expect(allText(byId(tab, "ws-auto-update-choices"))).toContain(
      "Use Studio settings Off No automatic updates; you'll be asked when one is available.",
    );
    expect(chosen(tab)).toBe("studio");
  });

  it.each([
    [
      "automatic",
      { mode: "custom_window", window_start_hour: 2, window_end_hour: 5 },
    ],
    [
      "manual",
      { mode: "manual", window_start_hour: null, window_end_hour: null },
    ],
  ] as const)(
    "writes the %s setting of a workspace on an older template, whose hours beside it start from Studio's quiet hours",
    async (choice, body) => {
      const { draw, bodies } = await harness({ promptDecision: "declined" });

      choose(draw(BACKED), choice);
      await settleAll();

      expect(bodies[`/ui/api/updates/${BACKED}/auto-update`]).toEqual(body);
    },
  );

  it("puts a workspace with its own setting back on Studio's", async () => {
    const { draw, bodies } = await harness({ promptDecision: "declined" });
    republish({
      [BACKED]: {
        ...OUT_OF_DATE,
        is_auto_update_enabled: true,
        update_window: "1:00 AM-4:00 AM",
        auto_update_override: {
          mode: "custom_window",
          window_start_hour: 1,
          window_end_hour: 4,
        },
      },
    });

    const tab = draw(BACKED);
    expect(chosen(tab)).toBe("automatic");
    choose(tab, "studio");
    await settleAll();

    expect(bodies[`/ui/api/updates/${BACKED}/auto-update`]).toEqual({
      mode: null,
      window_start_hour: null,
      window_end_hour: null,
    });
  });

  describe("for a workspace that holds its own update settings", () => {
    const HOLDING = "agent-" + "c".repeat(8);
    const SHELL_OF_HOLDING = `/ui/api/passthrough/workspace/${HOLDING}/system_interface`;
    const SETTINGS_URL = `${SHELL_OF_HOLDING}/api/workspace/update/settings`;
    const ACCOUNT_SETTINGS = {
      channel: "stable",
      feed_base_url: "https://updates.example.com",
      is_auto_update_enabled: false,
      window_start_hour: 2,
      window_end_hour: 5,
    };

    /** The tab of a workspace on `templateRef` that serves its update
     * routes and holds `own` of its own, with every write of its settings
     * kept as the workspace would keep it. */
    async function holding(
      own: Record<string, unknown> = {},
      templateRef = "minds-v0.3.9",
    ) {
      let failingWriteCount = 0;
      /** What the workspace's reads answer, and as of when, while a test has
       * them answer as reads that its writes overtook. */
      let overtaken: {
        settings: Record<string, unknown>;
        asOf: number;
      } | null = null;
      let stored: Record<string, unknown> = {
        ...ACCOUNT_SETTINGS,
        is_auto_update_enabled_here: null,
        window_start_hour_here: null,
        window_end_hour_here: null,
        ...own,
      };
      let asOf = 1_800_000_000;
      /** The workspace's account of its updates. As its dispatcher decides
       * it, the workspace arms its own update where auto-update is on for it. */
      const stateOf = (
        settings: Record<string, unknown>,
        asOfOfAnswer?: number,
      ) => {
        if (asOfOfAnswer === undefined) asOf += 1;
        return updateStateDocument({
          as_of: asOfOfAnswer ?? asOf,
          installed_version: templateRef,
          settings,
          // As the route does: the version the workspace kept is the stable
          // channel's, and is answered for no other.
          ...(settings["channel"] === "stable" ? {} : { channel_version: null }),
          will_self_arm:
            (settings.is_auto_update_enabled_here ??
              settings.is_auto_update_enabled) === true,
        });
      };
      const state = () => stateOf(stored);
      const built = await harness({
        promptDecision: "declined",
        respond: (url) => {
          if (url === `/ui/api/workspaces/${HOLDING}/held-settings`)
            return Promise.resolve(
              jsonResponse({
                ...ACCOUNT_SETTINGS,
                profile_snapshot: { snapshot_format: 1 },
                own_auto_update: null,
                own_window_start_hour: null,
                own_window_end_hour: null,
              }),
            );
          if (!url.startsWith(SHELL_OF_HOLDING))
            return Promise.resolve(jsonResponse({}));
          const route = url.slice(SHELL_OF_HOLDING.length).split("?")[0];
          if (route === "/api/workspace/status")
            return Promise.resolve(
              forwardedResponse({
                schema: 1,
                template_ref: templateRef,
                operations: ["update.read", "update.settings.write"],
              }),
            );
          if (route === "/api/workspace/update/settings") {
            if (failingWriteCount > 0) {
              failingWriteCount -= 1;
              return Promise.resolve(
                forwardedResponse(
                  { detail: "No space left on device", code: "WRITE_FAILED" },
                  500,
                ),
              );
            }
            stored = { ...stored, ...(built.bodies[url] as object) };
            return Promise.resolve(forwardedResponse({ state: state() }));
          }
          return Promise.resolve(
            forwardedResponse(
              overtaken === null
                ? state()
                : stateOf(overtaken.settings, overtaken.asOf),
            ),
          );
        },
      });
      const facts = (byWorkspace: Record<string, { row_state: null }>) =>
        built.shell.stores.updates.applyUpdateFactsMessage({
          type: "workspace_update_facts",
          facts: byWorkspace,
          update_window: "2:00 AM-5:00 AM",
          update_window_start_hour: 2,
          update_window_end_hour: 5,
          is_auto_update_enabled: false,
        });
      facts({ [HOLDING]: { row_state: null } });
      await settleAll();
      return {
        ...built,
        written: () => built.bodies[SETTINGS_URL],
        /** Have the workspace fail the next write of its update settings. */
        failNextWrite: () => {
          failingWriteCount += 1;
        },
        /** Have every read of the workspace's update state answer what it
         * holds now, as of now, whatever is written to it, until the
         * function this returns is called: the answer of a read that began
         * before a write and ended after it. */
        overtakeReads: (): (() => void) => {
          overtaken = { settings: stored, asOf };
          return () => {
            overtaken = null;
          };
        },
        /** Have the workspace hold `channel` by no write of this page's, as
         * after a change made from elsewhere. */
        moveChannel: (channel: string) => {
          stored = { ...stored, channel };
        },
        /** Have the page read the workspace's row again at once, as it does
         * after acting on the workspace. */
        readAgain: () => getPlatform().workspace.readings.refresh(HOLDING),
        // The window's adapter outlives the test: the workspace is let go of.
        letGo: () => facts({}),
      };
    }

    it("writes updating automatically as only the workspace's own answer, leaving its quiet hours as they are", async () => {
      const { draw, written, letGo } = await holding({
        window_start_hour_here: 21,
        window_end_hour_here: 23,
      });
      try {
        expect(allText(byId(draw(HOLDING), "ws-auto-update-choices"))).toContain(
          "Update this workspace automatically",
        );

        choose(draw(HOLDING), "automatic");
        await settleAll();

        expect(written()).toEqual({
          ...ACCOUNT_SETTINGS,
          is_auto_update_enabled_here: true,
        });
        expect(chosen(draw(HOLDING))).toBe("automatic");
        expect(quietHoursShown(draw(HOLDING))).toEqual(["21", "23"]);
      } finally {
        letGo();
      }
    });

    it("writes a workspace updated by hand as its own answer of off, leaving its quiet hours as they are", async () => {
      const { draw, written, letGo } = await holding({
        is_auto_update_enabled_here: true,
        window_start_hour_here: 21,
        window_end_hour_here: 23,
      });
      try {
        choose(draw(HOLDING), "manual");
        await settleAll();

        expect(written()).toEqual({
          ...ACCOUNT_SETTINGS,
          is_auto_update_enabled_here: false,
        });
        expect(quietHoursShown(draw(HOLDING))).toEqual(["21", "23"]);
      } finally {
        letGo();
      }
    });

    it("shows Studio's quiet hours for a workspace with none of its own, though it is updated by hand", async () => {
      const { draw, letGo } = await holding({
        is_auto_update_enabled_here: false,
      });
      try {
        const tab = draw(HOLDING);

        expect(chosen(tab)).toBe("manual");
        expect(allText(byId(tab, "ws-quiet-hours-note"))).toContain(
          "its nightly Caretaker",
        );
        expect(quietHoursShown(tab)).toEqual(["2", "5"]);
        expect(allText(byId(tab, "ws-quiet-hours-source"))).toContain(
          "Studio's quiet hours.",
        );
        expect(byId(tab, "ws-quiet-hours-use-studio")).toBeUndefined();
      } finally {
        letGo();
      }
    });

    it("gives the workspace quiet hours of its own from the picker, writing only its own hours", async () => {
      const { draw, written, letGo } = await holding({
        is_auto_update_enabled_here: false,
      });
      try {
        pickQuietHour(draw(HOLDING), "start", 22);
        await settleAll();

        expect(written()).toEqual({
          ...ACCOUNT_SETTINGS,
          window_start_hour_here: 22,
          window_end_hour_here: 5,
        });
        const tab = draw(HOLDING);
        expect(quietHoursShown(tab)).toEqual(["22", "5"]);
        expect(allText(byId(tab, "ws-quiet-hours-source"))).toBe(
          "This workspace's own quiet hours.",
        );
        // Its auto-update setting is left as it was.
        expect(chosen(tab)).toBe("manual");
      } finally {
        letGo();
      }
    });

    it("puts the workspace back on Studio's quiet hours, clearing only its own hours", async () => {
      const { draw, written, letGo } = await holding({
        is_auto_update_enabled_here: true,
        window_start_hour_here: 21,
        window_end_hour_here: 23,
      });
      try {
        expect(quietHoursShown(draw(HOLDING))).toEqual(["21", "23"]);

        press(draw(HOLDING), "Use Studio's quiet hours");
        await settleAll();

        expect(written()).toEqual({
          ...ACCOUNT_SETTINGS,
          window_start_hour_here: null,
          window_end_hour_here: null,
        });
        const tab = draw(HOLDING);
        expect(quietHoursShown(tab)).toEqual(["2", "5"]);
        expect(byId(tab, "ws-quiet-hours-use-studio")).toBeUndefined();
        expect(chosen(tab)).toBe("automatic");
      } finally {
        letGo();
      }
    });

    it("says that quiet hours could not be saved, shows the hours still in force, and sends them when picked again", async () => {
      const { draw, written, failNextWrite, letGo } = await holding();
      try {
        failNextWrite();
        pickQuietHour(draw(HOLDING), "end", 7);
        await settleAll();

        expect(allText(byId(draw(HOLDING), "ws-quiet-hours-error"))).toContain(
          "Couldn't reach this workspace to change its quiet hours",
        );
        expect(quietHoursShown(draw(HOLDING))).toEqual(["2", "5"]);

        pickQuietHour(draw(HOLDING), "end", 7);
        await settleAll();

        expect(written()).toEqual({
          ...ACCOUNT_SETTINGS,
          window_start_hour_here: 2,
          window_end_hour_here: 7,
        });
        expect(byId(draw(HOLDING), "ws-quiet-hours-error")).toBeUndefined();
        expect(quietHoursShown(draw(HOLDING))).toEqual(["2", "7"]);
      } finally {
        letGo();
      }
    });

    it("says Studio will schedule its update when it is a patch behind, which it arms itself for", async () => {
      const { draw, letGo } = await holding(
        { is_auto_update_enabled: true },
        "minds-v0.4.0",
      );
      try {
        expect(allText(byId(draw(HOLDING), "update-status-line"))).toBe(
          "v0.4.1 is ready for this workspace. Studio will schedule it for the next quiet hours, or schedule or update it yourself.",
        );
      } finally {
        letGo();
      }
    });

    /** The channel the tab's select shows as chosen. */
    function channelShown(node: unknown): unknown {
      return attrsOf(byId(node, "ws-release-channel") as AnyVnode).value;
    }

    function chooseChannel(node: unknown, channel: string): void {
      const select = byId(node, "ws-release-channel");
      if (select === undefined) throw new Error("no release channel select");
      (attrsOf(select).onchange as (event: Event) => void)({
        target: { value: channel },
      } as unknown as Event);
    }

    it("shows the release channel the workspace follows, and moves it to the one chosen with nothing else changed", async () => {
      const { draw, written, letGo } = await holding({
        channel: "beta",
        is_auto_update_enabled_here: true,
        window_start_hour_here: 21,
        window_end_hour_here: 23,
      });
      try {
        expect(channelShown(draw(HOLDING))).toBe("beta");
        expect(
          allText(byId(draw(HOLDING), "ws-release-channel-note")),
        ).toContain("it stays as it is until that channel catches up");

        chooseChannel(draw(HOLDING), "stable");
        await settleAll();

        // What is the workspace's own is left out, so the workspace keeps it.
        expect(written()).toEqual({ ...ACCOUNT_SETTINGS, channel: "stable" });
        expect(channelShown(draw(HOLDING))).toBe("stable");
        expect(
          attrsOf(byId(draw(HOLDING), "update-window-start-workspace") as AnyVnode)
            .value,
        ).toBe("21");
        expect(byId(draw(HOLDING), "ws-release-channel-error")).toBeUndefined();
      } finally {
        letGo();
      }
    });

    it("takes no second choice of channel while a change is out", async () => {
      const { draw, letGo } = await holding({ channel: "beta" });
      const isSelectDisabled = (): unknown =>
        attrsOf(byId(draw(HOLDING), "ws-release-channel") as AnyVnode).disabled;
      try {
        expect(isSelectDisabled()).toBe(false);

        chooseChannel(draw(HOLDING), "stable");

        expect(isSelectDisabled()).toBe(true);

        await settleAll();

        expect(isSelectDisabled()).toBe(false);
      } finally {
        letGo();
      }
    });

    it("shows the channel a change moved the workspace to as soon as the change ends, and sends a choice of the one before it, though every read answers from before the change", async () => {
      const { draw, written, overtakeReads, readAgain, letGo } = await holding({
        channel: "beta",
      });
      try {
        const catchUp = overtakeReads();
        chooseChannel(draw(HOLDING), "stable");
        await settleAll();

        expect(written()).toEqual({ ...ACCOUNT_SETTINGS, channel: "stable" });
        expect(channelShown(draw(HOLDING))).toBe("stable");

        chooseChannel(draw(HOLDING), "beta");
        await settleAll();

        expect(written()).toEqual({ ...ACCOUNT_SETTINGS, channel: "beta" });
        expect(channelShown(draw(HOLDING))).toBe("beta");

        catchUp();
        readAgain();
        await settleAll();

        expect(channelShown(draw(HOLDING))).toBe("beta");
        expect(byId(draw(HOLDING), "ws-release-channel-error")).toBeUndefined();
      } finally {
        letGo();
      }
    });

    it("shows the channel the workspace was moved to from elsewhere, in place of the one chosen here before", async () => {
      const { draw, overtakeReads, moveChannel, readAgain, letGo } =
        await holding({ channel: "beta" });
      try {
        const catchUp = overtakeReads();
        chooseChannel(draw(HOLDING), "stable");
        await settleAll();

        expect(channelShown(draw(HOLDING))).toBe("stable");

        moveChannel("alpha");
        catchUp();
        readAgain();
        await settleAll();

        expect(channelShown(draw(HOLDING))).toBe("alpha");
      } finally {
        letGo();
      }
    });

    it("writes nothing when the channel chosen is the one the workspace is on", async () => {
      const { draw, written, letGo } = await holding({ channel: "beta" });
      try {
        chooseChannel(draw(HOLDING), "beta");
        await settleAll();

        expect(written()).toBeUndefined();
      } finally {
        letGo();
      }
    });

    it("lists a channel this build does not know as the one chosen, beside the ones it offers", async () => {
      const { draw, letGo } = await holding({ channel: "nightly" });
      try {
        const tab = draw(HOLDING);

        expect(channelShown(tab)).toBe("nightly");
        expect(
          collectVnodes(byId(tab, "ws-release-channel"))
            .filter((vnode) => vnode.tag === "option")
            .map((vnode) => attrsOf(vnode).value),
        ).toEqual(["stable", "beta", "alpha", "nightly"]);
      } finally {
        letGo();
      }
    });

    it("says that a change of channel failed, shows the channel the workspace is still on, and sends the choice again when it is made again", async () => {
      const { draw, written, failNextWrite, letGo } = await holding({
        channel: "beta",
      });
      try {
        failNextWrite();
        chooseChannel(draw(HOLDING), "alpha");
        await settleAll();

        expect(
          allText(byId(draw(HOLDING), "ws-release-channel-error")),
        ).toContain("Couldn't reach this workspace to change its release channel");
        expect(channelShown(draw(HOLDING))).toBe("beta");

        chooseChannel(draw(HOLDING), "alpha");
        await settleAll();

        expect(written()).toEqual({ ...ACCOUNT_SETTINGS, channel: "alpha" });
        expect(byId(draw(HOLDING), "ws-release-channel-error")).toBeUndefined();
        expect(channelShown(draw(HOLDING))).toBe("alpha");
      } finally {
        letGo();
      }
    });

    it("clears only the workspace's own auto-update answer for Use Studio settings", async () => {
      const { draw, written, letGo } = await holding({
        is_auto_update_enabled_here: true,
        window_start_hour_here: 21,
        window_end_hour_here: 23,
      });
      try {
        choose(draw(HOLDING), "studio");
        await settleAll();

        expect(written()).toEqual({
          ...ACCOUNT_SETTINGS,
          is_auto_update_enabled_here: null,
        });
        expect(quietHoursShown(draw(HOLDING))).toEqual(["21", "23"]);
      } finally {
        letGo();
      }
    });
  });

  it("offers no release channel or quiet hours for a workspace that holds no update settings", async () => {
    const { draw } = await harness({ promptDecision: "declined" });

    const tab = draw(BACKED);

    expect(byId(tab, "ws-auto-update-choices")).toBeDefined();
    expect(byId(tab, "ws-release-channel-section")).toBeUndefined();
    expect(byId(tab, "ws-quiet-hours-section")).toBeUndefined();
  });

  it("leaves a press that is still out pending when the setting is changed meanwhile", async () => {
    const { draw, requests } = await harness({
      promptDecision: "declined",
      respond: (url) =>
        url.endsWith("/schedule")
          ? new Promise<Response>(() => undefined)
          : Promise.resolve(jsonResponse({})),
    });
    press(draw(BACKED), "Schedule update");

    choose(draw(BACKED), "manual");
    await settleAll();

    expect(requests).toEqual([
      `/ui/api/updates/${BACKED}/schedule`,
      `/ui/api/updates/${BACKED}/auto-update`,
    ]);
    const tab = draw(BACKED);
    expect(attrsOf(byId(tab, "ws-update-now") as AnyVnode).disabled).toBe(true);
    // Its button still spins: a spinner in place of its words.
    expect(allText(byId(tab, "ws-update-schedule")?.children)).toBe("");
  });

  it("says a refused write beside the choices, leaving the update's own status as it was", async () => {
    const { draw } = await harness({
      promptDecision: "declined",
      respond: (url) =>
        Promise.resolve(
          url.endsWith("/auto-update")
            ? jsonResponse({ error: "Invalid auto-update setting" }, 400)
            : jsonResponse({}),
        ),
    });
    republish({
      [BACKED]: { ...OUT_OF_DATE, is_backup_configured: true, needs_sign_in: true },
    });
    const signInLine = allText(byId(draw(BACKED), "update-status-line"));

    choose(draw(BACKED), "manual");
    await settleAll();

    const tab = draw(BACKED);
    const refused = allText(byId(tab, "ws-auto-update-error"));
    expect(refused).toContain(
      "Couldn't save this workspace's automatic updates. Try again. If this persists, report a bug.",
    );
    expect(refused).not.toContain("Invalid auto-update setting");
    expect(byId(tab, "ws-update-error")).toBeUndefined();
    expect(allText(byId(tab, "update-status-line"))).toBe(signInLine);
  });

  it("sends a failed automatic-updates choice again from its Try again", async () => {
    let isDiskFull = true;
    const { draw, requests, bodies } = await harness({
      promptDecision: "declined",
      respond: (url) =>
        Promise.resolve(
          url.endsWith("/auto-update") && isDiskFull
            ? jsonResponse({ error: "No space left on device" }, 500)
            : jsonResponse({}),
        ),
    });
    choose(draw(BACKED), "manual");
    await settleAll();
    requests.length = 0;

    isDiskFull = false;
    press(byId(draw(BACKED), "ws-auto-update-error"), "Try again");
    await settleAll();

    expect(requests).toEqual([`/ui/api/updates/${BACKED}/auto-update`]);
    expect(bodies[`/ui/api/updates/${BACKED}/auto-update`]).toEqual({
      mode: "manual",
      window_start_hour: null,
      window_end_hour: null,
    });
    expect(byId(draw(BACKED), "ws-auto-update-error")).toBeUndefined();
  });
});
