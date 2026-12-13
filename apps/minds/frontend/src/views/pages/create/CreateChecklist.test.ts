import { describe, expect, it } from "vitest";
import { CREATE_CHECKLIST } from "../../../models/createChecklist";
import type { ChecklistItem, ChecklistItemState } from "../../../models/createChecklist";
import { allText, attrsOf, byId, classTokensOf, collectVnodes, required, withAttr } from "../../../testing";
import { DONE_MARK_LABEL, createChecklist } from "./CreateChecklist";

/** The checklist's items in `states`, one for each in the list's order. */
function itemsIn(states: readonly ChecklistItemState[]): ChecklistItem[] {
  return CREATE_CHECKLIST.map((entry, index) => ({
    id: entry.id,
    state: states[index],
    text: entry[states[index]],
  }));
}

function spokenFor(states: readonly ChecklistItemState[]): string {
  return allText(required(byId(createChecklist(itemsIn(states)), "creating-checklist-status")));
}

describe("the creating page's checklist", () => {
  it("draws each item with its state and its words, and marks only the one under way as the current step", () => {
    const drawn = createChecklist(itemsIn(["done", "active", "planned", "planned"]));

    expect(
      withAttr(drawn, "data-item").map((item) => [
        attrsOf(item)["data-item"],
        attrsOf(item)["data-state"],
        attrsOf(item)["aria-current"],
        allText(item),
      ]),
    ).toEqual([
      ["keys", "done", undefined, "Created your keys"],
      ["workspace", "active", "step", "Starting your workspace"],
      ["encryption", "planned", undefined, "Set up encryption"],
      ["connection", "planned", undefined, "Connect"],
    ]);
  });

  it("names the tick of an item that is done for a screen reader, and hides the marks of the others from it", () => {
    const drawn = createChecklist(itemsIn(["done", "active", "planned", "planned"]));

    expect(
      collectVnodes(drawn)
        .filter((vnode) => classTokensOf(vnode).includes("create-checklist-mark"))
        .map((mark) => [attrsOf(mark).role, attrsOf(mark)["aria-label"], attrsOf(mark)["aria-hidden"]]),
    ).toEqual([
      ["img", DONE_MARK_LABEL, undefined],
      [undefined, undefined, "true"],
      [undefined, undefined, "true"],
      [undefined, undefined, "true"],
    ]);
  });

  it("tells a screen reader the item under way, the last one done once none is, and nothing before the first", () => {
    const status = required(
      byId(createChecklist(itemsIn(["done", "active", "planned", "planned"])), "creating-checklist-status"),
    );
    expect(attrsOf(status).role).toBe("status");

    expect(spokenFor(["done", "active", "planned", "planned"])).toBe("Starting your workspace");
    expect(spokenFor(["done", "done", "done", "done"])).toBe("Connected");
    expect(spokenFor(["planned", "planned", "planned", "planned"])).toBe("");
  });
});
