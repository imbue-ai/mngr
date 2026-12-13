// The creation page's checklist (models/createChecklist.ts): each item with its mark (a ring while planned, a
// turning ring while active, a tick once done) and its words for the state it is in. The styles, and the opening
// animation that brings the items in one after another, are in style.css (.create-checklist, .create-intro).

import m from "mithril";
import type { ChecklistItem } from "../../../models/createChecklist";

/** What a screen reader says for the tick of an item that is done. */
export const DONE_MARK_LABEL = "Done";

export function createChecklist(items: readonly ChecklistItem[]): m.Children {
  const spoken =
    items.find((item) => item.state === "active") ?? [...items].reverse().find((item) => item.state === "done");
  return m("div", { class: "mt-6 w-[280px]" }, [
    m(
      "ul",
      { id: "creating-checklist", class: "create-checklist flex flex-col gap-2 text-left text-[17px]" },
      items.map((item, index) =>
        m(
          "li",
          {
            key: item.id,
            class: `create-checklist-item create-checklist-item--${item.state} flex items-center gap-3`,
            "data-item": item.id,
            "data-state": item.state,
            "aria-current": item.state === "active" ? "step" : undefined,
            style: `--create-checklist-index: ${index}`,
          },
          [
            // An item's words can be the same planned and done, so the tick is named for a reader who cannot see it.
            m(
              "span",
              item.state === "done"
                ? { class: "create-checklist-mark", role: "img", "aria-label": DONE_MARK_LABEL }
                : { class: "create-checklist-mark", "aria-hidden": "true" },
            ),
            // Keyed by the state, so the words of a new state are a new element, which fades in.
            m("span", [m("span", { key: item.state, class: "create-checklist-text" }, item.text)]),
          ],
        ),
      ),
    ),
    // A screen reader is told the item under way as it changes, and not the whole list each time.
    m("p", { id: "creating-checklist-status", class: "sr-only", role: "status" }, spoken?.text ?? ""),
  ]);
}
