// @vitest-environment jsdom
//
// Rendered into a real document: the picker opens and closes on focus, and a
// pick is saved when the gesture is let go, which only real DOM events say.
import m from "mithril";
import {
  afterAll,
  afterEach,
  beforeAll,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  ColorHexField,
  dismissOpenColorPicker,
  loadColorPicker,
} from "./ColorHexField";

const SAVED = "#336699";

let root: HTMLElement | null = null;

// jsdom lays nothing out and has no scrollBy; the picker scrolls its column to show itself as it opens.
const scrolls: { element: Element; top: number }[] = [];
beforeAll(async () => {
  Element.prototype.scrollBy = function (
    this: Element,
    options?: ScrollToOptions | number,
  ) {
    scrolls.push({ element: this, top: (options as ScrollToOptions).top ?? 0 });
  } as Element["scrollBy"];
  await loadColorPicker();
});
afterAll(() => {
  delete (Element.prototype as { scrollBy?: unknown }).scrollBy;
});

// jsdom has no ResizeObserver; the picker watches its column with one while it is open.
class FakeResizeObserver {
  static live: FakeResizeObserver[] = [];
  readonly watched: Element[] = [];
  constructor(private readonly onResize: () => void) {
    FakeResizeObserver.live.push(this);
  }
  observe(target: Element): void {
    this.watched.push(target);
  }
  disconnect(): void {
    FakeResizeObserver.live = FakeResizeObserver.live.filter(
      (observer) => observer !== this,
    );
  }
  /** What a browser does after a watched element changes size. */
  resize(): void {
    this.onResize();
  }
}
beforeAll(() => vi.stubGlobal("ResizeObserver", FakeResizeObserver));
afterAll(() => vi.unstubAllGlobals());

afterEach(() => {
  vi.restoreAllMocks();
  if (root === null) return;
  m.mount(root, null);
  root.remove();
  root = null;
  document.body.replaceChildren();
});

interface Page {
  events: string[];
  input: () => HTMLInputElement;
  popover: () => HTMLElement | null;
  picker: () => HTMLElement;
  outside: HTMLButtonElement;
}

/** The field the way the settings page holds it: a draft over a saved color, with each commit and cancel recorded. */
function mountField(isDisabled = false): Page {
  const events: string[] = [];
  let draft: string | null = null;
  root = document.createElement("div");
  document.body.appendChild(root);
  const outside = document.createElement("button");
  document.body.appendChild(outside);
  m.mount(root, {
    view: () =>
      m(ColorHexField, {
        id: "hex",
        label: "Color hex",
        value: draft ?? SAVED,
        color: draft ?? SAVED,
        isSelected: true,
        disabled: isDisabled,
        oninput: (text: string) => {
          draft = text;
          events.push(`input ${text}`);
        },
        oncommit: () => {
          events.push(`commit ${draft ?? "nothing"}`);
          draft = null;
        },
        oncancel: () => {
          events.push("cancel");
          draft = null;
        },
      }),
  });
  const input = (): HTMLInputElement =>
    document.getElementById("hex") as HTMLInputElement;
  const popover = (): HTMLElement | null =>
    document.getElementById("hex-picker");
  const picker = (): HTMLElement => {
    const found = popover()?.querySelector("hex-color-picker");
    if (!(found instanceof HTMLElement))
      throw new Error("the picker is not open");
    return found;
  };
  return { events, input, popover, picker, outside };
}

/** One of the picker's two sliders, inside its shadow root. */
function slider(picker: HTMLElement, part: "saturation" | "hue"): HTMLElement {
  const found = picker.shadowRoot?.querySelector(`[part=${part}]`);
  if (!(found instanceof HTMLElement)) throw new Error(`no ${part} slider`);
  return found;
}

function focus(element: HTMLElement): void {
  element.focus();
  m.redraw.sync();
}

