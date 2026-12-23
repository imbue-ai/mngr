import m from "mithril";
import { describe, expect, it } from "vitest";
import type { AccountConnectorsResult, SentConnectorsRequest } from "../../../models/accountConnectors.testing";
import {
  CONNECTORS_OFF,
  CONNECTORS_ON,
  handAnsweredConnectors,
  platformWithConnectors,
} from "../../../models/accountConnectors.testing";
import {
  ACCOUNT_CONNECTORS_SECTION,
  CLIENT_PERMISSIONS_SECTION,
  PermissionsModel,
} from "../../../models/workspacePermissions";
import {
  answerPaneRead,
  permissionsView,
  presentShownView,
  snapshotShowing,
} from "../../../models/workspacePermissions.testing";
import type { WorkspacePermissionsView } from "../../../machine/views";
import type { AccountConnectorsSetting } from "../../../platform/workspace/accountConnectors";
import type { AnyVnode } from "../../../testing";
import {
  allText,
  attrsOf,
  byId,
  classesOf,
  platformOverJson,
  renderDeep,
  withAttr,
} from "../../../testing";
import {
  CONNECTORS_RESTART_WARNING,
  CONNECTORS_SECTION_LABEL,
  CONNECTORS_SWITCH_LABEL,
  CONNECTORS_UNAVAILABLE_LINE,
} from "./AccountConnectorsPanel";
import { PermissionsTab } from "./PermissionsTab";

const AGENT = "agent-" + "c".repeat(8);
const SWITCH_ID = "connectors-switch";
const UNREACHABLE_SENTENCE =
  "Couldn't reach this workspace's connectors setting. Make sure it's running, then try again.";
const READ: SentConnectorsRequest = { workspaceId: AGENT, method: "GET", body: null };

interface Harness {
  /** Draw the tab at a section, against the same component instance, as choosing it in the rail would. */
  draw: (section: string) => AnyVnode;
  /** What the section asked of the workspace's setting, in order. */
  sent: SentConnectorsRequest[];
  /** Answer the request of the section's that has waited longest. */
  answer: (result: AccountConnectorsResult) => Promise<void>;
  /** Leave the Permissions page for another of Settings' and come back: the tab is removed, and a new one is
   * mounted on the model, which Settings keeps meanwhile. */
  leavePageAndReturn: () => void;
}

/** The Permissions tab of a workspace whose pane shows `view`, with the connectors setting answered by hand. */
async function harness(view: WorkspacePermissionsView = permissionsView()): Promise<Harness> {
  const { client, sent, answer } = handAnsweredConnectors();
  const desktop = platformOverJson((url) =>
    Promise.resolve(answerPaneRead(url, AGENT) ?? { ok: true, status: 200, body: snapshotShowing(view) }),
  );
  const model = new PermissionsModel(AGENT, {
    platform: platformWithConnectors(desktop, client),
    redraw: () => undefined,
    present: presentShownView,
  });
  await model.load();
  let instance = PermissionsTab() as unknown as m.Component;
  const attrsAt = (section: string | null): m.Attributes => ({
    model,
    workspaceName: "alpha",
    requestedSection: section,
    onSelectSection: () => undefined,
    onReviewRequest: () => undefined,
  });
  return {
    draw: (section) =>
      renderDeep(
        (instance.view as unknown as (v: m.Vnode) => m.Children).call(instance, m(instance, attrsAt(section))),
      ) as AnyVnode,
    sent,
    answer,
    leavePageAndReturn: () => {
      (instance.onremove as unknown as (v: m.Vnode) => void).call(instance, m(instance, attrsAt(null)));
      instance = PermissionsTab() as unknown as m.Component;
    },
  };
}

/** The tab open on the section, whose first read was answered with `setting`. */
async function opened(setting: AccountConnectorsSetting): Promise<Harness & { root: AnyVnode }> {
  const built = await harness();
  built.draw(ACCOUNT_CONNECTORS_SECTION);
  await built.answer({ ok: true, status: 200, body: setting });
  return { ...built, root: built.draw(ACCOUNT_CONNECTORS_SECTION) };
}

function panelOf(root: AnyVnode): AnyVnode {
  const panels = withAttr(root, "data-perm-panel");
  expect(panels.map((panel) => attrsOf(panel)["data-perm-panel"])).toEqual([ACCOUNT_CONNECTORS_SECTION]);
  return panels[0];
}

function switchOf(root: AnyVnode): AnyVnode {
  const found = byId(root, SWITCH_ID);
  if (found === undefined) throw new Error(`no #${SWITCH_ID} in the section`);
  return found;
}

