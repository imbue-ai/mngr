// The one overlay. Every surface the shell floats over the page -- Settings,
// the AI-keys dialog, the New workspace stepper, the permission-request popup,
// the notification feed, Get help -- is this component with a different
// `placement` and a different card class. There is one backdrop, one card,
// and one raised titlebar strip, written once.
//
// Two placements, which is the whole of what those surfaces disagree about:
//
//   centered  a card in the middle of the window, with a close X, for the
//             surfaces the titlebar has no button for.
//   anchored  a flyout hung from one of the bar's right-hand buttons and
//             joined to it, with no close X: it is put away by its own
//             button, by Escape, or by a click on the dimmed window.
//
// A flyout whose bar shows no button to hang it from (a cold-start deep link
// drawn before the bar; vitest's node environment) is drawn centered rather
// than at a guessed rect, and with the close X, since it has no button to be
// put away by. A phone's bar keeps its flyouts in the More menu, so there each
// is drawn in the phone's one card box instead, with a Close button that
// carries its word, and raises no strip: there is no button of the bar for it
// to stand in for.

import m from "mithril";
import type { ShellState } from "./shell-state";
import type { AnchorRect, TitlebarAnchors, TitlebarPopupId } from "./RaisedTitlebarIcons";
import {
  RaisedTitlebarIcons,
  openTitlebarPopup,
  titlebarAnchors,
} from "./RaisedTitlebarIcons";
import { OverlayBackdrop } from "./OverlayBackdrop";
import { DialogCloseButton } from "../components/Modal";
import { Icon16 } from "../components/Icon";
import type { CardBox } from "./card-resize";
import { animateCardResize, measureCardBox } from "./card-resize";
import { electronBridge } from "../../electron-bridge";
import { takeFocusFromFrame } from "./frame-focus";
import { isPhoneLayout } from "./phone";

export type OverlayPlacement = "centered" | "anchored";

/** Gutter an anchored flyout keeps from the window's left and right edges. */
const ANCHORED_MIN_GUTTER_PX = 8;

/** The width the feed and Get help both take. They are one window shown two
 * ways -- you switch by clicking the other button, without clicking out -- so
 * a switch must not move or resize the box under the cursor: both right-align
 * to the bug button, the rightmost of the pair. */
export const ANCHORED_CARD_CLASS = "w-[400px] min-h-0";

/** Marks the card's body, which is its scroll container when it has one. */
const OVERLAY_BODY_ATTR = "data-overlay-body";

const CARD_BASE =
  "pointer-events-auto relative flex flex-col text-primary " +
  "rounded-xl shadow-overlay overflow-hidden";

/** What a card is drawn on. A small flyout floats in the white of a popover, as the bar's menus do, joined to the
 * raised button it hangs from; a large surface (a centered dialog, Settings) keeps the page's own ground. */
export type OverlaySurface = "popover" | "page";

const CARD_SURFACE: Record<OverlaySurface, string> = {
  popover: "bg-surface-popover",
  page: "bg-surface-primary",
};

export interface OverlayShellAttrs {
  shell: ShellState;
  placement: OverlayPlacement;
  /** The bar button this surface belongs to: drawn raised and filled, and
   * clicking it puts the surface away. Null for the surfaces the bar has no
   * button for, which raise no strip at all. */
  selected: TitlebarPopupId | null;
  /** The bar button an anchored flyout right-aligns to; its own (`selected`) unless it shares its box with
   * another flyout. Where the bar draws no such button, the flyout hangs from its own. */
  alignTo?: TitlebarPopupId;
  panelId: string;
  backdropId: string;
  /** What the card is drawn on; by default a popover's white for an anchored flyout and the page's ground for a
   * centered card. */
  surface?: OverlaySurface;
  /** The card's size, centered or hung from its button. A phone's flyout takes the phone's card box instead. */
  cardClass: string;
  bodyClass: string;
  onDismiss: () => void;
  /** DOM id for the close control, where a caller's tests name it. */
  closeButtonId?: string;
  /** The close control's name, for a surface that names itself ("Close sharing"):
   * what it says to a screen reader, and the X's tooltip. Absent leaves the
   * shared control's plain "Close". */
  closeLabel?: string;
  /** The request popup's box lifecycle: the card resizes into whatever its
   * content asks for as the request loads and the Adjust editor opens. Only
   * the popup sets this; the shell's one overlay slot flips it off when the
   * slot switches surface, which also releases any held size. */
  animatesBox?: boolean;
}

/** What a centered card adds to the caller's own `cardClass`. */
const CENTERED_BOUNDS = " max-w-full max-h-[calc(100%-64px)] border border-subtle";

/** The one box a phone's flyouts all take, whatever they show: the window's width less 8px a side, three
 * quarters of its height (or all of it under the bar less 16px, where that is less), centered top to bottom
 * except that its top keeps at least 8px under the bar, so on a short landscape phone it sits 8px under the bar.
 * Either way that height leaves at least 8px under it. It does not shrink to its content, so the three read as
 * one card wherever you go from one to another. */
