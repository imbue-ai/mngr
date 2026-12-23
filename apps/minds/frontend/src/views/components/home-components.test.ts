import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { monogramColor } from "../../models/monogram";
import { allText, attrsOf, classTokensOf, classesOf, collectVnodes, renderRoot, required, withAttr } from "../../testing";
import { Avatar } from "./Avatar";
import { CardMenu, cardMenuOverhangPx, cardMenuPlacement } from "./CardMenu";
import { HomeAppIcon } from "./HomeAppIcon";
import { HomeBadge, homeBadgeClass } from "./HomeBadge";
import { MonogramTile } from "./MonogramTile";
import { TabStrip } from "./TabStrip";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("TabStrip", () => {
  it("marks the selected pill, counts a waiting tab in orange, and selects on a click", () => {
    const onSelect = vi.fn();
    const rendered = renderRoot(
      TabStrip,
      {
        tabs: [
          { id: "workspaces", label: "Workspaces" },
          { id: "invitations", label: "Invitations", count: 2 },
        ],
        selected: "workspaces",
        onSelect,
        label: "Home",
      },
    );
    const tabs = withAttr(rendered, "data-home-tab");
    expect(tabs.map((tab) => [attrsOf(tab)["data-home-tab"], attrsOf(tab)["aria-selected"]])).toEqual([
      ["workspaces", "true"],
      ["invitations", "false"],
    ]);
    // The chosen tab is filled in the tab-chosen color: a transparent background
    // on it too would win in the stylesheet and leave it unfilled.
    expect(classesOf(tabs[0])).toContain("bg-tab-chosen");
    expect(classesOf(tabs[0])).not.toContain("bg-transparent");
    expect(classesOf(tabs[1])).toContain("bg-transparent");
    expect(attrsOf(required(withAttr(rendered, "data-tab-count")[0]))["data-tab-count"]).toBe("2");
    (attrsOf(tabs[1]).onclick as () => void)();
    expect(onSelect).toHaveBeenCalledWith("invitations");
  });
});

describe("HomeBadge", () => {
  it("wears one of the three tones, each the design system's badge over the theme's surface", () => {
    expect(homeBadgeClass("alarm", "")).toContain("badge-chip--alarm");
    expect(homeBadgeClass("warn", "")).toContain("badge-chip--warn");
    expect(homeBadgeClass("neutral", "")).toContain("badge-chip");
    expect(homeBadgeClass("neutral", "")).toContain("rounded-md");
    const rendered = renderRoot(HomeBadge, { tone: "neutral", isSpinning: true }, "Starting…");
    expect(attrsOf(rendered)["data-badge-tone"]).toBe("neutral");
    expect(allText(rendered)).toContain("Starting…");
    expect(collectVnodes(rendered).some((v) => typeof v.tag === "function")).toBe(true);
  });
});

describe("Avatar", () => {
  it("draws the picture when there is one, else a monogram of the label", () => {
    const picture = renderRoot(Avatar, { src: "https://example.com/p.png", label: "Owen", size: 16 });
    expect(picture.tag).toBe("img");
    expect(attrsOf(picture)["data-avatar-for"]).toBe("Owen");
    const monogram = renderRoot(Avatar, { src: null, label: "Owen" });
    expect(monogram.tag).toBe("span");
    expect(allText(monogram)).toBe("O");
  });

  it("draws a picture and a monogram at the account card's 64px, the letter half as tall", () => {
    const picture = renderRoot(Avatar, { src: "https://example.com/p.png", label: "Owen", size: 64 });
    expect(attrsOf(picture).style).toBe("width: 64px; height: 64px;");

    const monogram = renderRoot(Avatar, { src: "", label: "Owen", size: 64 });
    expect(monogram.tag).toBe("span");
    expect(String(attrsOf(monogram).style)).toContain("width: 64px; height: 64px;");
    expect(String(attrsOf(monogram).style)).toContain("font-size: 32px;");
  });

  /** One avatar drawn again and again, as a mounted one is: which picture failed is the instance's to remember. */
  function mountedAvatar(): (src: string | null) => m.Vnode {
    const instance = Avatar() as unknown as m.Component;
    return (src) =>
      (instance.view as unknown as (vnode: m.Vnode) => m.Vnode).call(
        instance,
        m(instance, { src, label: "Owen", size: 64 } as m.Attributes) as m.Vnode,
      );
  }

  it("falls back to the monogram when the picture fails to load, until another picture is named", () => {
    const draw = mountedAvatar();
    const gone = "https://example.com/gone.png";

    const picture = draw(gone);
    expect(picture.tag).toBe("img");
    (attrsOf(picture).onerror as () => void)();

    const fallback = draw(gone);
    expect(fallback.tag).toBe("span");
    expect(allText(fallback)).toBe("O");
    expect(attrsOf(fallback)["data-avatar-for"]).toBe("Owen");

    // A new picture gets its own chance to load, and the one that failed stays a monogram.
    expect(draw("https://example.com/new.png").tag).toBe("img");
    expect(draw(gone).tag).toBe("span");
  });

  it("keeps the monogram of one avatar's failed picture to that avatar", () => {
    const failed = mountedAvatar();
    const src = "https://example.com/p.png";
    (attrsOf(failed(src)).onerror as () => void)();

    expect(failed(src).tag).toBe("span");
    expect(mountedAvatar()(src).tag).toBe("img");
  });
});

