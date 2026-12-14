import m from "mithril";

let pickerLoad: Promise<void> | null = null;

/** Moves a new shadow root's <style> elements into constructed stylesheets: the web build's CSP admits no inline
 * style, which blocks a <style> element but not an adopted sheet. */
function adoptInlineStyles(root: ShadowRoot): void {
  root.adoptedStyleSheets = Array.from(root.querySelectorAll("style"), (style) => {
    const sheet = new CSSStyleSheet();
    sheet.replaceSync(style.textContent);
    style.remove();
    return sheet;
  });
}

/** Defines the picker's element, hex-color-picker: vanilla-colorful's hex picker, its styles adopted rather than
 * inline. The library's classes extend HTMLElement, which only a page with a document has, so it is loaded when a
 * field is first drawn into one. A load that fails is forgotten, so the next field tries again. */
export function loadColorPicker(): Promise<void> {
  pickerLoad ??= import("vanilla-colorful/lib/entrypoints/hex").then(
    ({ HexBase }) => {
      customElements.define(
        "hex-color-picker",
        class extends HexBase {
          constructor() {
            super();
            if (this.shadowRoot !== null) adoptInlineStyles(this.shadowRoot);
          }
        },
      );
    },
    (error: unknown) => {
      pickerLoad = null;
      throw error;
    },
  );
  return pickerLoad;
}

/** Whether the picker's element is defined: until it is, the field is a plain hex field with no picker to draw. */
function isPickerDefined(): boolean {
  return customElements.get("hex-color-picker") !== undefined;
}

/** The nearest ancestor that clips overflow (a scrolling column clips sideways too), or null for none but the
 * window. */
function clippingAncestor(element: HTMLElement): HTMLElement | null {
  for (
    let node = element.parentElement;
    node !== null;
    node = node.parentElement
  ) {
    const style = getComputedStyle(node);
    if (style.overflowX !== "visible" || style.overflowY !== "visible")
      return node;
  }
  return null;
}

/** Puts the popover under its field, lined up with the field's left edge where it fits, else with the field's right
 * edge, else as far left as the room allows. */
function placeInRoom(popover: HTMLElement, field: HTMLElement): void {
  const clipper = clippingAncestor(field);
  const roomLeft =
    clipper === null
      ? 0
      : clipper.getBoundingClientRect().left + clipper.clientLeft;
  const roomRight =
    clipper === null
      ? document.documentElement.clientWidth
      : roomLeft + clipper.clientWidth;
  const fieldBox = field.getBoundingClientRect();
  const width = popover.offsetWidth;
  let offset = 0;
  if (fieldBox.left + width > roomRight) {
    offset = Math.max(fieldBox.width - width, roomLeft - fieldBox.left);
  }
  popover.style.left = `${offset}px`;
}

/** Scrolls the column the field is in just far enough to show the popover's bottom, but never so far that the
 * field itself (ring included) leaves the top. */
function scrollPopoverIntoView(popover: HTMLElement, field: HTMLElement): void {
  const scroller = clippingAncestor(field);
  if (scroller === null) return;
  const viewTop = scroller.getBoundingClientRect().top + scroller.clientTop;
  const hiddenBelow =
    popover.getBoundingClientRect().bottom - (viewTop + scroller.clientHeight);
  if (hiddenBelow <= 0) return;
  // Room above the field for its focus ring.
  const fieldBelowTop = field.getBoundingClientRect().top - viewTop - 8;
  scroller.scrollBy({ top: Math.min(hiddenBelow, Math.max(0, fieldBelowTop)) });
}

// Each field on screen's Escape step, reporting whether it had a picker open to close. The app's Escape is the
// shell's (ShellState.handleEscape), caught ahead of the page, so the field cannot take the key itself.
const escapeSteps = new Set<() => boolean>();

/** Close the open picker and drop its unsaved draft, as Escape does, reporting whether a picker was open. */
export function dismissOpenColorPicker(): boolean {
  for (const step of escapeSteps) {
    if (step()) return true;
  }
  return false;
}

interface ColorHexFieldAttrs {
  /** The text input's id. */
  id: string;
  /** The text input's accessible name. */
  label: string;
  /** The text in the field: an unsaved draft, or the color in effect. */
  value: string;
  /** The color the picker shows, as #rrggbb. */
  color: string;
  /** Draws the selected ring: the color in effect is the one in this field. */
  isSelected: boolean;
  disabled?: boolean;
  /** Typed text, or a color the picker moved to: the new draft. */
  oninput: (text: string) => void;
  /** Save the draft: on Enter, when a pick in the picker is let go, and when focus leaves the field. */
  oncommit: () => void;
  /** Drop the unsaved draft (Escape). */
  oncancel: () => void;
}

/**
 * A hex color field that opens a color picker (vanilla-colorful's
 * hex-color-picker) under it while it has focus, for a user with no hex in
 * mind. The picker's moves become the draft at once, but the draft is saved
 * per gesture (a drag or a run of arrow keys let go), so a drag sends one
 * save, not one per frame.
 */
