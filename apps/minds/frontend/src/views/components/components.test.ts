import m from "mithril";
import { describe, expect, it, vi } from "vitest";
import { Badge, formatBadgeCount } from "./Badge";
import { routeLinkAttrs } from "./route-link";
import { Button } from "./Button";
import { Card, cardClass } from "./Card";
import { Disclosure } from "./Disclosure";
import { Icon16 } from "./Icon";
import { ICONS_12, ICONS_16 } from "./icons";
import type { IconName } from "./icons";
import { Modal } from "./Modal";
import { Notice, noticeClass } from "./Notice";
import { spinnerClass } from "./Spinner";
import { PHONE_NAV_ID, navEntryClass, splitPane } from "./SplitPane";
import { statusBadgeClass } from "./StatusBadge";
import { titlebarButtonClass } from "./TitlebarButton";
import * as current from "../../platform/current";
import { getPlatform } from "../../platform/current";
import { attrsOf, collectVnodes, renderDeep, renderRoot } from "../../testing";

interface ElementVnode {
  tag: string;
  attrs: Record<string, unknown>;
}

function tokensOf(node: unknown): string[] {
  const attrs = (node as ElementVnode).attrs ?? {};
  return String(attrs.className ?? attrs.class ?? "")
    .split(/\s+/)
    .filter((token) => token !== "");
}

describe("Button", () => {
  it("renders a type=button element with the secondary md classes by default", () => {
    const root = renderRoot(Button, {}, "Save") as unknown as ElementVnode;
    expect(root.tag).toBe("button");
    expect(root.attrs.type).toBe("button");
    // mithril's hyperscript normalizes `class` into `className` on the vnode.
    expect(String(root.attrs.className)).toContain("border-default");
  });

  it("passes through undeclared HTML attributes like aria-label and disabled", () => {
    const root = renderRoot(
      Button,
      { "aria-label": "Restart", disabled: true },
      "R",
    ) as unknown as ElementVnode;
    expect(root.attrs["aria-label"]).toBe("Restart");
    expect(root.attrs.disabled).toBe(true);
    expect(root.attrs.variant).toBeUndefined();
  });
});

describe("Card", () => {
  it("builds the class list the way Card.jinja joins fragments", () => {
    expect(cardClass("row", "tight", true, "a", "mt-4")).toBe(
      "minds-card flex items-center gap-1.5 px-4 py-2 cursor-pointer hover:border-strong hover:shadow-raised no-underline text-inherit mt-4",
    );
    expect(cardClass("block", "default", false, "div", "")).toBe(
      "minds-card p-4",
    );
    expect(cardClass("block", "none", false, "div", "px-3 pt-1.5")).toBe(
      "minds-card px-3 pt-1.5",
    );
  });

  it("renders an anchor with href for as=a", () => {
    const root = renderRoot(Card, {
      as: "a" as const,
      href: "/x",
      interactive: true,
    }) as unknown as ElementVnode;
    expect(root.tag).toBe("a");
    expect(root.attrs.href).toBe("/x");
  });
});

