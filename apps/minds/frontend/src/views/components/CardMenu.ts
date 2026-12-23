import m from "mithril";
import { Avatar } from "./Avatar";
import { Icon16 } from "./Icon";
import type { IconName } from "./icons";
import { joinClasses } from "./attrs";

export interface CardMenuFact {
  label: string;
  value: string;
  /** Rendered in the important tone (a failed backup, say). */
  isImportant?: boolean;
}

export interface CardMenuItem {
  icon: IconName;
  label: string;
  onSelect: () => void;
  /** Shown but inert. */
  isDisabled?: boolean;
  /** Shown on hover: why an inert item is inert. */
  title?: string;
  /** A `data-*` hook for tests and the e2e drivers, besides the label. */
  id?: string;
  /** Opens a group of its own: a divider is drawn above it. */
  startsGroup?: boolean;
  /** Drawn in the important tone: an action that cannot be taken back. */
  isDestructive?: boolean;
}

/** What the menu is for, above its items: a name, a line under it, and the face of whoever it came from. */
export interface CardMenuHeader {
  title: string;
  subtitle?: string;
  avatar?: { label: string; pictureUrl: string | null };
}

/** How the menu's button is drawn: the card's icon-action button, or a round dot that sits on a tile's corner. */
export type CardMenuButtonLook = "card" | "dot";

interface CardMenuAttrs extends m.Attributes {
  /** The rows above the divider: the facts the card no longer carries. */
  facts?: readonly CardMenuFact[];
  items: readonly CardMenuItem[];
  /** The "..." button's accessible name. */
  label?: string;
  /** Classes for the "..." button; the card's icon-action look by default. */
  buttonExtra?: string;
  buttonLook?: CardMenuButtonLook;
  header?: CardMenuHeader;
  /** Always open under the button, as a menu from a tile's corner does; else beside it where there is room. */
  isAlwaysBelow?: boolean;
}

/** The menu's width, which decides whether it has room beside its button. */
const MENU_WIDTH_PX = 220;
/** Between the button and the menu beside it. */
const MENU_GAP_PX = 4;
/** What the menu keeps clear of the window's edge. */
const WINDOW_GUTTER_PX = 8;

/** Where the menu opens: to the right of its button, or under it. */
type CardMenuPlacement = "beside" | "below";

/** Beside the button where the window has the room to its right, else below it: a menu must not run off the
 * window's edge, as one beside a button at the right of a narrow window would. */
export function cardMenuPlacement(buttonRightPx: number, windowWidthPx: number): CardMenuPlacement {
  return buttonRightPx + MENU_GAP_PX + MENU_WIDTH_PX + WINDOW_GUTTER_PX <= windowWidthPx ? "beside" : "below";
}

/** How far past its button's right edge a menu under the button runs: nothing where the window has the menu's
 * width to the left of that edge, so their right edges are in line, else what keeps the menu's left edge inside
 * the window (a button at the left of a narrow window). */
export function cardMenuOverhangPx(buttonRightPx: number): number {
  return Math.max(0, WINDOW_GUTTER_PX + MENU_WIDTH_PX - buttonRightPx);
}

interface CardMenuState {
  isOpen: boolean;
  placement: CardMenuPlacement;
  /** Read only for a menu placed below. */
  overhangPx: number;
  /** A menu that is always below runs right from its button's left edge where the window has the room. */
  isRunningRight: boolean;
  onDocumentDown: ((event: MouseEvent) => void) | null;
  onDocumentKey: ((event: KeyboardEvent) => void) | null;
}

/** The icon-action look a card's buttons share: the card's text colour at 20% on hover, strong enough for a photo. */
export const CARD_ICON_BUTTON_CLASS =
  "group relative inline-flex size-7 shrink-0 items-center justify-center rounded-md text-primary border-0 bg-transparent " +
  "cursor-pointer hover:bg-[color-mix(in_srgb,var(--c-text-primary)_20%,transparent)]";

/** The round dot a tile's menu opens from: a small raised button on the tile's corner. */
const DOT_BUTTON_CLASS =
  "inline-flex size-[22px] shrink-0 items-center justify-center rounded-full border-0 bg-surface-popover text-primary " +
  "cursor-pointer shadow-[0_1px_3px_0_rgb(0_0_0/0.2)] ring-1 ring-[var(--c-border-subtle)] hover:text-primary";

/**
 * A card's "..." menu (specs/home-screen-redesign, 4.9): a popover to the right
 * of the button, or under it where the window has no room to the right (and
 * then inside the window's left edge too), closed by a click outside, Escape,
 * or choosing an item. Every click stops at the menu, so the card behind it
 * never opens.
 */
