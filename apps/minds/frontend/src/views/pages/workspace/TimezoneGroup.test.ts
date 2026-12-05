import m from "mithril";
import { afterEach, describe, expect, it } from "vitest";
import {
  clearAppContextForTests,
  registerAppContext,
} from "../../../app-context";
import { createEmptyStores } from "../../../models/boot";
import type { WorkspaceTimezoneData } from "../../../models/workspaceTimezone";
import type { AnyVnode } from "../../../testing";
import {
  allText,
  attrsOf,
  byId,
  collectVnodes,
  renderDeep,
  settle,
  timezoneData,
  timezoneStoreAnswering,
} from "../../../testing";
import { ShellState } from "../../shell/shell-state";
import type { TimezoneGroupAttrs } from "./TimezoneGroup";
import { TimezoneGroup } from "./TimezoneGroup";

const AGENT = "agent-" + "5".repeat(8);

afterEach(() => {
  clearAppContextForTests();
});

interface Harness {
  draw: () => AnyVnode;
  patchBodies: unknown[];
}

/** The group for one machine whose reads answer `answer`, drawn against one component instance. */
async function harness(answer: WorkspaceTimezoneData): Promise<Harness> {
  const stores = createEmptyStores();
  const patchBodies: unknown[] = [];
  stores.timezones = timezoneStoreAnswering(answer, {
    onRequest: (_url, init) => {
      if (init?.method === "PATCH")
        patchBodies.push(JSON.parse(String(init.body)) as unknown);
    },
  });
  registerAppContext({ stores, shell: new ShellState(stores) });
  // One instance across draws, as on screen: it holds the picked zone.
  const instance = TimezoneGroup();
  const vnode = { attrs: { agentId: AGENT } } as m.Vnode<TimezoneGroupAttrs>;
  const draw = (): AnyVnode =>
    renderDeep(instance.view.call(instance, vnode)) as AnyVnode;
  // The first draw starts the read; the drawn tree is taken once it has answered.
  draw();
  await settle();
  return { draw, patchBodies };
}

function press(tree: AnyVnode, id: string): void {
  const button = byId(tree, id);
  if (button === undefined) throw new Error(`no #${id}`);
  if (attrsOf(button).disabled === true) throw new Error(`#${id} is disabled`);
  (attrsOf(button).onclick as () => void)();
}

describe("the Timezone group", () => {
  it("offers to switch an inherited zone that differs from this computer's, and to keep it", async () => {
    const { draw, patchBodies } = await harness(timezoneData());
    const tree = draw();

    expect(allText(byId(tree, "timezone-offer"))).toContain(
      "This computer is on Eastern Time — New York, Toronto, but the workspace runs on Pacific Time — Los Angeles, Seattle.",
    );
    expect(allText(byId(tree, "timezone-switch-btn"))).toContain(
      "Switch to Eastern Time — New York, Toronto",
    );
    press(tree, "timezone-switch-btn");
    press(tree, "timezone-keep-btn");
    await settle();

    // Switching follows this computer; keeping makes the current zone the user's own choice.
    expect(patchBodies).toEqual([
      { timezone: null },
      { timezone: "America/Los_Angeles" },
    ]);
  });

  it("offers nothing for a zone the user chose, but says this computer differs and lets it follow again", async () => {
    const { draw, patchBodies } = await harness(
      timezoneData({ is_chosen_by_user: true, is_switch_offered: false }),
    );
    const tree = draw();

    expect(byId(tree, "timezone-offer")).toBeUndefined();
    expect(allText(byId(tree, "timezone-source"))).toContain(
      "You chose this timezone",
    );
    expect(allText(byId(tree, "timezone-differs-note"))).toContain(
      "Eastern Time — New York, Toronto",
    );
    press(tree, "timezone-follow-btn");
    await settle();

    expect(patchBodies).toEqual([{ timezone: null }]);
  });

  it("saves a zone picked from the list as the user's choice, and only once one is picked", async () => {
    const { draw, patchBodies } = await harness(
      timezoneData({
        is_different_from_computer: false,
        is_switch_offered: false,
      }),
    );
    const before = draw();
    expect(
      attrsOf(byId(before, "timezone-save-btn") as AnyVnode).disabled,
    ).toBe(true);
    const select = collectVnodes(before).find(
      (vnode) => vnode.tag === "select",
    ) as AnyVnode;
    (attrsOf(select).onchange as (event: Event) => void)({
      target: { value: "Etc/UTC" },
    } as unknown as Event);

    press(draw(), "timezone-save-btn");
    await settle();

    expect(patchBodies).toEqual([{ timezone: "Etc/UTC" }]);
  });

  it("lists each zone by its name and shows a workspace on another name for the same clock as that zone", async () => {
    const { draw } = await harness(
      timezoneData({
        timezone: "America/Tijuana",
        is_chosen_by_user: true,
        is_switch_offered: false,
      }),
    );
    const tree = draw();
    const options = collectVnodes(tree).filter(
      (vnode) => vnode.tag === "option",
    );

    expect(options.map(allText)).toEqual([
      "(UTC-08:00) Pacific Time — Los Angeles, Seattle",
      "(UTC-05:00) Eastern Time — New York, Toronto",
      "(UTC+00:00) UTC",
    ]);
    const selected = options.find(
      (vnode) => attrsOf(vnode).selected === true,
    ) as AnyVnode;
    expect(attrsOf(selected).value).toBe("America/Los_Angeles");
    expect(attrsOf(byId(tree, "timezone-save-btn") as AnyVnode).disabled).toBe(
      true,
    );
  });

  it("drops a pick left unsaved in the list once another control changes the zone", async () => {
    const { draw } = await harness(timezoneData());
    const select = collectVnodes(draw()).find(
      (vnode) => vnode.tag === "select",
    ) as AnyVnode;
    (attrsOf(select).onchange as (event: Event) => void)({
      target: { value: "UTC" },
    } as unknown as Event);

    press(draw(), "timezone-switch-btn");
    await settle();

    const after = draw();
    expect(attrsOf(byId(after, "timezone-save-btn") as AnyVnode).disabled).toBe(
      true,
    );
    const selected = collectVnodes(after).find(
      (vnode) => vnode.tag === "option" && attrsOf(vnode).selected === true,
    ) as AnyVnode;
    expect(attrsOf(selected).value).toBe("America/Los_Angeles");
  });

  it("reads the workspace once when arriving at the group already started a read", async () => {
    const stores = createEmptyStores();
    const readUrls: string[] = [];
    stores.timezones = timezoneStoreAnswering(timezoneData(), {
      onRequest: (url) => readUrls.push(url),
    });
    registerAppContext({ stores, shell: new ShellState(stores) });
    stores.timezones.refreshIfStale(AGENT);
    const instance = TimezoneGroup();
    const vnode = { attrs: { agentId: AGENT } } as m.Vnode<TimezoneGroupAttrs>;

    renderDeep(instance.view.call(instance, vnode));
    await settle();

    expect(readUrls).toHaveLength(1);
    expect(stores.timezones.dataFor(AGENT)).not.toBeNull();
  });

  it("says the zone can be changed once the workspace runs, when it could not be read", async () => {
    const { draw } = await harness(
      timezoneData({
        is_available: false,
        timezone: "",
        is_switch_offered: false,
      }),
    );
    const tree = draw();

    expect(allText(byId(tree, "timezone-unavailable"))).toContain(
      "while the workspace is running",
    );
    expect(byId(tree, "timezone-select")).toBeUndefined();
  });
});