const PHONE_CARD_CLASS =
  "w-full h-[min(75%,calc(100%-var(--titlebar-height)-16px))] top-[max(12.5%,calc(var(--titlebar-height)+8px))] " +
  "border border-subtle";

/** A phone card's way out: the word and the X, quiet like the menus' trailing actions, in the X's place on the
 * title row's line (28px down). 32px tall, and 44px to a thumb. */
function phoneCloseButton(attrs: OverlayShellAttrs): m.Children {
  return m(
    "button",
    {
      type: "button",
      id: attrs.closeButtonId,
      "aria-label": attrs.closeLabel ?? "Close",
      onclick: attrs.onDismiss,
      class:
        "absolute top-3 right-2.5 z-10 inline-flex h-8 items-center gap-1 rounded-md bg-surface-primary pl-2.5 pr-1.5 " +
        "type-helper text-tertiary cursor-pointer active:bg-fill-hover " +
        "after:absolute after:-inset-1.5 after:content-['']",
    },
    ["Close", m(Icon16, { name: "close" })],
  );
}

/** The bar button a flyout hangs from, with where that button measures. */
interface FlyoutAnchor {
  id: TitlebarPopupId;
  rect: AnchorRect;
}

/** The first of the flyout's buttons the bar is showing: the one `alignTo`
 * names, else its own. Null for a centered card, and for a flyout whose bar
 * shows neither. */
function flyoutAnchor(attrs: OverlayShellAttrs, anchors: TitlebarAnchors): FlyoutAnchor | null {
  if (attrs.placement !== "anchored") return null;
  for (const id of [attrs.alignTo, attrs.selected]) {
    if (id === undefined || id === null) continue;
    const rect = anchors.rectOf(id);
    if (rect !== null) return { id, rect };
  }
  return null;
}