export function CardMenu(): m.Component<CardMenuAttrs, CardMenuState> {
  let state: CardMenuState = {
    isOpen: false,
    placement: "beside",
    overhangPx: 0,
    isRunningRight: false,
    onDocumentDown: null,
    onDocumentKey: null,
  };

  function detach(): void {
    if (state.onDocumentDown !== null) document.removeEventListener("mousedown", state.onDocumentDown);
    if (state.onDocumentKey !== null) document.removeEventListener("keydown", state.onDocumentKey);
    state = { ...state, onDocumentDown: null, onDocumentKey: null };
  }

  function close(): void {
    state = { ...state, isOpen: false };
    detach();
  }

  function open(button: Element | null, isAlwaysBelow: boolean): void {
    const root = button?.parentElement ?? null;
    // Decided as it opens, from where the button stands: the menu's width is fixed, so nothing has to be drawn
    // and measured first. A document with no window to measure (a test's) has room.
    const box = button === null || typeof window === "undefined" ? null : button.getBoundingClientRect();
    const buttonRightPx = box === null ? null : box.right;
    state = {
      ...state,
      isOpen: true,
      placement: isAlwaysBelow
        ? "below"
        : buttonRightPx === null
          ? "beside"
          : cardMenuPlacement(buttonRightPx, window.innerWidth),
      overhangPx: buttonRightPx === null ? 0 : cardMenuOverhangPx(buttonRightPx),
      isRunningRight:
        isAlwaysBelow && box !== null && box.left + MENU_WIDTH_PX + WINDOW_GUTTER_PX <= window.innerWidth,
    };
    if (typeof document === "undefined") return;
    const onDocumentDown = (event: MouseEvent) => {
      if (root !== null && !root.contains(event.target as Node)) {
        close();
        m.redraw();
      }
    };
    const onDocumentKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        close();
        m.redraw();
      }
    };
    document.addEventListener("mousedown", onDocumentDown);
    document.addEventListener("keydown", onDocumentKey);
    state = { ...state, onDocumentDown, onDocumentKey };
  }

  return {
    onremove() {
      detach();
    },
    view(vnode) {
      const {
        facts = [],
        items,
        label = "More",
        buttonExtra = "",
        buttonLook = "card",
        header,
        isAlwaysBelow = false,
      } = vnode.attrs;
      const isDot = buttonLook === "dot";
      return m(
        "div",
        {
          class: "relative shrink-0",
          "data-card-menu": state.isOpen ? "open" : "closed",
          onclick: (event: MouseEvent) => event.stopPropagation(),
        },
        [
          m(
            "button",
            {
              type: "button",
              "aria-label": label,
              "aria-expanded": state.isOpen ? "true" : "false",
              "data-tooltip": state.isOpen ? undefined : label,
              class: joinClasses(
                isDot ? DOT_BUTTON_CLASS : CARD_ICON_BUTTON_CLASS,
                state.isOpen && !isDot && "bg-[color-mix(in_srgb,var(--c-text-primary)_20%,transparent)]",
                buttonExtra,
              ),
              onclick: (event: MouseEvent) => {
                event.stopPropagation();
                if (state.isOpen) close();
                else open(event.currentTarget as Element | null, isAlwaysBelow);
              },
            },
            // The dot's dots lie flat (a meatball), as the tiles' menus are drawn on the desktops it follows.
            m(Icon16, { name: "more", extra: isDot ? "size-3.5 rotate-90" : "" }),
          ),
          state.isOpen
            ? m(
                "div",
                {
                  role: "menu",
                  "aria-label": label,
                  "data-card-menu-placement": state.placement,
                  class: joinClasses(
                    // The design system's menu: a light card with a border and the floating shadow. Its text is
                    // re-based on its own ground (titlebar-surface, over card-menu-surface's --titlebar-bg), not taken
                    // from the card it opens from, whose text is drawn for the card's own color: white on a dark card.
                    "titlebar-surface card-menu-surface absolute w-[220px] z-10 flex flex-col p-1 rounded-xl border border-default bg-surface-popover text-primary text-left shadow-overlay",
                    state.placement === "beside" ? "left-full top-0 ml-1" : "top-full mt-1",
                  ),
                  style:
                    state.placement !== "below"
                      ? undefined
                      : state.isRunningRight
                        ? "left: 0;"
                        : `right: ${-state.overhangPx}px;`,
                },
                [
                  header === undefined
                    ? null
                    : m("div", { class: "flex items-center gap-2.5 px-2 pt-2 pb-2 mb-1 border-b border-subtle" }, [
                        header.avatar === undefined
                          ? null
                          : m(Avatar, { src: header.avatar.pictureUrl, label: header.avatar.label, size: 20 }),
                        m("div", { class: "min-w-0" }, [
                          m("div", { class: "type-label text-primary truncate" }, header.title),
                          header.subtitle === undefined
                            ? null
                            : m("div", { class: "type-helper text-secondary truncate" }, header.subtitle),
                        ]),
                      ]),
                  facts.length > 0
                    ? m(
                        "dl",
                        {
                          class:
                            "grid grid-cols-[auto_1fr] gap-x-2 gap-y-0.5 px-2 pt-1.5 pb-2 mb-0.5 border-b border-subtle type-helper",
                        },
                        facts.flatMap((fact) => [
                          m("dt", { class: "text-tertiary" }, fact.label),
                          m(
                            "dd",
                            { class: fact.isImportant ? "font-medium text-important" : "text-secondary" },
                            fact.value,
                          ),
                        ]),
                      )
                    : null,
                  items.flatMap((item, index) => [
                    item.startsGroup === true && index > 0
                      ? m("div", { role: "separator", class: "h-px my-1 mx-1.5 bg-[var(--c-border-subtle)]" })
                      : null,
                    m(
                      "button",
                      {
                        type: "button",
                        role: "menuitem",
                        "aria-disabled": item.isDisabled ? "true" : undefined,
                        title: item.title,
                        "data-menu-item": item.id ?? item.label,
                        class: joinClasses(
                          "flex w-full items-center gap-2 h-8 px-2 rounded-lg text-[13px] leading-4 text-left border-0 bg-transparent",
                          item.isDestructive ? "text-important" : "text-primary",
                          item.isDisabled ? "opacity-40 cursor-default" : "cursor-pointer hover:bg-fill-hover",
                        ),
                        onclick: (event: MouseEvent) => {
                          event.stopPropagation();
                          if (item.isDisabled) return;
                          close();
                          item.onSelect();
                        },
                      },
                      [
                        m(Icon16, { name: item.icon, extra: "shrink-0 " + (item.isDestructive ? "text-important" : "text-secondary") }),
                        m("span", { class: "truncate" }, item.label),
                      ],
                    ),
                  ]),
                ],
              )
            : null,
        ],
      );
    },
  };
}
