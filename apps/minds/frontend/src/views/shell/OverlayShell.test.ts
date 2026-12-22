import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createEmptyStores } from "../../models/boot";
import type { AnyVnode, StubRect } from "../../testing";
import {
  allText,
  attrsOf,
  byId,
  classTokensOf,
  collectVnodes,
  renderRoot,
  required,
  stubTitlebarRects,
} from "../../testing";
import { DialogCloseButton } from "../components/Modal";
import { OverlayBackdrop } from "./OverlayBackdrop";
import type { OverlayShellAttrs } from "./OverlayShell";
import { ANCHORED_CARD_CLASS, OverlayShell } from "./OverlayShell";
import type { RaisedTitlebarIconsAttrs } from "./RaisedTitlebarIcons";
import { RaisedTitlebarIcons } from "./RaisedTitlebarIcons";
import { ShellState } from "./shell-state";
import { setPhoneLayoutForTests } from "./phone";

const WINDOW_WIDTH = 1000;

afterEach(() => {
  setPhoneLayoutForTests(null);
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const BELL_RECT: StubRect = { left: 860, top: 8, width: 28, height: 28 };
const BUG_RECT: StubRect = { left: 892, top: 8, width: 28, height: 28 };
const GEAR_RECT: StubRect = { left: 924, top: 8, width: 28, height: 28 };
const RIGHT_HAND_BUTTONS: Record<string, StubRect> = {
  "notifications-toggle": BELL_RECT,
  "help-toggle": BUG_RECT,
  "settings-btn": GEAR_RECT,
};

/** A button nearer the window's right edge than the gutter a flyout keeps from it. */
const FLUSH_RECT: StubRect = { left: WINDOW_WIDTH - 30, top: 8, width: 28, height: 28 };
/** Where a flyout under `FLUSH_RECT` hangs: the gutter in from the window's right edge, not on the button's. */
const HUNG_FROM_FLUSH = "position: fixed; top: 36px; right: 8px; max-width: calc(100% - 16px)";

/** The style that hangs a flyout from `button`'s bottom edge with its right edge on the button's, and keeps
 * its left edge a gutter inside the window. */
function hungFrom(button: StubRect): string {
  const rightPx = WINDOW_WIDTH - (button.left + button.width);
  return `position: fixed; top: ${button.top + button.height}px; right: ${rightPx}px; max-width: calc(100% - ${rightPx + 8}px)`;
}

/** A window `WINDOW_WIDTH` wide whose titlebar shows `rects`' buttons, and nothing else. */
function stubTitlebar(rects: Record<string, StubRect>): void {
  vi.stubGlobal("window", { innerWidth: WINDOW_WIDTH });
  stubTitlebarRects(rects);
}

/** The overlay as it first draws over `titlebar`, with every vnode it returned. */
function renderOverlay(
  titlebar: Record<string, StubRect>,
  overrides: Partial<OverlayShellAttrs>,
): { nodes: AnyVnode[]; shell: ShellState; dismissals: () => number } {
  stubTitlebar(titlebar);
  const shell = new ShellState(createEmptyStores());
  let dismissals = 0;
  const attrs: OverlayShellAttrs = {
    shell,
    placement: "anchored",
    selected: "settings",
    panelId: "the-panel",
    backdropId: "the-backdrop",
    cardClass: ANCHORED_CARD_CLASS,
    bodyClass: "the-body",
    onDismiss: () => (dismissals += 1),
    ...overrides,
  };
  const root = renderRoot(OverlayShell, attrs, m("p#the-content", "content"));
  return { nodes: collectVnodes(root), shell, dismissals: () => dismissals };
}

function card(nodes: AnyVnode[]): AnyVnode {
  return required(byId(nodes, "the-panel"));
}

function closeButton(nodes: AnyVnode[]): AnyVnode | undefined {
  return nodes.find((vnode) => vnode.tag === DialogCloseButton);
}

function strip(nodes: AnyVnode[]): AnyVnode | undefined {
  return nodes.find((vnode) => vnode.tag === RaisedTitlebarIcons);
}

/** The full-window layer the card sits in: it centers a centered card, and only holds an anchored one. */
function region(nodes: AnyVnode[]): AnyVnode {
  return required(nodes.find((vnode) => Array.isArray(vnode.children) && vnode.children.includes(card(nodes))));
}

describe("OverlayShell as a centered card", () => {
  it("has a close X that dismisses it, raises no strip, and sits in the middle of the window", () => {
    const { nodes, dismissals } = renderOverlay(RIGHT_HAND_BUTTONS, {
      placement: "centered",
      selected: null,
      closeButtonId: "the-close",
      closeLabel: "Close the request",
    });

    const close = required(closeButton(nodes));
    expect(attrsOf(close).id).toBe("the-close");
    expect(attrsOf(close)["aria-label"]).toBe("Close the request");
    expect(attrsOf(close)["data-tooltip"]).toBe("Close the request");
    (attrsOf(close).onClose as () => void)();
    expect(dismissals()).toBe(1);

    expect(strip(nodes)).toBeUndefined();
    expect(attrsOf(card(nodes)).style).toBeUndefined();
    expect(classTokensOf(region(nodes))).toEqual(expect.arrayContaining(["items-center", "justify-center"]));
    expect(byId(nodes, "the-content")).toBeDefined();
  });

  it("leaves the close X its plain label when the surface names none", () => {
    const { nodes } = renderOverlay(RIGHT_HAND_BUTTONS, { placement: "centered", selected: null });

    const close = required(closeButton(nodes));
    expect(attrsOf(close)["aria-label"]).toBeUndefined();
    expect(attrsOf(close)["data-tooltip"]).toBeUndefined();
  });
});

describe("OverlayShell as an anchored flyout", () => {
  it("hangs from its button's bottom edge, right-aligned to it, with no close X", () => {
    const { nodes } = renderOverlay(RIGHT_HAND_BUTTONS, { selected: "settings" });

    // It is put away by its own button, by Escape, or by a click on the dimmed window.
    expect(closeButton(nodes)).toBeUndefined();
    const flyout = card(nodes);
    expect(attrsOf(flyout).style).toBe(hungFrom(GEAR_RECT));
    // Square where it joins its raised button.
    expect(classTokensOf(flyout)).toContain("rounded-tr-none");
    expect(classTokensOf(region(nodes))).not.toContain("items-center");
  });

  it("raises the strip with its own button selected, which dismisses it or switches flyouts through the shell", () => {
    const { nodes, shell, dismissals } = renderOverlay(RIGHT_HAND_BUTTONS, { selected: "settings" });
    const openHelp = vi.spyOn(shell, "openHelp").mockImplementation(() => undefined);
    const switchToWorkspaceSwitcher = vi.spyOn(shell, "switchToWorkspaceSwitcher").mockImplementation(() => undefined);

    const attrs = attrsOf(required(strip(nodes))) as unknown as RaisedTitlebarIconsAttrs;
    expect(attrs.selected).toBe("settings");
    expect(attrs.shell).toBe(shell);
    attrs.onSelect("help");
    attrs.onSelect("workspace");
    expect(openHelp).toHaveBeenCalledTimes(1);
    expect(switchToWorkspaceSwitcher).toHaveBeenCalledTimes(1);

    attrs.onDismiss();
    expect(dismissals()).toBe(1);
  });

  it("paints the card before the strip, so the card's shadow never falls on the raised buttons", () => {
    const { nodes } = renderOverlay(RIGHT_HAND_BUTTONS, { selected: "settings" });

    expect(nodes.indexOf(card(nodes))).toBeLessThan(nodes.indexOf(required(strip(nodes))));
  });

  it("right-aligns to the button `alignTo` names, so two flyouts that share a box do not move it", () => {
    // The feed and Report a bug both align to the bug button, the rightmost of the pair.
    const expectedStyle = hungFrom(BUG_RECT);

    const feed = renderOverlay(RIGHT_HAND_BUTTONS, { selected: "notifications", alignTo: "help" }).nodes;
    expect(attrsOf(card(feed)).style).toBe(expectedStyle);
    // The button above that corner is not the selected one, so there is nothing to join: it stays round.
    expect(classTokensOf(card(feed))).not.toContain("rounded-tr-none");
    expect((attrsOf(required(strip(feed))) as unknown as RaisedTitlebarIconsAttrs).selected).toBe("notifications");

    const help = renderOverlay(RIGHT_HAND_BUTTONS, { selected: "help", alignTo: "help" }).nodes;
    expect(attrsOf(card(help)).style).toBe(expectedStyle);
    expect(classTokensOf(card(help))).toContain("rounded-tr-none");
  });

  it("keeps a gutter from the window's right edge under a button flush against it", () => {
    const { nodes } = renderOverlay({ "settings-btn": FLUSH_RECT }, { selected: "settings" });

    expect(attrsOf(card(nodes)).style).toBe(HUNG_FROM_FLUSH);
  });

  it("is no wider than the room to the left of its button, so a narrow window narrows it instead of cutting it off", () => {
    const { nodes } = renderOverlay(RIGHT_HAND_BUTTONS, { selected: "notifications" });

    // The bell's right edge is 112px from the window's, and a gutter is kept at the left.
    expect(attrsOf(card(nodes)).style).toBe("position: fixed; top: 36px; right: 112px; max-width: calc(100% - 120px)");
  });

  it("falls back to the middle of the window when its button has no rect, rather than drawing at a guessed one", () => {
    // A cold-start deep link draws before the titlebar has; a hidden button measures at nothing.
    const absent = renderOverlay({ "help-toggle": BUG_RECT }, { selected: "settings" }).nodes;
    const hidden = renderOverlay(
      { "settings-btn": { left: 0, top: 0, width: 0, height: 0 } },
      { selected: "settings" },
    ).nodes;

    for (const nodes of [absent, hidden]) {
      expect(attrsOf(card(nodes)).style).toBeUndefined();
      expect(classTokensOf(card(nodes))).not.toContain("rounded-tr-none");
      expect(classTokensOf(region(nodes))).toEqual(expect.arrayContaining(["items-center", "justify-center"]));
      // With no button of its own to be put away by (a phone's bar keeps none), it has the close X.
      expect(closeButton(nodes)).toBeDefined();
      // Still a flyout: the strip is asked for, and takes over once the bar can be measured.
      expect((attrsOf(required(strip(nodes))) as unknown as RaisedTitlebarIconsAttrs).selected).toBe("settings");
    }
  });

  it("hangs from its own button where the bar draws none for `alignTo`", () => {
    // A bar with no Report a bug: the feed has only its bell to hang from.
    const { nodes } = renderOverlay(
      { "notifications-toggle": BELL_RECT, "settings-btn": GEAR_RECT },
      { selected: "notifications", alignTo: "help" },
    );

    const flyout = card(nodes);
    expect(attrsOf(flyout).style).toBe(hungFrom(BELL_RECT));
    // The button above that corner is its own, so the two join.
    expect(classTokensOf(flyout)).toContain("rounded-tr-none");
    expect(classTokensOf(region(nodes))).not.toContain("items-center");
    expect(closeButton(nodes)).toBeUndefined();
    expect((attrsOf(required(strip(nodes))) as unknown as RaisedTitlebarIconsAttrs).selected).toBe("notifications");
  });

  it("keeps the gutter under its own button too, where that one is flush against the window's right edge", () => {
    const { nodes } = renderOverlay(
      { "notifications-toggle": FLUSH_RECT },
      { selected: "notifications", alignTo: "help" },
    );

    expect(attrsOf(card(nodes)).style).toBe(HUNG_FROM_FLUSH);
  });

  it("falls back to the middle of the window only when the bar draws neither the `alignTo` button nor its own", () => {
    const { nodes } = renderOverlay({ "settings-btn": GEAR_RECT }, { selected: "notifications", alignTo: "help" });

    expect(attrsOf(card(nodes)).style).toBeUndefined();
    expect(classTokensOf(region(nodes))).toEqual(expect.arrayContaining(["items-center", "justify-center"]));
  });
});

/** The phone's Close control: a button that says the word, beside the X. */
function phoneClose(nodes: AnyVnode[]): AnyVnode | undefined {
  return nodes.find((vnode) => vnode.tag === "button" && allText(vnode).includes("Close"));
}

describe("OverlayShell as a phone's card", () => {
  // A phone's bar keeps the flyouts' buttons in its More menu, so none has a rect.
  const PHONE_BAR: Record<string, StubRect> = {};

  it("draws each flyout in the one phone box, replacing the box its caller asks for", () => {
    setPhoneLayoutForTests(true);
    for (const selected of ["settings", "notifications", "help"] as const) {
      const { nodes } = renderOverlay(PHONE_BAR, { selected, cardClass: "w-[880px] h-[660px]" });

      const tokens = classTokensOf(card(nodes));
      expect(tokens).toEqual(
        expect.arrayContaining([
          "w-full",
          "h-[min(75%,calc(100%-var(--titlebar-height)-16px))]",
          // Centered top to bottom, except that the top keeps at least 8px under the bar, as on a short landscape phone.
          "relative",
          "top-[max(12.5%,calc(var(--titlebar-height)+8px))]",
          "rounded-xl",
        ]),
      );
      expect(tokens).not.toContain("w-[880px]");
      expect(tokens).not.toContain("rounded-tr-none");
      expect(attrsOf(card(nodes)).style).toBeUndefined();
      // 8px from the window's sides; the card's own top places it.
      const regionTokens = classTokensOf(region(nodes));
      expect(regionTokens).toContain("px-2");
      expect(regionTokens).not.toContain("items-center");
    }
  });

  it("is put away by a Close button that says so, keeping the surface's own name and id", () => {
    setPhoneLayoutForTests(true);
    const { nodes, dismissals } = renderOverlay(PHONE_BAR, {
      selected: "settings",
      closeButtonId: "the-close",
      closeLabel: "Close sharing",
    });

    expect(closeButton(nodes)).toBeUndefined();
    const close = required(phoneClose(nodes));
    expect(attrsOf(close).id).toBe("the-close");
    expect(attrsOf(close)["aria-label"]).toBe("Close sharing");
    (attrsOf(close).onclick as () => void)();
    expect(dismissals()).toBe(1);

    const plain = renderOverlay(PHONE_BAR, { selected: "help" }).nodes;
    expect(attrsOf(required(phoneClose(plain)))["aria-label"]).toBe("Close");
  });

  it("raises no strip, since the bar has no button for it to stand in for", () => {
    setPhoneLayoutForTests(true);
    const { nodes } = renderOverlay(PHONE_BAR, { selected: "notifications" });

    expect(strip(nodes)).toBeUndefined();
  });

  it("leaves a phone's centered cards as they are", () => {
    setPhoneLayoutForTests(true);
    const { nodes } = renderOverlay(PHONE_BAR, { placement: "centered", selected: null, cardClass: "w-[460px]" });

    expect(classTokensOf(card(nodes))).toContain("w-[460px]");
    expect(closeButton(nodes)).toBeDefined();
    expect(phoneClose(nodes)).toBeUndefined();
  });
});

describe("OverlayShell's backdrop", () => {
  it("dims the whole window, the bar included, and dismisses on a click", () => {
    const { nodes, dismissals } = renderOverlay(RIGHT_HAND_BUTTONS, { selected: "settings" });

    const backdrop = required(nodes.find((vnode) => vnode.tag === OverlayBackdrop));
    expect(attrsOf(backdrop).backdropId).toBe("the-backdrop");
    expect(attrsOf(backdrop).fullWindow).toBe(true);
    (attrsOf(backdrop).onDismiss as () => void)();
    expect(dismissals()).toBe(1);
  });
});
