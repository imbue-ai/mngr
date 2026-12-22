// A card's head: a title row, and on a phone, for a card with tabs, a band of
// them under it. One head, so the cards that wear it read as one family when
// you go from one to another.

import m from "mithril";
import { Icon16 } from "./Icon";
import type { IconName } from "./icons";

/** The card's icon and name in the label style, on a 56px row across the card over a hairline. 56px centers the
 * row on the line the card's close control sits on (12px in from the top, 32px tall). On a phone the icon starts
 * 16px in, over the first tab's. `trailing` sits at the row's end, clear of the close control, which on a phone
 * carries its word and so needs more room. */
export function cardTitleRow(icon: IconName, label: string, isPhone: boolean, trailing: m.Children = null): m.Children {
  const sideClass =
    trailing === null ? (isPhone ? "px-4" : "px-3") : "justify-between " + (isPhone ? "pl-4 pr-24" : "pl-3 pr-12");
  return m("div", { class: "flex h-[56px] shrink-0 items-center border-b border-subtle " + sideClass }, [
    m("h1", { class: "flex items-center gap-1.5 type-label text-primary" }, [m(Icon16, { name: icon, size: "sm" }), label]),
    trailing,
  ]);
}

/** A phone card's band of tabs under its title row, over a hairline. It wraps on a phone too narrow for its tabs
 * in a row, since its tabs keep their width. */
export const PHONE_TAB_BAND_CLASS = "flex flex-wrap shrink-0 items-center gap-1 border-b border-subtle px-1 py-2";

/** A tab in a phone card's tab band: 36px tall to tap, in body text, the chosen one semibold on a light fill. */
export function phoneTabClass(isSelected: boolean): string {
  return (
    "inline-flex h-9 shrink-0 items-center gap-1.5 cursor-pointer rounded-md border-0 px-3 type-body " +
    (isSelected ? "bg-fill-subtle text-primary font-semibold" : "bg-transparent text-secondary active:bg-fill-subtle")
  );
}

/** A tab's label over an invisible semibold copy of itself in one grid cell, so the tab is always as wide as it
 * is when chosen, and choosing one moves nothing beside it. */
export function steadyTabLabel(label: string): m.Children {
  return m("span", { class: "grid justify-items-start" }, [
    m("span", { class: "[grid-area:1/1]" }, label),
    m("span", { class: "invisible font-semibold [grid-area:1/1]", "aria-hidden": "true" }, label),
  ]);
}
