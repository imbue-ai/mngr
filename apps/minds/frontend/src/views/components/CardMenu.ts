import m from "mithril";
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
}

interface CardMenuAttrs extends m.Attributes {
  /** The rows above the divider: the facts the card no longer carries. */
  facts?: readonly CardMenuFact[];
  items: readonly CardMenuItem[];
  /** The "..." button's accessible name. */
  label?: string;
  /** Classes for the "..." button; the card's icon-action look by default. */
  buttonExtra?: string;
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
  onDocumentDown: ((event: MouseEvent) => void) | null;
  onDocumentKey: ((event: KeyboardEvent) => void) | null;
}

/** The icon-action look a card's buttons share: the card's text colour at 20% on hover, strong enough for a photo. */
export const CARD_ICON_BUTTON_CLASS =
  "group relative inline-flex size-7 shrink-0 items-center justify-center rounded-md text-primary border-0 bg-transparent " +
  "cursor-pointer hover:bg-[color-mix(in_srgb,var(--c-text-primary)_20%,transparent)]";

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

  function open(button: Element | null): void {
    const root = button?.parentElement ?? null;
    // Decided as it opens, from where the button stands: the menu's width is fixed, so nothing has to be drawn
    // and measured first. A document with no window to measure (a test's) has room.
    const buttonRightPx =
      button === null || typeof window === "undefined" ? null : button.getBoundingClientRect().right;
    state = {
      ...state,
      isOpen: true,
      placement: buttonRightPx === null ? "beside" : cardMenuPlacement(buttonRightPx, window.innerWidth),
      overhangPx: buttonRightPx === null ? 0 : cardMenuOverhangPx(buttonRightPx),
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
      const { facts = [], items, label = "More", buttonExtra = "" } = vnode.attrs;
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
                CARD_ICON_BUTTON_CLASS,
                state.isOpen && "bg-[color-mix(in_srgb,var(--c-text-primary)_20%,transparent)]",
                buttonExtra,
              ),
              onclick: (event: MouseEvent) => {
                event.stopPropagation();
                if (state.isOpen) close();
                else open(event.currentTarget as Element | null);
              },
            },
            m(Icon16, { name: "more" }),
          ),
          state.isOpen
            ? m(
                "div",
                {
                  role: "menu",
                  "aria-label": label,
                  "data-card-menu-placement": state.placement,
                  class: joinClasses(
                    "dark absolute w-[220px] z-10 flex flex-col gap-0.5 p-1 rounded-lg border border-subtle bg-surface-primary text-primary shadow-overlay",
                    state.placement === "beside" ? "left-full top-0 ml-1" : "top-full mt-1",
                  ),
                  style: state.placement === "below" ? `right: ${-state.overhangPx}px;` : undefined,
                },
                [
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
                  items.map((item) =>
                    m(
                      "button",
                      {
                        type: "button",
                        role: "menuitem",
                        "aria-disabled": item.isDisabled ? "true" : undefined,
                        title: item.title,
                        "data-menu-item": item.id ?? item.label,
                        class: joinClasses(
                          "flex w-full items-center gap-2 h-8 px-2 rounded-md type-body text-primary text-left border-0 bg-transparent",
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
                        m(Icon16, { name: item.icon, extra: "shrink-0 text-secondary" }),
                        m("span", { class: "truncate" }, item.label),
                      ],
                    ),
                  ),
                ],
              )
            : null,
        ],
      );
    },
  };
}