describe("ColorHexField", () => {
  it("opens its picker on the saved color only while the field has focus", () => {
    const page = mountField();
    expect(page.popover()).toBeNull();
    expect(page.input().getAttribute("aria-expanded")).toBe("false");

    focus(page.input());

    expect(page.input().getAttribute("aria-expanded")).toBe("true");
    expect((page.picker() as HTMLElement & { color: string }).color).toBe(
      SAVED,
    );

    focus(page.outside);

    expect(page.popover()).toBeNull();
    expect(page.events).toEqual(["commit nothing"]);
  });

  // The web build's CSP blocks an inline <style>, in a shadow root too, but not an adopted sheet.
  it("styles its picker with an adopted stylesheet, not an inline style element", () => {
    const page = mountField();
    focus(page.input());

    const shadow = page.picker().shadowRoot;
    expect(shadow?.querySelector("style")).toBeNull();
    const rules = (shadow?.adoptedStyleSheets ?? []).flatMap((sheet) =>
      Array.from(sheet.cssRules, (rule) => rule.cssText),
    );
    expect(rules.join("\n")).toMatch(/\[role="?slider"?\]/);
  });

  it("makes a picker move the draft at once and saves it when the gesture is let go", () => {
    const page = mountField();
    focus(page.input());

    const hue = slider(page.picker(), "hue");
    hue.focus();
    hue.dispatchEvent(
      new KeyboardEvent("keydown", {
        key: "ArrowRight",
        keyCode: 39,
        bubbles: true,
        composed: true,
      }),
    );
    m.redraw.sync();

    const [moved] = page.events;
    expect(moved).toMatch(/^input #[0-9a-f]{6}$/);
    expect(moved).not.toBe(`input ${SAVED}`);
    expect(page.input().value).toBe(moved.slice("input ".length));
    expect(page.popover()).not.toBeNull();

    hue.dispatchEvent(
      new KeyboardEvent("keyup", {
        key: "ArrowRight",
        keyCode: 39,
        bubbles: true,
        composed: true,
      }),
    );

    expect(page.events).toEqual([
      moved,
      `commit ${moved.slice("input ".length)}`,
    ]);
  });

  it("saves a drag once, when the pointer is let go anywhere", () => {
    const page = mountField();
    focus(page.input());
    const picker = page.picker();

    picker.dispatchEvent(
      new CustomEvent("color-changed", { detail: { value: "#aa0000" } }),
    );
    picker.dispatchEvent(
      new CustomEvent("color-changed", { detail: { value: "#bb0000" } }),
    );
    document.dispatchEvent(new Event("pointerup"));
    document.dispatchEvent(new Event("pointerup"));

    expect(page.events).toEqual([
      "input #aa0000",
      "input #bb0000",
      "commit #bb0000",
    ]);
  });

  it("redraws once a drag's save lands, for a page whose commit does not redraw itself", async () => {
    const page = mountField();
    focus(page.input());

    page
      .picker()
      .dispatchEvent(
        new CustomEvent("color-changed", { detail: { value: "#aa0000" } }),
      );
    await vi.waitFor(() => expect(page.input().value).toBe("#aa0000"));
    document.dispatchEvent(new Event("pointerup"));

    await vi.waitFor(() => expect(page.input().value).toBe(SAVED));
  });

  it("keeps the picker open and saves nothing while focus moves between the field and its picker", () => {
    const page = mountField();
    focus(page.input());

    focus(slider(page.picker(), "saturation"));
    focus(page.input());

    expect(page.popover()).not.toBeNull();
    expect(page.events).toEqual([]);
  });

  it("keeps focus on the field when the picker is pressed off its sliders", () => {
    const page = mountField();
    focus(page.input());

    const press = new MouseEvent("mousedown", {
      bubbles: true,
      cancelable: true,
    });
    page.picker().dispatchEvent(press);

    expect(press.defaultPrevented).toBe(true);
  });

  // The shell catches Escape ahead of the page and asks the field for its step (ShellState.handleEscape).
  it("drops the draft and closes on Escape, from the field or from the picker", () => {
    const page = mountField();
    focus(page.input());
    page.input().value = "#12";
    page.input().dispatchEvent(new Event("input", { bubbles: true }));
    expect(dismissOpenColorPicker()).toBe(true);
    m.redraw.sync();

    expect(page.popover()).toBeNull();
    expect(page.input().value).toBe(SAVED);

    page.input().click();
    m.redraw.sync();
    const saturation = slider(page.picker(), "saturation");
    focus(saturation);
    expect(dismissOpenColorPicker()).toBe(true);
    m.redraw.sync();

    expect(page.popover()).toBeNull();
    expect(document.activeElement).toBe(page.input());
    expect(page.events).toEqual(["input #12", "cancel", "cancel"]);
  });

  it("ignores a drag that goes on moving after Escape closed the picker", () => {
    const page = mountField();
    focus(page.input());
    const picker = page.picker();
    const saturation = slider(picker, "saturation");
    focus(saturation);

    expect(dismissOpenColorPicker()).toBe(true);
    m.redraw.sync();
    // The slider keeps following the pointer until it is let go, closed or not.
    picker.dispatchEvent(
      new CustomEvent("color-changed", { detail: { value: "#aa0000" } }),
    );
    document.dispatchEvent(new Event("pointerup"));
    m.redraw.sync();

    expect(page.events).toEqual(["cancel"]);
    expect(page.input().value).toBe(SAVED);
  });

  it("saves nothing on a later release once Escape in the field dropped a pick", () => {
    const page = mountField();
    focus(page.input());
    const picker = page.picker();

    // An arrow-key pick whose key is let go only after focus is back on the field.
    picker.dispatchEvent(
      new CustomEvent("color-changed", { detail: { value: "#aa0000" } }),
    );
    focus(page.input());
    expect(dismissOpenColorPicker()).toBe(true);
    m.redraw.sync();
    document.dispatchEvent(new Event("pointerup"));

    expect(page.events).toEqual(["input #aa0000", "cancel"]);
    expect(page.input().value).toBe(SAVED);
  });

  it("leaves Escape to the page once its picker is closed", () => {
    const page = mountField();
    focus(page.input());
    focus(page.outside);

    expect(dismissOpenColorPicker()).toBe(false);
    expect(page.events).toEqual(["commit nothing"]);
  });

  it("saves the typed draft and closes on Enter", () => {
    const page = mountField();
    focus(page.input());
    page.input().value = "#abc";
    page.input().dispatchEvent(new Event("input", { bubbles: true }));
    page
      .input()
      .dispatchEvent(
        new KeyboardEvent("keydown", { key: "Enter", bubbles: true }),
      );
    m.redraw.sync();

    expect(page.popover()).toBeNull();
    expect(page.events).toEqual(["input #abc", "commit #abc"]);
  });

  it("never opens while disabled", () => {
    const page = mountField(true);

    focus(page.input());

    expect(page.popover()).toBeNull();
  });

  it("reports itself collapsed while its picker has not loaded", () => {
    vi.spyOn(customElements, "get").mockReturnValue(undefined);
    const page = mountField();

    focus(page.input());

    expect(page.popover()).toBeNull();
    expect(page.input().getAttribute("aria-expanded")).toBe("false");
  });

  it("leaves Escape to the page while its picker has not loaded", () => {
    vi.spyOn(customElements, "get").mockReturnValue(undefined);
    const page = mountField();
    focus(page.input());
    page.input().value = "#12";
    page.input().dispatchEvent(new Event("input", { bubbles: true }));

    expect(dismissOpenColorPicker()).toBe(false);
    expect(page.events).toEqual(["input #12"]);
  });
});

describe("loadColorPicker", () => {
  afterEach(() => {
    vi.doUnmock("vanilla-colorful/lib/entrypoints/hex");
    vi.resetModules();
  });

  it("tries the library again after a load that failed", async () => {
    vi.resetModules();
    let attempts = 0;
    vi.doMock("vanilla-colorful/lib/entrypoints/hex", () => {
      attempts += 1;
      throw new Error("the chunk is gone");
    });
    const fresh = await import("./ColorHexField");

    await expect(fresh.loadColorPicker()).rejects.toThrow();
    await expect(fresh.loadColorPicker()).rejects.toThrow();

    expect(attempts).toBe(2);
  });
});

describe("ColorHexField's picker placement", () => {
  const POPOVER_WIDTH = 242;
  const POPOVER_HEIGHT = 214;
  const FIELD_WIDTH = 110;
  const FIELD_HEIGHT = 34;

  interface Layout {
    /** The scrolling column's visible box. */
    column: { left: number; right: number; top: number; bottom: number };
    /** Where the field's top-left corner sits. */
    field: { left: number; top: number };
  }

  /** Lays the page out as `layout` describes, opens the picker, and answers where its left edge sits relative to
   * the field's, and how far the column was scrolled. */
  function openIn(layout: Layout): {
    left: string;
    scrolledBy: number[];
    page: Page;
    column: HTMLElement;
  } {
    const page = mountField();
    const column = root as HTMLElement;
    column.style.overflowY = "auto";
    const box = (
      left: number,
      top: number,
      width: number,
      height: number,
    ): DOMRect =>
      ({
        left,
        top,
        width,
        height,
        right: left + width,
        bottom: top + height,
        x: left,
        y: top,
      }) as DOMRect;
    const { column: view, field } = layout;
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
      function (this: Element) {
        if (this === column)
          return box(
            view.left,
            view.top,
            view.right - view.left,
            view.bottom - view.top,
          );
        if (this === page.input().parentElement)
          return box(field.left, field.top, FIELD_WIDTH, FIELD_HEIGHT);
        if (this.id === "hex-picker")
          return box(
            field.left,
            field.top + FIELD_HEIGHT + 8,
            POPOVER_WIDTH,
            POPOVER_HEIGHT,
          );
        return box(0, 0, 0, 0);
      },
    );
    vi.spyOn(Element.prototype, "clientWidth", "get").mockImplementation(
      function (this: Element) {
        return this === column ? view.right - view.left : 0;
      },
    );
    vi.spyOn(Element.prototype, "clientHeight", "get").mockImplementation(
      function (this: Element) {
        return this === column ? view.bottom - view.top : 0;
      },
    );
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockImplementation(
      function (this: HTMLElement) {
        return this.id === "hex-picker" ? POPOVER_WIDTH : 0;
      },
    );
    scrolls.length = 0;

    focus(page.input());

    expect(scrolls.every((scroll) => scroll.element === column)).toBe(true);
    return {
      left: (page.popover() as HTMLElement).style.left,
      scrolledBy: scrolls.map((scroll) => scroll.top),
      page,
      column,
    };
  }

  const TALL = { top: 0, bottom: 800 };

  it("lines the picker up with the field's left edge where it fits", () => {
    expect(
      openIn({
        column: { left: 0, right: 600, ...TALL },
        field: { left: 100, top: 100 },
      }).left,
    ).toBe("0px");
  });

  it("lines the picker up with the field's right edge where it would run past the column", () => {
    expect(
      openIn({
        column: { left: 0, right: 400, ...TALL },
        field: { left: 250, top: 100 },
      }).left,
    ).toBe(`${FIELD_WIDTH - POPOVER_WIDTH}px`);
  });

  it("keeps the picker inside a column too narrow for either edge", () => {
    expect(
      openIn({
        column: { left: 0, right: 200, ...TALL },
        field: { left: 20, top: 100 },
      }).left,
    ).toBe("-20px");
  });

  it("leaves the column where it is when the picker is already in view", () => {
    expect(
      openIn({
        column: { left: 0, right: 600, ...TALL },
        field: { left: 100, top: 100 },
      }).scrolledBy,
    ).toEqual([]);
  });

  it("scrolls the column just far enough to show the picker's bottom", () => {
    // The picker's bottom sits at 300 + 34 + 8 + 214 = 556, 56 past the column's.
    expect(
      openIn({
        column: { left: 0, right: 600, top: 0, bottom: 500 },
        field: { left: 100, top: 300 },
      }).scrolledBy,
    ).toEqual([56]);
  });

  it("never scrolls the field out of the column's top to show the picker", () => {
    // The field sits 40 below the column's top, 8 of which stay for its focus ring.
    expect(
      openIn({
        column: { left: 0, right: 600, top: 0, bottom: 200 },
        field: { left: 100, top: 40 },
      }).scrolledBy,
    ).toEqual([32]);
  });

  it("moves the picker as soon as its column is resized, with no redraw", () => {
    const layout: Layout = {
      column: { left: 0, right: 600, ...TALL },
      field: { left: 100, top: 100 },
    };
    const { page, column } = openIn(layout);
    const [observer] = FakeResizeObserver.live;
    expect(observer.watched).toEqual([column]);

    // The window narrows: the column with it, and the field reflows to the right end of its row.
    layout.column.right = 400;
    layout.field.left = 250;
    observer.resize();

    expect((page.popover() as HTMLElement).style.left).toBe(
      `${FIELD_WIDTH - POPOVER_WIDTH}px`,
    );
  });

  it("stops watching the column once the picker closes", () => {
    const { page } = openIn({
      column: { left: 0, right: 600, ...TALL },
      field: { left: 100, top: 100 },
    });
    expect(FakeResizeObserver.live).toHaveLength(1);

    focus(page.outside);

    expect(FakeResizeObserver.live).toEqual([]);
  });
});