export function ColorHexField(): m.Component<ColorHexFieldAttrs> {
  let isOpen = false;
  let hasUnsavedPick = false;
  let latest: ColorHexFieldAttrs | null = null;
  let roomObserver: ResizeObserver | null = null;

  const saveUnsavedPick = (): void => {
    if (!hasUnsavedPick || latest === null) return;
    hasUnsavedPick = false;
    latest.oncommit();
  };

  const closeAndSave = (attrs: ColorHexFieldAttrs): void => {
    isOpen = false;
    hasUnsavedPick = false;
    attrs.oncommit();
  };

  const closeAndDrop = (): boolean => {
    if (!isOpen || !isPickerDefined() || latest === null) return false;
    // Back to the text field first, from a slider: its focus handler opens the picker.
    document.getElementById(latest.id)?.focus();
    isOpen = false;
    hasUnsavedPick = false;
    latest.oncancel();
    return true;
  };

  // A drag that started in the picker can end anywhere on the page. Mithril redraws only after its own handlers.
  const onPointerUp = (): void => {
    if (!hasUnsavedPick) return;
    saveUnsavedPick();
    m.redraw();
  };

  return {
    oncreate() {
      escapeSteps.add(closeAndDrop);
      document.addEventListener("pointerup", onPointerUp);
      if (!isPickerDefined()) {
        // Without the picker the field still takes a typed hex.
        loadColorPicker().then(
          () => m.redraw(),
          (error: unknown) => {
            console.warn("The color picker did not load", error);
          },
        );
      }
    },
    onremove() {
      escapeSteps.delete(closeAndDrop);
      document.removeEventListener("pointerup", onPointerUp);
    },
    view(vnode) {
      latest = vnode.attrs;
      const {
        id,
        label,
        value,
        color,
        isSelected,
        disabled = false,
      } = vnode.attrs;
      const popoverId = `${id}-picker`;
      if (disabled) isOpen = false;
      const isShown = isOpen && isPickerDefined();
      return m(
        "div",
        {
          class: "relative",
          onfocusout: (event: FocusEvent) => {
            const field = event.currentTarget as HTMLElement;
            if (field.contains(event.relatedTarget as Node | null)) return;
            closeAndSave(vnode.attrs);
          },
        },
        [
          m("input", {
            id,
            type: "text",
            class:
              "color-hex-pill h-[34px] px-3 rounded-full type-body font-mono text-primary " +
              "placeholder:text-tertiary disabled:opacity-40" +
              (isSelected ? " is-selected" : ""),
            value,
            placeholder: "#a1b2c3",
            maxlength: 9,
            spellcheck: false,
            autocomplete: "off",
            "aria-label": label,
            "aria-haspopup": "dialog",
            "aria-expanded": isShown ? "true" : "false",
            "aria-controls": popoverId,
            size: 8,
            disabled,
            onfocus: () => {
              isOpen = true;
            },
            onclick: () => {
              isOpen = true;
            },
            oninput: (event: InputEvent) => {
              isOpen = true;
              vnode.attrs.oninput((event.target as HTMLInputElement).value);
            },
            onkeydown: (event: KeyboardEvent) => {
              if (event.key !== "Enter") return;
              event.preventDefault();
              closeAndSave(vnode.attrs);
            },
          }),
          isShown
            ? m(
                "div",
                {
                  id: popoverId,
                  role: "dialog",
                  "aria-label": "Pick a color",
                  class:
                    "color-picker-popover absolute left-0 top-full mt-2 z-20 p-3 rounded-lg " +
                    "border border-default bg-surface-primary shadow-overlay",
                  oncreate: (popover: m.VnodeDOM) => {
                    const element = popover.dom as HTMLElement;
                    const field = element.parentElement as HTMLElement;
                    placeInRoom(element, field);
                    scrollPopoverIntoView(element, field);
                    // A window resize changes the column's width without a Mithril redraw.
                    roomObserver = new ResizeObserver(() =>
                      placeInRoom(element, field),
                    );
                    roomObserver.observe(
                      clippingAncestor(field) ?? document.documentElement,
                    );
                  },
                  onremove: () => {
                    roomObserver?.disconnect();
                    roomObserver = null;
                  },
                  // A press off the sliders (the popover's padding, the gap between them) would otherwise
                  // take focus off the field and close it. The sliders focus themselves.
                  onmousedown: (event: MouseEvent) => event.preventDefault(),
                },
                m("hex-color-picker", {
                  color,
                  "oncolor-changed": (
                    event: CustomEvent<{ value: string }>,
                  ) => {
                    // A drag goes on following the pointer until it is let go, even once the picker has closed.
                    if (!isOpen) return;
                    hasUnsavedPick = true;
                    vnode.attrs.oninput(event.detail.value);
                  },
                  onkeyup: () => saveUnsavedPick(),
                }),
              )
            : null,
        ],
      );
    },
  };
}