describe("the Permissions tab's Cloud connectors section", () => {
  it("asks the workspace nothing until it is opened, then reads the setting once", async () => {
    const { draw, sent, answer } = await harness();

    draw(CLIENT_PERMISSIONS_SECTION);
    expect(sent).toEqual([]);

    const loading = draw(ACCOUNT_CONNECTORS_SECTION);
    expect(sent).toEqual([READ]);
    expect(attrsOf(panelOf(loading))["data-status"]).toBe("loading");
    // Not a switch yet: one drawn off before the answer would read as the answer.
    expect(attrsOf(switchOf(loading)).role).toBe("status");
    expect(attrsOf(switchOf(loading))["aria-label"]).toBe("Reading the connectors setting");
    expect(classesOf(switchOf(loading))).toContain("is-checking");

    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    const ready = draw(ACCOUNT_CONNECTORS_SECTION);
    expect(attrsOf(panelOf(ready))["data-status"]).toBe("ready");
    expect(attrsOf(switchOf(ready))["aria-checked"]).toBe("true");
    expect(attrsOf(switchOf(ready)).disabled).toBe(false);
    // A redraw is no opening.
    expect(sent).toHaveLength(1);
  });

  it("reads the setting again each time it is opened, since the chat changes it too", async () => {
    const { draw, sent, answer } = await opened(CONNECTORS_OFF);

    draw(CLIENT_PERMISSIONS_SECTION);
    const reopened = draw(ACCOUNT_CONNECTORS_SECTION);
    expect(sent).toEqual([READ, READ]);
    // What was last read stands until the workspace answers.
    expect(attrsOf(switchOf(reopened))["aria-checked"]).toBe("false");

    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    expect(attrsOf(switchOf(draw(ACCOUNT_CONNECTORS_SECTION)))["aria-checked"]).toBe("true");
  });

  it("names the switch, says what turning it on does, and when a change applies", async () => {
    const { root } = await opened(CONNECTORS_OFF);

    const panel = panelOf(root);
    expect(allText(panel)).toContain(CONNECTORS_SECTION_LABEL);
    const drawnSwitch = switchOf(root);
    expect(attrsOf(drawnSwitch).role).toBe("switch");
    expect(attrsOf(drawnSwitch)["aria-label"]).toBe(CONNECTORS_SWITCH_LABEL);
    expect(allText(byId(root, String(attrsOf(drawnSwitch)["aria-describedby"])))).toContain(
      "which reach services outside the permissions granted in Studio.",
    );
    expect(allText(byId(root, "connectors-restart-note"))).toBe(
      "A change applies to chats that start or restart from then on.",
    );
  });

  it("says when the setting is available, with nothing to flip, for a workspace that gave none", async () => {
    const { draw, answer } = await harness();
    draw(ACCOUNT_CONNECTORS_SECTION);
    await answer({ ok: false, status: 502, body: { error: "Couldn't reach it.", code: "UNREACHABLE" } });
    const root = draw(ACCOUNT_CONNECTORS_SECTION);

    expect(attrsOf(panelOf(root))["data-status"]).toBe("unavailable");
    expect(allText(byId(root, "connectors-unavailable"))).toBe(CONNECTORS_UNAVAILABLE_LINE);
    const placeholder = switchOf(root);
    expect(attrsOf(placeholder).role).toBe("status");
    expect(attrsOf(placeholder)["aria-label"]).toBe("Connectors setting unavailable");
    expect(attrsOf(placeholder).onclick).toBeUndefined();
    expect(classesOf(placeholder)).toContain("is-unknown");
  });

  it.each([
    [CONNECTORS_OFF, true, "true", CONNECTORS_ON],
    [CONNECTORS_ON, false, "false", CONNECTORS_OFF],
  ] as const)(
    "writes a flip from %o at once as is_enabled %s, holding the switch while the write is out",
    async (before, written, isChecked, after) => {
      const { draw, sent, answer, root } = await opened(before);

      (attrsOf(switchOf(root)).onclick as () => void)();

      expect(sent.at(-1)).toEqual({ workspaceId: AGENT, method: "PUT", body: written });
      const writing = switchOf(draw(ACCOUNT_CONNECTORS_SECTION));
      expect(attrsOf(writing)["aria-checked"]).toBe(isChecked);
      expect(attrsOf(writing)["aria-busy"]).toBe("true");
      expect(attrsOf(writing).disabled).toBe(true);

      await answer({ ok: true, status: 200, body: after });
      const done = switchOf(draw(ACCOUNT_CONNECTORS_SECTION));
      expect(attrsOf(done)["aria-checked"]).toBe(isChecked);
      expect(attrsOf(done)["aria-busy"]).toBeUndefined();
      expect(attrsOf(done).disabled).toBe(false);
    },
  );

  it.each([
    [CONNECTORS_OFF, CONNECTORS_ON],
    [CONNECTORS_ON, CONNECTORS_OFF],
  ] as const)(
    "warns that existing chats must be restarted once a flip from %o took, until the section is left",
    async (before, after) => {
      const { draw, answer, root } = await opened(before);
      // Before any change the section only notes when a change applies.
      expect(byId(root, "connectors-restart-warning")).toBeUndefined();
      expect(byId(root, "connectors-restart-note")).toBeDefined();

      (attrsOf(switchOf(root)).onclick as () => void)();
      expect(byId(draw(ACCOUNT_CONNECTORS_SECTION), "connectors-restart-warning")).toBeUndefined();
      await answer({ ok: true, status: 200, body: after });

      const changed = draw(ACCOUNT_CONNECTORS_SECTION);
      const warning = byId(changed, "connectors-restart-warning");
      expect(allText(warning)).toBe(CONNECTORS_RESTART_WARNING);
      expect(attrsOf(warning as AnyVnode).role).toBe("alert");
      expect(classesOf(warning as AnyVnode)).toContain("--c-warning-surface");
      // The warning stands where the note did.
      expect(byId(changed, "connectors-restart-note")).toBeUndefined();

      draw(CLIENT_PERMISSIONS_SECTION);
      // Opening the section again reads the setting, which leaves the warning away.
      draw(ACCOUNT_CONNECTORS_SECTION);
      await answer({ ok: true, status: 200, body: after });
      const reopened = draw(ACCOUNT_CONNECTORS_SECTION);
      expect(byId(reopened, "connectors-restart-warning")).toBeUndefined();
      expect(byId(reopened, "connectors-restart-note")).toBeDefined();
    },
  );

  it("puts the switch back and shows the reason when its write fails, until the section is left", async () => {
    const { draw, answer, root } = await opened(CONNECTORS_OFF);

    (attrsOf(switchOf(root)).onclick as () => void)();
    expect(attrsOf(switchOf(draw(ACCOUNT_CONNECTORS_SECTION)))["aria-checked"]).toBe("true");
    await answer({
      ok: false,
      status: 502,
      body: { error: UNREACHABLE_SENTENCE, detail: "The app is not running.", code: "UNREACHABLE" },
    });

    const refused = draw(ACCOUNT_CONNECTORS_SECTION);
    expect(attrsOf(switchOf(refused))["aria-checked"]).toBe("false");
    expect(allText(byId(refused, "connectors-write-error"))).toContain(UNREACHABLE_SENTENCE);
    // Nothing changed, so no chat has anything to pick up.
    expect(byId(refused, "connectors-restart-warning")).toBeUndefined();
    expect(attrsOf(panelOf(refused))["data-status"]).toBe("ready");

    draw(CLIENT_PERMISSIONS_SECTION);
    expect(byId(draw(ACCOUNT_CONNECTORS_SECTION), "connectors-write-error")).toBeUndefined();
  });

  it("forgets the last flip when the Permissions page itself is left, and reads the setting on the way back", async () => {
    const { draw, sent, answer, leavePageAndReturn, root } = await opened(CONNECTORS_OFF);
    (attrsOf(switchOf(root)).onclick as () => void)();
    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    (attrsOf(switchOf(draw(ACCOUNT_CONNECTORS_SECTION))).onclick as () => void)();
    await answer({ ok: false, status: 502, body: { error: "Couldn't reach it.", code: "UNREACHABLE" } });
    const flipped = draw(ACCOUNT_CONNECTORS_SECTION);
    expect(byId(flipped, "connectors-restart-warning")).toBeDefined();
    expect(byId(flipped, "connectors-write-error")).toBeDefined();
    const readsBefore = sent.filter((request) => request.method === "GET").length;

    leavePageAndReturn();
    const back = draw(ACCOUNT_CONNECTORS_SECTION);

    expect(sent.filter((request) => request.method === "GET")).toHaveLength(readsBefore + 1);
    expect(attrsOf(switchOf(back))["aria-checked"]).toBe("true");
    expect(byId(back, "connectors-restart-warning")).toBeUndefined();
    expect(byId(back, "connectors-restart-note")).toBeDefined();
    expect(byId(back, "connectors-write-error")).toBeUndefined();
  });

  it.each([
    ["took", { ok: true, status: 200, body: CONNECTORS_ON }, CONNECTORS_ON],
    ["failed", { ok: false, status: 502, body: { error: "Couldn't reach it.", code: "UNREACHABLE" } }, CONNECTORS_OFF],
  ] as const)(
    "says nothing on the way back of a flip that %s after the Permissions page was left",
    async (_outcome, writeAnswer, settingAfter) => {
      const { draw, answer, leavePageAndReturn, root } = await opened(CONNECTORS_OFF);
      (attrsOf(switchOf(root)).onclick as () => void)();

      leavePageAndReturn();
      await answer(writeAnswer);
      draw(ACCOUNT_CONNECTORS_SECTION);
      await answer({ ok: true, status: 200, body: settingAfter });
      const back = draw(ACCOUNT_CONNECTORS_SECTION);

      expect(attrsOf(switchOf(back))["aria-checked"]).toBe(String(settingAfter.is_enabled));
      expect(byId(back, "connectors-restart-warning")).toBeUndefined();
      expect(byId(back, "connectors-restart-note")).toBeDefined();
      expect(byId(back, "connectors-write-error")).toBeUndefined();
    },
  );

  it("stands when the machine behind the connections cannot be reached", async () => {
    const { draw, answer } = await harness(
      permissionsView({ connections: [], available_connections: [], permissions_unavailable: true }),
    );
    draw(ACCOUNT_CONNECTORS_SECTION);
    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    const root = draw(ACCOUNT_CONNECTORS_SECTION);

    expect(attrsOf(switchOf(root))["aria-checked"]).toBe("true");
    expect(byId(root, "ws-perm-unavailable")).toBeUndefined();
  });
});