describe("Modal", () => {
  it("bounds the card to the window and scrolls its content, not the card", () => {
    // A card sized to its content centers its overflow, putting its own title
    // and close X off the top of the screen.
    const body = m("p", "a very long explanation");
    const overlay = renderRoot(Modal, { isOpen: true }, body);
    expect(tokensOf(overlay)).toContain("modal-viewport");
    const card = (overlay.children as m.Vnode[])[0];
    expect(tokensOf(card)).toEqual(
      expect.arrayContaining(["max-h-full", "flex", "flex-col"]),
    );
    expect(tokensOf(card)).not.toContain("overflow-y-auto");
    const scroller = (card.children as m.Vnode[])[0];
    expect(tokensOf(scroller)).toEqual(
      expect.arrayContaining(["overflow-y-auto", "min-h-0"]),
    );
    expect(scroller.children).toContain(body);
  });

  it("pads the scroller rather than the card, so overflow clips at the card edge", () => {
    // Content that overflows must reach the card's own bottom edge, not stop a
    // padding's width above it.
    const overlay = renderRoot(Modal, { isOpen: true }, m("p", "body"));
    const card = (overlay.children as m.Vnode[])[0];
    expect(tokensOf(card)).toContain("overflow-hidden");
    expect(tokensOf(card)).not.toContain("p-6");
    const scroller = (card.children as m.Vnode[])[0];
    expect(tokensOf(scroller)).toContain("p-6");
  });

  it("dims over the titlebar rather than stopping at it", () => {
    // The titlebar is z-100, so a backdrop below that leaves the top strip
    // undimmed. style.css pairs this z with no-drag on .modal-viewport.
    const overlay = renderRoot(Modal, { isOpen: true }, m("p", "body"));
    expect(tokensOf(overlay)).toContain("z-[110]");
    expect(tokensOf(overlay)).toContain("inset-0");
  });

  it("closes on a backdrop click but not on a press that crossed the card's edge", () => {
    // A press and release on different elements end with a `click` whose
    // target is their common ancestor, the backdrop: dragging a text selection
    // out of the card used to dismiss the dialog the user was copying an error
    // from. The sequences below are the ones a browser fires.
    const onClose = vi.fn();
    const overlay = renderRoot(Modal, { isOpen: true, onClose }, m("p", "body"));
    const backdrop = {} as EventTarget;
    const card = {} as EventTarget;
    const handlers = attrsOf(overlay) as Record<string, (event: MouseEvent) => void>;
    const press = (pressTarget: EventTarget, releaseTarget: EventTarget): void => {
      handlers.onmousedown({ target: pressTarget, currentTarget: backdrop } as MouseEvent);
      handlers.onmouseup({ target: releaseTarget, currentTarget: backdrop } as MouseEvent);
      const clickTarget = pressTarget === releaseTarget ? pressTarget : backdrop;
      handlers.onclick({ target: clickTarget, currentTarget: backdrop } as MouseEvent);
    };

    press(card, backdrop);
    expect(onClose).not.toHaveBeenCalled();

    press(backdrop, card);
    expect(onClose).not.toHaveBeenCalled();

    press(card, card);
    expect(onClose).not.toHaveBeenCalled();

    // A right-click on the dim fires no click, so its press and release are still
    // on record when a keyboard click on a control in the card bubbles up.
    handlers.onmousedown({ target: backdrop, currentTarget: backdrop } as MouseEvent);
    handlers.onmouseup({ target: backdrop, currentTarget: backdrop } as MouseEvent);
    handlers.onclick({ target: card, currentTarget: backdrop } as MouseEvent);
    expect(onClose).not.toHaveBeenCalled();

    press(backdrop, backdrop);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("gives the card exactly the caller's width, and only one", () => {
    // Two max-w-* utilities on one card are decided by their order in the
    // generated stylesheet, not by the caller: .max-w-sm follows .max-w-md
    // there, so a wide modal asking for md silently rendered at sm.
    const card = (
      renderRoot(Modal, { isOpen: true, size: "xl" as const })
        .children as m.Vnode[]
    )[0];
    const widths = tokensOf(card).filter((token) => token.startsWith("max-w-"));
    expect(widths).toEqual(["max-w-xl"]);
  });
});

describe("Badge", () => {
  it("caps counts above 99 at 99+", () => {
    expect(formatBadgeCount(99)).toBe("99");
    expect(formatBadgeCount(100)).toBe("99+");
  });

  it("renders the bare dot when no count is given", () => {
    const root = renderRoot(Badge, {}) as unknown as ElementVnode;
    expect(String(root.attrs.className)).toContain("w-2 h-2 rounded-full");
  });

  it("is a perfect circle for a single digit", () => {
    const root = renderRoot(Badge, { count: 7 }) as unknown as ElementVnode;
    const className = String(root.attrs.className);
    expect(className).toContain("w-[14px]");
    expect(className).toContain("h-[14px]");
    expect(className).not.toContain("min-w-[16px]");
  });

  it("widens into a pill once the count needs two or more characters", () => {
    for (const count of [10, 99, 100]) {
      const root = renderRoot(Badge, { count }) as unknown as ElementVnode;
      const className = String(root.attrs.className);
      expect(className).toContain("min-w-[16px]");
      expect(className).toContain("px-1");
      expect(className).not.toContain("w-[14px]");
    }
  });
});

describe("class builders keep the legacy recipes", () => {
  it("statusBadgeClass is the design system's badge, tinted by its variant", () => {
    expect(statusBadgeClass("neutral", "")).toContain("rounded-md");
    expect(statusBadgeClass("error", "")).toContain("--c-important-surface");
  });

  it("noticeClass carries the semantic surface tint", () => {
    expect(noticeClass("warn")).toContain("--c-warning-surface");
  });

  it("Notice keeps the recipe classes when a caller adds spacing via extra", () => {
    const root = renderRoot(
      Notice,
      { extra: "mb-4" },
      "hello",
    ) as unknown as ElementVnode;
    const className = String(root.attrs.className);
    // The full notice recipe survives (extra APPENDS; it must never replace
    // the recipe the way a passthrough `class:` attr would).
    for (const recipePart of noticeClass("info").split(" ")) {
      expect(className).toContain(recipePart);
    }
    expect(className).toContain("mb-4");
  });

  it("a caller-supplied class never clobbers the computed recipe", () => {
    // splitAttrs drops class/className from the passthrough: spreading the
    // passthrough after the computed class would otherwise let one stray
    // `class:` replace a component's entire recipe (the bug that shipped
    // twice as unstyled Notices).
    const root = renderRoot(
      Notice,
      { class: "mb-4" },
      "hello",
    ) as unknown as ElementVnode;
    const className = String(root.attrs.className);
    for (const recipePart of noticeClass("info").split(" ")) {
      expect(className).toContain(recipePart);
    }
  });

  it("spinnerClass swaps tone classes", () => {
    expect(spinnerClass("sm", "accent", "")).toContain("spinner-accent");
    expect(spinnerClass("md", "inverse", "")).toContain("spinner-inverse");
    expect(spinnerClass("lg", "default", "")).not.toContain("spinner-accent");
  });

  it("titlebarButtonClass renders control geometry for window controls", () => {
    expect(titlebarButtonClass("control", "danger", "")).toContain(
      "w-9 h-(--titlebar-height)",
    );
    expect(titlebarButtonClass("control", "danger", "")).toContain(
      "titlebar-btn-danger",
    );
  });
});

describe("splitPane", () => {
  /** The nav column and the panel column, in that order. */
  function columnsOf(row: m.Vnode): ElementVnode[] {
    return row.children as unknown as ElementVnode[];
  }

  it("scrolls each column on its own rather than the pane as a whole", () => {
    // The reason this component exists: one scroller around both columns takes
    // the section list off the top with the panel it is meant to stay beside.
    const row = splitPane({
      navLabel: "Sections",
      nav: "entries",
      content: "panel",
    }) as m.Vnode;
    expect(tokensOf(row)).toEqual(
      expect.arrayContaining(["flex", "flex-1", "min-h-0"]),
    );
    expect(tokensOf(row)).not.toContain("overflow-y-auto");
    for (const column of columnsOf(row)) {
      expect(tokensOf(column)).toEqual(
        expect.arrayContaining(["overflow-y-auto", "min-h-0"]),
      );
    }
  });

  it("labels the nav and keeps its entries in real child position", () => {
    // Children, not attrs: a nav handed to a component through an attr would
    // sit outside every vnode.children walk, the call-site tests included.
    const entry = m("button", { "data-entry": "one" });
    const row = splitPane({
      navLabel: "Settings sections",
      nav: entry,
      content: "panel",
    }) as m.Vnode;
    const [nav, content] = columnsOf(row);
    expect((nav as unknown as { tag: string }).tag).toBe("nav");
    expect(nav.attrs["aria-label"]).toBe("Settings sections");
    expect((nav as unknown as m.Vnode).children).toContain(entry);
    expect(tokensOf(content)).toContain("flex-1");
  });

  it("folds the nav into one line on a phone, over a panel that scrolls on its own", () => {
    const entry = m("button", { "data-entry": "one" });
    const head = m("select", { "data-head": "picker" });
    let toggles = 0;
    const pane = (isOpen: boolean): m.Vnode =>
      splitPane({
        navLabel: "Settings sections",
        nav: entry,
        content: "panel",
        phoneNav: { head, summary: "General", isOpen, onToggle: () => (toggles += 1) },
      }) as m.Vnode;

    const [headBox, fold, content] = pane(false).children as unknown as ElementVnode[];
    expect(tokensOf(pane(false))).toEqual(expect.arrayContaining(["flex", "flex-col", "flex-1", "min-h-0"]));
    // The picker stays in view above the fold, whether or not the entries are.
    expect((headBox as unknown as m.Vnode).children).toContain(head);
    expect(fold.attrs).toMatchObject({ id: PHONE_NAV_ID, isOpen: false, summary: "General" });
    expect(tokensOf(content)).toEqual(expect.arrayContaining(["flex-1", "min-h-0", "overflow-y-auto"]));

    // The entries are the fold's panel, under the nav's own label.
    const nav = (fold as unknown as m.Vnode).children as unknown as ElementVnode[];
    expect((nav[0] as unknown as { tag: string }).tag).toBe("nav");
    expect(nav[0].attrs["aria-label"]).toBe("Settings sections");
    expect((nav[0] as unknown as m.Vnode).children).toContain(entry);

    // Choosing an entry folds the list again; a picker among the entries is not a choice of one.
    const choose = nav[0].attrs.onclick as (event: unknown) => void;
    choose({ target: { closest: (selector: string) => (selector === "button, a" ? {} : null) } });
    expect(toggles).toBe(1);
    choose({ target: { closest: () => null } });
    expect(toggles).toBe(1);
  });

  it("appends extra classes as whole literals the Tailwind scan can see", () => {
    const row = splitPane({
      navLabel: "Sections",
      nav: null,
      content: null,
      extra: "mt-8",
      contentExtra: "flex flex-col",
    }) as m.Vnode;
    expect(tokensOf(row)).toContain("mt-8");
    expect(tokensOf(columnsOf(row)[1])).toEqual(
      expect.arrayContaining(["flex", "flex-col", "overflow-y-auto"]),
    );
  });

  it("fills and bolds the selected nav entry only", () => {
    expect(navEntryClass(true)).toContain("bg-fill-hover font-semibold");
    expect(navEntryClass(false)).not.toContain("font-semibold");
    // The unselected recipe survives intact underneath the selected one.
    for (const part of navEntryClass(false).split(" ")) {
      expect(navEntryClass(true)).toContain(part);
    }
  });
});

describe("routeLinkAttrs", () => {
  it("keeps the real href but routes the click through the router", () => {
    // With m.route.prefix = "" a bare internal href would trigger a full
    // document reload; the helper's onclick must intercept it instead.
    const attrs = routeLinkAttrs("/workspaces/destroyed");
    expect(attrs.href).toBe("/workspaces/destroyed");
    const routeSet = vi
      .spyOn(m.route, "set")
      .mockImplementation(() => undefined);
    const preventDefault = vi.fn();
    (attrs.onclick as (event: { preventDefault(): void }) => void)({
      preventDefault,
    });
    expect(preventDefault).toHaveBeenCalledOnce();
    expect(routeSet).toHaveBeenCalledWith("/workspaces/destroyed");
    routeSet.mockRestore();
  });

  it("carries the path the platform's page is served under in the href, and hands the router the route without it", () => {
    const platform = getPlatform();
    const underBase = Object.create(platform, {
      routePrefix: { value: "/web" },
    }) as typeof platform;
    const served = vi.spyOn(current, "getPlatform").mockReturnValue(underBase);
    const routeSet = vi
      .spyOn(m.route, "set")
      .mockImplementation(() => undefined);

    const attrs = routeLinkAttrs("/workspaces/destroyed");
    (attrs.onclick as (event: { preventDefault(): void }) => void)({
      preventDefault: () => undefined,
    });

    expect(attrs.href).toBe("/web/workspaces/destroyed");
    expect(routeSet).toHaveBeenCalledWith("/workspaces/destroyed");
    routeSet.mockRestore();
    served.mockRestore();
  });
});

describe("icon catalogs", () => {
  it("ports the full 16px set including the titlebar glyphs", () => {
    const names: IconName[] = [
      "menu",
      "home",
      "inbox",
      "bell",
      "bug",
      "user-plus",
      "settings",
      "close",
      "check",
      "chevron-down",
    ];
    for (const name of names) {
      expect(ICONS_16[name], name).toBeTruthy();
    }
  });

  it("has every 16px glyph paint itself, since the shell around it adds no fill or stroke", () => {
    for (const [name, markup] of Object.entries(ICONS_16)) {
      const shapes = markup.match(/<(path|rect|circle)\b[^>]*>/g) ?? [];
      expect(shapes.length, name).toBeGreaterThan(0);
      const isInPaintedGroup = /^<g [^>]*(fill|stroke)="currentColor"/.test(markup);
      for (const shape of shapes) {
        expect(
          isInPaintedGroup || /(fill|stroke)="currentColor"/.test(shape),
          `${name}: ${shape.slice(0, 40)}`,
        ).toBe(true);
      }
    }
  });

  it("draws a 16px glyph in a shell with no paint of its own", () => {
    const drawn = renderRoot(Icon16, { name: "check" });
    expect(attrsOf(drawn).viewBox).toBe("0 0 16 16");
    expect(attrsOf(drawn).fill).toBe("none");
    expect(attrsOf(drawn).stroke).toBeUndefined();
  });

  it("ports the three 12px window-control glyphs", () => {
    expect(Object.keys(ICONS_12).sort()).toEqual([
      "close",
      "maximize",
      "minimize",
    ]);
  });
});

describe("Disclosure", () => {
  interface Attrs {
    id: string;
    isOpen: boolean;
    onToggle: () => void;
    summary: m.Children;
    markerStartAtMs?: number;
    markerFadeMs?: number;
  }

  /** The marker, the summary and the detail, found by what they are rather
   * than by where they sit: the dress and the behaviour are separate
   * components now, so the shape between them is not this test's business. */
  function partsOf(attrs: Omit<Attrs, "id">): {
    marker: m.Vnode;
    summary: m.Vnode;
    detail: m.Vnode | null;
  } {
    const root = renderDeep(
      renderRoot(Disclosure, { id: "a-point", ...attrs }, "the explanation"),
    );
    const nodes = collectVnodes(root);
    const trigger = nodes.find(
      (vnode) => attrsOf(vnode).id === "a-point-trigger",
    ) as unknown as m.Vnode;
    const [marker, summary] = trigger.children as m.Vnode[];
    const detail = nodes.find(
      (vnode) => attrsOf(vnode).id === "a-point-panel",
    ) as unknown as m.Vnode | undefined;
    return { marker, summary, detail: detail ?? null };
  }

  it("leaves the marker uncolored so it follows the row it introduces", () => {
    // The row is text-primary and turns accent on hover; a marker with a color
    // of its own would sit a shade apart and stay put through the hover.
    const { marker } = partsOf({
      isOpen: false,
      onToggle: () => undefined,
      summary: "a point",
    });
    // Rendered through, so the icon is its drawn svg rather than an Icon16
    // vnode carrying a name.
    const drawn = collectVnodes(marker).find(
      (vnode) => vnode.children === ICONS_16["chevron-right"],
    );
    expect(drawn).toBeDefined();
    expect(tokensOf(marker)).not.toContain("text-tertiary");
    expect(tokensOf(marker).some((token) => token.startsWith("text-"))).toBe(
      false,
    );
  });

  it("opens the detail flush with the summary, under a fixed-width marker", () => {
    // The marker's column is as wide as the detail's indent less the row's
    // gap, so a narrow glyph does not leave the detail indented past its label.
    const { marker, detail } = partsOf({
      isOpen: true,
      onToggle: () => undefined,
      summary: "a point",
    });
    expect(tokensOf(marker)).toContain("w-4");
    expect(tokensOf(detail)).toContain("ml-6");
  });

  it("turns the marker and emphasizes the line when open", () => {
    const closed = partsOf({
      isOpen: false,
      onToggle: () => undefined,
      summary: "a point",
    });
    expect(tokensOf(closed.marker)).not.toContain("rotate-90");
    expect(tokensOf(closed.summary)).not.toContain("font-bold");
    expect(closed.detail).toBeNull();

    const open = partsOf({
      isOpen: true,
      onToggle: () => undefined,
      summary: "a point",
    });
    expect(tokensOf(open.marker)).toContain("rotate-90");
    expect(tokensOf(open.summary)).toContain("font-bold");
    expect(tokensOf(open.detail)).toContain("text-primary");
  });

  it("fades the marker in with its line when the summary streams", () => {
    // Otherwise every chevron stands there at once, in front of rows whose
    // labels have yet to type themselves in underneath.
    const { marker } = partsOf({
      isOpen: false,
      onToggle: () => undefined,
      summary: "a point",
      markerStartAtMs: 900,
      markerFadeMs: 70,
    });
    expect(tokensOf(marker)).toContain("start-char");
    expect(String((marker.attrs as Record<string, unknown>).style)).toContain(
      "--start-char-delay: 900ms",
    );
  });
});