export function OverlayShell(): m.Component<OverlayShellAttrs> {
  // The titlebar persists across an open, so on the common in-app open it is
  // already mounted and measurable before the first paint (no centered flash);
  // the hooks re-measure for a cold-start deep link and for a late-loading
  // workspace name that shifts the strip.
  const anchors = titlebarAnchors();

  // -- The `animatesBox` lifecycle (the request popup's). One instance of this
  // component hosts every surface in turn (see Shell's overlay slot), so the
  // state tracks whether the surface CURRENTLY shown animates, and tears its
  // sizing down when the slot switches to one that does not.

  /** The card's last settled size, so a change (the request landing after its
   * spinner, the Adjust editor opening) grows out of what was on screen. */
  let lastBox: CardBox | null = null;
  /** The resize in flight, if any. Held so an interrupting change animates
   * from where the card visually IS rather than from where it was headed. */
  let resize: Animation | null = null;
  /** Whether the previous render's surface animated its box, so a flip of
   * `animatesBox` is seen as the popup opening in (or leaving) the slot. */
  let wasBoxAnimated = false;

  /** The card's box as drawn and as its content wants it -- the same box
   * unless a resize is mid-flight, which is cancelled here so the content
   * size can be measured (an animated element measures at its interpolated
   * size). `wasResizing` says whether that happened, since the drawn box is
   * then the only record of where the card visually was. */
  function boxesOf(
    card: HTMLElement,
  ): { drawn: CardBox; content: CardBox; wasResizing: boolean } | null {
    const drawn = measureCardBox(card);
    if (drawn === null) return null;
    if (resize === null) return { drawn, content: drawn, wasResizing: false };
    resize.cancel();
    resize = null;
    const content = measureCardBox(card);
    return content === null ? null : { drawn, content, wasResizing: true };
  }

  /** Take the card to whatever size its content now asks for, animating from
   * `from` (the previous size, or the surface the popup was opened over). */
  function resizeInto(card: HTMLElement, from: CardBox | null): void {
    const boxes = boxesOf(card);
    if (boxes === null) return;
    // A running resize was just cancelled to measure, and cancelling hands the
    // card straight to its content size -- so the trip has to be picked up from
    // where the card visually WAS, not from where the last one started. Without
    // this, any redraw landing inside the 200ms (the list load resolving, a
    // channel frame) ends the animation early and snaps the card to size:
    // `from` would be the size the cancelled run was already headed for, which
    // is no distance at all.
    const previous = boxes.wasResizing ? boxes.drawn : from;
    lastBox = boxes.content;
    if (previous === null) return;
    resize = animateCardResize(
      card,
      previous,
      boxes.content,
      card.querySelector<HTMLElement>(`:scope > [${OVERLAY_BODY_ATTR}]`),
    );
    if (resize !== null)
      resize.addEventListener("finish", () => (resize = null));
  }

  /** Advance the box lifecycle for this render, from oncreate and onupdate. */
  function stepBoxAnimation(attrs: OverlayShellAttrs): void {
    const card = document.getElementById(attrs.panelId);
    if (attrs.animatesBox !== true) {
      // The slot switched to a surface that sizes itself: the card node
      // SURVIVES that switch (that is the slot's point), so any sizing the
      // popup left on it (a mid-flight animation) must come off or the new
      // surface draws at the popup's size.
      if (wasBoxAnimated) {
        resize?.cancel();
        resize = null;
        lastBox = null;
      }
      wasBoxAnimated = false;
      return;
    }
    const isOpening = !wasBoxAnimated;
    wasBoxAnimated = true;
    if (card === null) return;
    // The popup appears at its size, and from then on grows out of what was on screen.
    resizeInto(card, isOpening ? null : lastBox);
  }

  /** The card, and the raised strip that belongs to it. Painted in that order:
   * the card's `shadow-overlay` halo would otherwise bleed onto the bottom of
   * the opaque raised buttons and read as a darker shade right at the seam.
   * `close` is the card's way out, where it has no button of the bar to be put
   * away by; `isRaised` is whether it raises the strip. */
  function cardAndStrip(
    attrs: OverlayShellAttrs,
    children: m.Children,
    cardClass: string,
    cardStyle: string | undefined,
    close: m.Children,
    isRaised: boolean,
  ): m.Children {
    const { shell, selected } = attrs;
    return [
      m(
        `div#${attrs.panelId}`,
        {
          class:
            CARD_BASE +
            " " +
            CARD_SURFACE[attrs.surface ?? (attrs.placement === "anchored" ? "popover" : "page")] +
            " " +
            cardClass,
          style: cardStyle,
        },
        [close, m("div", { class: attrs.bodyClass, [OVERLAY_BODY_ATTR]: "" }, children)],
      ),
      selected === null || !isRaised
        ? null
        : m(RaisedTitlebarIcons, {
            shell,
            anchors,
            selected,
            onDismiss: attrs.onDismiss,
            onSelect: (id) => openTitlebarPopup(shell, id),
          }),
    ];
  }

  function centered(attrs: OverlayShellAttrs, children: m.Children): m.Children {
    const close = m(DialogCloseButton, {
      id: attrs.closeButtonId,
      onClose: attrs.onDismiss,
      ...(attrs.closeLabel === undefined
        ? {}
        : {
            "aria-label": attrs.closeLabel,
            "data-tooltip": attrs.closeLabel,
          }),
    });
    return m(
      "div",
      {
        class:
          "fixed inset-0 flex items-center justify-center p-4 pointer-events-none",
      },
      cardAndStrip(attrs, children, attrs.cardClass + CENTERED_BOUNDS, undefined, close, true),
    );
  }

  function phoneCard(attrs: OverlayShellAttrs, children: m.Children): m.Children {
    return m(
      "div",
      // The card's own `top` (PHONE_CARD_CLASS) places it, so the region only sets its sides.
      { class: "fixed inset-0 px-2 pointer-events-none" },
      cardAndStrip(attrs, children, PHONE_CARD_CLASS, undefined, phoneCloseButton(attrs), false),
    );
  }

  /** Gives focus back to the frame it was taken from when the overlay opened. */
  let giveFocusBack: ((closing: Node | null) => void) | null = null;

  return {
    oncreate(vnode) {
      anchors.remeasure();
      stepBoxAnimation(vnode.attrs);
      // The desktop app's main process hands it the Escape of a focused
      // frame, which keeps focus there.
      if (!electronBridge.isDesktop) giveFocusBack = takeFocusFromFrame(document);
    },
    onupdate(vnode) {
      anchors.remeasure();
      stepBoxAnimation(vnode.attrs);
    },
    onremove(vnode) {
      if (resize !== null) resize.cancel();
      resize = null;
      giveFocusBack?.(vnode.dom ?? null);
      giveFocusBack = null;
    },
    view(vnode) {
      const attrs = vnode.attrs;
      const children = vnode.children;
      const anchor = flyoutAnchor(attrs, anchors);

      let region: m.Children;
      if (anchor === null && attrs.placement === "anchored" && isPhoneLayout()) {
        region = phoneCard(attrs, children);
      } else if (anchor === null) {
        region = centered(attrs, children);
      } else {
        const { rect } = anchor;
        const rightPx = Math.max(
          ANCHORED_MIN_GUTTER_PX,
          Math.round(window.innerWidth - (rect.x + rect.width)),
        );
        // Square the top-right corner only when the button standing at it is
        // the selected one -- then flyout and button join into one shape with
        // a tab. Under the other button of a shared box that corner has an
        // unselected, bar-coloured button above it and nothing to join, so it
        // stays rounded like the rest of the card.
        const corner = attrs.selected === anchor.id ? " rounded-tr-none" : "";
        // The card grows leftwards from its button, so where the window is too
        // narrow for it, it narrows instead of running off the left edge.
        const maxWidth = `calc(100% - ${rightPx + ANCHORED_MIN_GUTTER_PX}px)`;
        region = m(
          "div",
          { class: "fixed inset-0 pointer-events-none" },
          // A flyout is put away by its own button, so it has no close control.
          cardAndStrip(
            attrs,
            children,
            attrs.cardClass + corner,
            `position: fixed; top: ${rect.y + rect.height}px; right: ${rightPx}px; max-width: ${maxWidth}`,
            null,
            true,
          ),
        );
      }

      return m(
        OverlayBackdrop,
        {
          backdropId: attrs.backdropId,
          fullWindow: true,
          onDismiss: attrs.onDismiss,
        },
        region,
      );
    },
  };
}
