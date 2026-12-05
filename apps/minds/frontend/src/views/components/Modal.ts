import m from "mithril";
import { Icon16 } from "./Icon";
import { splitAttrs } from "./attrs";

export type ModalSize = "sm" | "md" | "lg" | "xl";

/** What the modal does to the page behind it: ``dim`` darkens it; ``wash`` fades it into the first run's cream. */
export type ModalBackdrop = "dim" | "wash";

/** What the card is drawn as: ``surface`` is the app's white card; ``first-run`` is white in black ink in either theme. */
export type ModalCard = "surface" | "first-run";

// The card's ONLY max-w-* class, picked here rather than passed in cardExtra:
// two competing max-w-* utilities are decided by their order in the generated
// stylesheet (where .max-w-sm follows .max-w-md, so the narrower one wins),
// not by the caller's class string.
const MODAL_SIZES: Record<ModalSize, string> = {
  sm: "max-w-sm",
  md: "max-w-md",
  lg: "max-w-lg",
  xl: "max-w-xl",
};

interface ModalAttrs extends m.Attributes {
  isOpen: boolean;
  onClose?: () => void;
  /** Whether a click on the backdrop invokes onClose; Escape (dismissTopmostModal) does either way. */
  isBackdropDismissable?: boolean;
  size?: ModalSize;
  cardExtra?: string;
  backdrop?: ModalBackdrop;
  card?: ModalCard;
}

/** One Modal on screen: its `id` attr, if any, and how it is put away (nothing, for one that must be answered). */
interface OpenModal {
  id: string | null;
  onClose: (() => void) | undefined;
}

// The Modals on screen, in the order they opened: the last is the one on top.
const openModals: OpenModal[] = [];

/** Whether any Modal is on screen: a dialog holds the window until it is answered, so a shortcut that would open
 * something else under it has to stand down. */
export function isAnyModalOpen(): boolean {
  return openModals.length > 0;
}

/** Put the topmost Modal away, as a click on its backdrop would, reporting whether one was on screen. A Modal that
 * cannot be dismissed still reports true: the key is its to ignore, not the surface underneath's to take. */
export function dismissTopmostModal(): boolean {
  const top = openModals[openModals.length - 1];
  if (top === undefined) return false;
  top.onClose?.();
  return true;
}

/** The `id` of the topmost Modal, or null where there is none or it has no id: for a surface that must tell its
 * own dialogs, drawn over it, from the Modals it covers. */
export function topmostModalId(): string | null {
  const top = openModals[openModals.length - 1];
  return top === undefined ? null : top.id;
}

/**
 * In-DOM overlay modal: fixed dimming backdrop centering an inner card.
 * The SPA port of Modal.jinja, with visibility driven by `isOpen` instead of
 * a hidden-class toggle (there is no overlay-iframe layer anymore -- every
 * modal is a plain component). Clicking the backdrop (not the card) invokes
 * onClose when provided: the press, the release, and the click itself all
 * have to land on the backdrop. A browser fires `click` on the common
 * ancestor of the mousedown and mouseup targets, which is the backdrop
 * whenever one of them was on the card (a text selection dragged out of the
 * card, or a press on the dim released over the card), so the click's own
 * target cannot tell those apart.
 *
 * The card is bounded by the window, not its content: `size` is a ceiling it
 * only reaches when there is room, it stops at what .modal-viewport leaves and
 * scrolls the rest, so a tall card keeps its title and close X on screen.
 *
 * The backdrop sits above the titlebar (z-110, over its z-100) so the dim
 * covers the whole window rather than stopping at the titlebar's strip; style.css
 * gives .modal-viewport the matching no-drag so clicks up there still land.
 */
export function Modal(): m.Component<ModalAttrs> {
  let isPressStartedOnBackdrop = false;
  let isPressEndedOnBackdrop = false;
  const openModal: OpenModal = { id: null, onClose: undefined };
  return {
    view(vnode) {
      const {
        isOpen,
        onClose,
        isBackdropDismissable = true,
        size = "sm",
        cardExtra = "",
        backdrop = "dim",
        card = "surface",
      } = vnode.attrs;
      if (!isOpen) {
        return null;
      }
      openModal.onClose = onClose;
      openModal.id = typeof vnode.attrs.id === "string" ? vnode.attrs.id : null;
      return m(
        "div",
        {
          class:
            "modal-viewport fixed inset-0 z-[110] flex items-center justify-center " +
            (backdrop === "wash" ? "modal-backdrop-wash" : "bg-surface-overlay"),
          onmousedown: (event: MouseEvent) => {
            isPressStartedOnBackdrop = event.target === event.currentTarget;
          },
          onmouseup: (event: MouseEvent) => {
            isPressEndedOnBackdrop = event.target === event.currentTarget;
          },
          onclick: (event: MouseEvent) => {
            // The click's own target too: a secondary-button press leaves the flags set (no click follows
            // it), and a keyboard click on a control in the card must not spend them.
            const isBackdropClick =
              isPressStartedOnBackdrop &&
              isPressEndedOnBackdrop &&
              event.target === event.currentTarget;
            isPressStartedOnBackdrop = false;
            isPressEndedOnBackdrop = false;
            if (onClose !== undefined && isBackdropDismissable && isBackdropClick) {
              onClose();
            }
          },
          ...splitAttrs(vnode.attrs, [
            "isOpen",
            "onClose",
            "isBackdropDismissable",
            "size",
            "cardExtra",
            "backdrop",
            "card",
          ]),
          oncreate: () => {
            openModals.push(openModal);
          },
          onremove: () => {
            const idx = openModals.indexOf(openModal);
            if (idx !== -1) openModals.splice(idx, 1);
          },
        },
        m(
          "div",
          {
            class:
              (card === "first-run" ? "first-run-card " : "bg-surface-primary ") +
              "rounded-lg shadow-overlay w-full mx-4 overflow-hidden " +
              (card === "first-run" || backdrop === "wash" ? "" : "border border-default ") +
              MODAL_SIZES[size] +
              " flex max-h-full flex-col " +
              cardExtra,
          },
          // The padding rides the scroller, not the card, so overflowing content
          // runs to the card's own bottom edge and is clipped there.
          m("div", { class: "min-h-0 overflow-y-auto p-6" }, vnode.children),
        ),
      );
    },
  };
}

interface DialogCloseButtonAttrs extends m.Attributes {
  onClose: () => void;
}

/**
 * Absolute-positioned X button at the top right of a modal dialog
 * (DialogCloseButton.jinja): the shared Icon16 close glyph at 20px in a
 * 32px hit area.
 *
 * Opaque, because the body scrolls under it.
 */
export function DialogCloseButton(): m.Component<DialogCloseButtonAttrs> {
  return {
    view(vnode) {
      return m(
        "button",
        {
          type: "button",
          "aria-label": "Close",
          "data-tooltip": "Close",
          onclick: vnode.attrs.onClose,
          class:
            "absolute top-3 right-3 z-10 inline-flex items-center justify-center w-8 h-8 rounded-md bg-surface-primary text-tertiary hover:text-primary hover:bg-fill-hover cursor-pointer",
          ...splitAttrs(vnode.attrs, ["onClose"]),
        },
        m(Icon16, { name: "close", size: "lg" }),
      );
    },
  };
}
