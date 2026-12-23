import m from "mithril";
import { joinClasses } from "./attrs";

export interface TabStripTab {
  id: string;
  label: string;
  /** Things waiting on this tab: shown as an orange count, and the label turns orange with it. */
  count?: number;
}

interface TabStripAttrs extends m.Attributes {
  tabs: readonly TabStripTab[];
  selected: string;
  onSelect: (id: string) => void;
  /** The strip's accessible name. */
  label: string;
}

// The design system's buttons, side by side: 34px with the control's 12px
// corners and the control face, the chosen one filled in the tab-chosen color
// (Courage in light mode, Clarity in dark) and the rest plain until hovered.
// A count is the design system's warning badge: a tinted fill with no edge.
const TAB_CLASS =
  "inline-flex h-[34px] cursor-pointer items-center justify-center gap-1.5 whitespace-nowrap rounded-control px-3.5 " +
  "type-control transition-colors border-0 " +
  "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent";
// One background utility per state: two on the same element tie-break by the
// stylesheet's order, not the class list's.
const CHOSEN_CLASS = "bg-tab-chosen text-on-tab-chosen";
const IDLE_CLASS = "bg-transparent text-primary hover:bg-fill-hover";
const COUNT_CLASS =
  "inline-flex h-[18px] min-w-[18px] items-center justify-center rounded-md px-1 font-sans text-xs leading-4";
const COUNT_IDLE_CLASS = "bg-[var(--c-warning-surface)] text-warning";
// On the filled tab the count takes the tab's own label color over a light tint of it.
const COUNT_CHOSEN_CLASS = "bg-[color-mix(in_srgb,var(--c-on-tab-chosen)_18%,transparent)] text-on-tab-chosen";

/**
 * The home page's tabs (specs/home-screen-redesign, 4.3), centered on the page
 * column; a tab with things waiting carries their count, and its label turns
 * the warning color until it is chosen.
 */
export function TabStrip(): m.Component<TabStripAttrs> {
  return {
    view(vnode) {
      const { tabs, selected, onSelect, label } = vnode.attrs;
      return m(
        "div",
        { class: "flex justify-center" },
        m(
          "div",
          { role: "tablist", "aria-label": label, class: "flex items-center gap-1.5" },
          tabs.map((tab) => {
            const isSelected = tab.id === selected;
            const count = tab.count ?? 0;
            const isWaiting = count > 0;
            return m(
              "button",
              {
                type: "button",
                role: "tab",
                "aria-selected": isSelected ? "true" : "false",
                "data-home-tab": tab.id,
                onclick: () => onSelect(tab.id),
                class: joinClasses(TAB_CLASS, isSelected ? CHOSEN_CLASS : IDLE_CLASS),
              },
              [
                m("span", { class: isWaiting && !isSelected ? "text-warning" : "" }, tab.label),
                isWaiting
                  ? m(
                      "span",
                      {
                        "data-tab-count": String(count),
                        class: joinClasses(COUNT_CLASS, isSelected ? COUNT_CHOSEN_CLASS : COUNT_IDLE_CLASS),
                      },
                      String(count),
                    )
                  : null,
              ],
            );
          }),
        ),
      );
    },
  };
}