describe("MonogramTile", () => {
  it("wears the name's letters on the name's colour, in the classes it is given", () => {
    const tile = renderRoot(MonogramTile, { name: "Trip Planner", extra: "size-10" });
    expect(attrsOf(tile)["data-monogram"]).toBe("TP");
    expect(allText(tile)).toBe("TP");
    expect(classesOf(tile)).toContain("size-10");
    expect(attrsOf(tile).style).toBe(`background-color: ${monogramColor("Trip Planner")};`);
  });
});

describe("HomeAppIcon", () => {
  it("draws the served icon, or a monogram tile, with the owner's face and the From tooltip for a shared app", () => {
    const onOpen = vi.fn();
    const served = renderRoot(HomeAppIcon, {
      name: "Reading List",
      subtitle: "alpha",
      iconUrl: "/icon.svg?v=1",
      onOpen,
    });
    expect(collectVnodes(served).some((v) => v.tag === "img" && attrsOf(v).src === "/icon.svg?v=1")).toBe(true);
    expect(allText(served)).toContain("alpha");
    const button = required(collectVnodes(served).find((v) => v.tag === "button"));
    (attrsOf(button).onclick as () => void)();
    expect(onOpen).toHaveBeenCalledTimes(1);

    const shared = renderRoot(HomeAppIcon, {
      name: "Trip Planner",
      iconUrl: null,
      owner: { label: "Nick", pictureUrl: null },
      isDisabled: true,
      title: "no address",
      onOpen,
    });
    const tile = required(collectVnodes(shared).find((v) => v.tag === MonogramTile));
    expect(attrsOf(tile).name).toBe("Trip Planner");
    expect(allText(shared)).toContain("From");
    const disabled = required(collectVnodes(shared).find((v) => v.tag === "button"));
    expect(attrsOf(disabled)["aria-label"]).toBe("Trip Planner, from Nick");
    (attrsOf(disabled).onclick as () => void)();
    expect(onOpen).toHaveBeenCalledTimes(1);
  });
});

describe("HomeAppIcon", () => {
  it("falls back to the monogram for an icon that failed to load, and tries again under a new icon URL", () => {
    const icon = HomeAppIcon();
    const render = (iconUrl: string) =>
      (icon.view as unknown as (v: unknown) => unknown).call(icon, {
        attrs: { name: "Reading List", iconUrl, onOpen: vi.fn() },
      });
    const imageOf = (rendered: unknown) => collectVnodes(rendered).find((v) => v.tag === "img");

    const first = render("/icon.svg?v=1");
    (attrsOf(required(imageOf(first))).onerror as () => void)();
    expect(imageOf(render("/icon.svg?v=1"))).toBeUndefined();
    expect(attrsOf(required(imageOf(render("/icon.svg?v=2")))).src).toBe("/icon.svg?v=2");
  });
});

