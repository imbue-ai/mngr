// The question the shell's phone layout asks a real window. The rest of the suite answers it by hand
// (`setPhoneLayoutForTests`), so this is where the rule itself is held: the short side at most 500px and the long
// side at most 1000px, as a workspace's own phone layout decides it.

import { afterEach, describe, expect, it, vi } from "vitest";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** A window of a size the test sets, whose `matchMedia` answers the size conditions the rule is written in and
 * keeps the listeners it is given. */
function stubWindow(): { size: { width: number; height: number }; queries: string[]; listeners: (() => void)[] } {
  const size = { width: 0, height: 0 };
  const queries: string[] = [];
  const listeners: (() => void)[] = [];
  const isMet = (condition: string): boolean => {
    const parsed = /^\(max-(width|height): (\d+)px\)$/.exec(condition.trim());
    if (parsed === null) throw new Error(`a condition this window cannot answer: ${condition}`);
    return size[parsed[1] as "width" | "height"] <= Number(parsed[2]);
  };
  vi.stubGlobal("window", {
    matchMedia: (query: string) => {
      queries.push(query);
      return {
        get matches(): boolean {
          return query.split(",").some((alternative) => alternative.split(" and ").every(isMet));
        },
        addEventListener: (type: string, listener: () => void) => {
          if (type === "change") listeners.push(listener);
        },
      };
    },
  });
  return { size, queries, listeners };
}

/** The module as a page load finds it, with no query made yet, and the redraws it asks mithril for. */
async function loadPhone(): Promise<{ isPhoneLayout: () => boolean; redraw: ReturnType<typeof vi.spyOn> }> {
  vi.resetModules();
  const mithril = (await import("mithril")).default;
  const redraw = vi.spyOn(mithril, "redraw").mockImplementation(() => undefined);
  const { isPhoneLayout } = await import("./phone");
  return { isPhoneLayout, redraw };
}

describe("isPhoneLayout", () => {
  it("is a phone's window whichever way the phone is held, and no tablet's or short wide desktop window's", async () => {
    const { size } = stubWindow();
    const { isPhoneLayout } = await loadPhone();
    const isPhoneAt = (width: number, height: number): boolean => {
      size.width = width;
      size.height = height;
      return isPhoneLayout();
    };

    expect(isPhoneAt(390, 844)).toBe(true);
    expect(isPhoneAt(844, 390)).toBe(true);
    expect(isPhoneAt(500, 1000)).toBe(true);
    expect(isPhoneAt(1000, 500)).toBe(true);

    expect(isPhoneAt(501, 1000)).toBe(false);
    expect(isPhoneAt(500, 1001)).toBe(false);
    expect(isPhoneAt(768, 1024)).toBe(false);
    expect(isPhoneAt(1280, 480)).toBe(false);
    expect(isPhoneAt(1280, 800)).toBe(false);
  });

  it("asks the window once, and redraws when the window crosses the threshold", async () => {
    const { queries, listeners } = stubWindow();
    const { isPhoneLayout, redraw } = await loadPhone();

    isPhoneLayout();
    isPhoneLayout();
    expect(queries).toHaveLength(1);
    expect(listeners).toHaveLength(1);
    expect(redraw).not.toHaveBeenCalled();

    listeners[0]();
    expect(redraw).toHaveBeenCalledOnce();
  });

  it("is not a phone's where there is no window to ask", async () => {
    vi.stubGlobal("window", {});
    const { isPhoneLayout } = await loadPhone();

    expect(isPhoneLayout()).toBe(false);
  });
});
