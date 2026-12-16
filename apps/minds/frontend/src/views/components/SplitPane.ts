// The two-column pane: a list of sections on the left, the selected section's
// panel on the right, each column scrolling on its own so the list stays in
// view however far down the panel you read. Settings draws its three tabs in
// it.
//
// A phone has no room for two columns, so there the pane is one: the list
// folds into a line naming the section shown, which opens it in place, over
// the panel, which scrolls under it.
//
// The pane deliberately does NOT scroll as a whole -- one scroller around both
// columns takes the nav down with the panel, which is the bug this exists to
// prevent. It expects to sit in a height-bounded flex column (Settings'
// card), which is what makes
// `flex-1 min-h-0` resolve to a real height and the columns' overflow bite.
//
// A plain function rather than an m.Component, matching serviceMark and the
// other class builders here: there is no state or lifecycle to earn one, and a
// function inlines the caller's nav in real child position -- passed through a
// component's attrs it would sit outside the vnode tree that tests and
// `vnode.children` walks can see.
//
// Ported from the four hand-rolled copies of this layout (and, before them, the
// legacy WorkspaceShareSection / WorkspaceSettingsSections panel_scroll
// classes).

import m from "mithril";
import { Collapsible } from "./Collapsible";

// One nav width everywhere: both cards this lands in are 880px wide, so a
// second width would only make the same layout read as two different ones.
const NAV_CLASS = "shrink-0 w-52 overflow-y-auto min-h-0 p-1.5 -m-1.5";

// The content column's scrollbar sits out at the card's px-6 edge: the negative
// margins cancel the card padding, the padding restores the inset. Both cards
// pad px-6, so the one recipe lands correctly in either.
const CONTENT_CLASS =
  "flex-1 min-w-0 overflow-y-auto min-h-0 pt-1.5 pb-1.5 pl-1.5 pr-6 -mt-1.5 -mb-1.5 -ml-1.5 -mr-6";

const NAV_ENTRY_CLASS =
  "flex w-full items-center gap-2 rounded-md px-2 py-1 text-left type-body cursor-pointer " +
  "transition-colors text-primary hover:bg-fill-hover";
const NAV_ENTRY_SELECTED_CLASS = NAV_ENTRY_CLASS + " bg-fill-hover font-semibold";

/** One entry in a pane's left nav. The selected one fills and bolds, so the
 * list reads as the tabs it is rather than as links. */
export function navEntryClass(isSelected: boolean): string {
  return isSelected ? NAV_ENTRY_SELECTED_CLASS : NAV_ENTRY_CLASS;
}

/** A phone's stand-in for the nav column: one line, which opens the nav's entries under it. */
export interface PhoneNav {
  /** What stays in view above the line, folded or not: a picker of what the entries are about. */
  head: m.Children;
  /** What the line says: the section shown. */
  summary: m.Children;
  isOpen: boolean;
  onToggle: () => void;
}

export interface SplitPaneOptions {
  /** aria-label for the <nav>: what this list of sections is. */
  navLabel: string;
  /** The nav's own contents. Vnodes rather than a modelled entry list: a flat
   * list, two groups split by a divider, and headed groups are then the same
   * pane with different children instead of three configuration flags. */
  nav: m.Children;
  /** The selected section's panel. */
  content: m.Children;
  /** Extra classes on the row (the options panes' mt-8 under the pane title).
   * Must be a complete literal -- Tailwind scans source text, so a class
   * assembled from parts renders unstyled. */
  extra?: string;
  /** Extra classes on the content column, same literal rule. Only a panel that
   * is itself a flex column needs this; the rest stay block containers, where
   * adjacent margins still collapse. */
  contentExtra?: string;
  /** Set on a phone, where the pane is one column and the nav folds into this. */
  phoneNav?: PhoneNav | null;
}

export const PHONE_NAV_ID = "split-pane-phone-nav";

// The panel's scrollbar sits out at the card's px-6 edge, as the wide pane's content column's does.
const PHONE_CONTENT_CLASS = "flex-1 min-w-0 min-h-0 overflow-y-auto pt-4 pb-1.5 px-6 -mb-1.5 -mx-6";

function phoneSplitPane(options: SplitPaneOptions, phoneNav: PhoneNav): m.Child {
  const { navLabel, nav, content, extra = "", contentExtra = "" } = options;
  return m("div", { class: "flex flex-col flex-1 min-h-0 " + extra }, [
    phoneNav.head === null ? null : m("div", { class: "shrink-0" }, phoneNav.head),
    m(
      Collapsible,
      {
        id: PHONE_NAV_ID,
        isOpen: phoneNav.isOpen,
        onToggle: phoneNav.onToggle,
        summary: phoneNav.summary,
        extra: "shrink-0 rounded-md border border-subtle",
        triggerExtra: "flex w-full min-h-11 items-center gap-2 px-2 text-left type-body font-semibold text-primary",
        // The entries can outnumber the room (a workspace's connections), so they scroll within the fold.
        panelExtra: "max-h-[45vh] overflow-y-auto border-t border-subtle p-1.5",
      },
      m(
        "nav",
        {
          class: "flex flex-col gap-0.5",
          "aria-label": navLabel,
          // Choosing an entry is what the list was opened for, so it folds again; a picker inside it is not one.
          onclick: (event: MouseEvent) => {
            if ((event.target as Element).closest("button, a") !== null) phoneNav.onToggle();
          },
        },
        nav,
      ),
    ),
    m("div", { class: PHONE_CONTENT_CLASS + " " + contentExtra }, content),
  ]);
}

export function splitPane(options: SplitPaneOptions): m.Child {
  const { navLabel, nav, content, extra = "", contentExtra = "", phoneNav = null } = options;
  if (phoneNav !== null) return phoneSplitPane(options, phoneNav);
  return m("div", { class: "flex gap-8 flex-1 min-h-0 " + extra }, [
    m("nav", { class: NAV_CLASS, "aria-label": navLabel }, nav),
    m("div", { class: CONTENT_CLASS + " " + contentExtra }, content),
  ]);
}