describe("CardMenu", () => {
  it("renders its facts and items only while open, and runs an item's action on a click that goes no further", () => {
    vi.stubGlobal("document", { addEventListener: vi.fn(), removeEventListener: vi.fn() });
    const onSelect = vi.fn();
    const menu = CardMenu();
    const attrs = {
      facts: [{ label: "Host:", value: "Local" }],
      items: [
        { icon: "settings" as const, label: "Workspace settings", onSelect },
        { icon: "box" as const, label: "Backups", onSelect: vi.fn(), isDisabled: true, title: "Unlock first" },
      ],
    };
    const render = () => (menu.view as unknown as (v: unknown) => unknown).call(menu, { attrs });

    const closed = render();
    expect(withAttr(closed, "role").filter((v) => attrsOf(v).role === "menu")).toHaveLength(0);
    const toggle = required(collectVnodes(closed).find((v) => attrsOf(v)["aria-expanded"] !== undefined));
    const stopPropagation = vi.fn();
    (attrsOf(toggle).onclick as (event: unknown) => void)({ stopPropagation, currentTarget: null });
    expect(stopPropagation).toHaveBeenCalled();

    const open = render();
    expect(allText(open)).toContain("Local");
    const items = withAttr(open, "data-menu-item");
    expect(
      items.map((item) => [attrsOf(item)["data-menu-item"], attrsOf(item)["aria-disabled"], attrsOf(item).title]),
    ).toEqual([
      ["Workspace settings", undefined, undefined],
      ["Backups", "true", "Unlock first"],
    ]);
    (attrsOf(items[1]).onclick as (event: unknown) => void)({ stopPropagation: vi.fn() });
    expect(attrsOf(items[1])["aria-disabled"]).toBe("true");
    (attrsOf(items[0]).onclick as (event: unknown) => void)({ stopPropagation: vi.fn() });
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(withAttr(render(), "data-menu-item")).toHaveLength(0);
  });

  it("opens beside its button where the window has room to the right, and below it where it has none", () => {
    // 220px of menu, 4px from the button, 8px clear of the window's edge.
    expect(cardMenuPlacement(700, 1024)).toBe("beside");
    expect(cardMenuPlacement(792, 1024)).toBe("beside");
    expect(cardMenuPlacement(793, 1024)).toBe("below");
    // A phone's full-width card puts the button at the window's right edge.
    expect(cardMenuPlacement(360, 390)).toBe("below");
  });

  it("ends a menu under its button at the button's right edge, or as far past it as keeps its left edge in the window", () => {
    expect(cardMenuOverhangPx(360)).toBe(0);
    expect(cardMenuOverhangPx(228)).toBe(0);
    expect(cardMenuOverhangPx(227)).toBe(1);
    // The first app tile of a narrow phone's row: the menu's 220px would start 110px left of the window.
    expect(cardMenuOverhangPx(110)).toBe(118);
  });

  it("is placed by where its button stands as it opens, and never past either edge of the window", () => {
    vi.stubGlobal("document", { addEventListener: vi.fn(), removeEventListener: vi.fn() });
    const menuOpenedAt = (
      buttonRightPx: number,
      windowWidthPx: number,
    ): { placement: unknown; tokens: string[]; style: unknown } => {
      vi.stubGlobal("window", { innerWidth: windowWidthPx });
      const menu = CardMenu();
      const attrs = { items: [{ icon: "settings" as const, label: "Workspace settings", onSelect: vi.fn() }] };
      const render = () => (menu.view as unknown as (v: unknown) => unknown).call(menu, { attrs });
      const toggle = required(collectVnodes(render()).find((v) => attrsOf(v)["aria-expanded"] !== undefined));
      const button = { parentElement: null, getBoundingClientRect: () => ({ right: buttonRightPx }) };
      (attrsOf(toggle).onclick as (event: unknown) => void)({ stopPropagation: vi.fn(), currentTarget: button });
      const [panel] = withAttr(render(), "role").filter((v) => attrsOf(v).role === "menu");
      return {
        placement: attrsOf(panel)["data-card-menu-placement"],
        tokens: classTokensOf(panel),
        style: attrsOf(panel).style,
      };
    };

    const wide = menuOpenedAt(600, 1280);
    expect(wide.placement).toBe("beside");
    expect(wide.tokens).toEqual(expect.arrayContaining(["left-full", "top-0"]));
    expect(wide.style).toBeUndefined();

    const phone = menuOpenedAt(360, 390);
    expect(phone.placement).toBe("below");
    expect(phone.tokens).toContain("top-full");
    expect(phone.tokens).not.toContain("left-full");
    expect(phone.style).toBe("right: 0px;");

    // A button at the left of a narrow window: right edges in line would put the menu's left edge at -110px.
    const leftOfNarrow = menuOpenedAt(110, 320);
    expect(leftOfNarrow.placement).toBe("below");
    expect(leftOfNarrow.style).toBe("right: -118px;");
  });
});
