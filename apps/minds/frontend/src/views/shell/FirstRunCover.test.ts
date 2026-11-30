// @vitest-environment jsdom
import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { READY_HOLD_MS, firstRunCover } from "../../models/firstRunCover";
import type { AnyVnode } from "../../testing";
import { allText, attrsOf, byId, collectVnodes, renderDeep } from "../../testing";
import { WORKSPACE_READY_LINE } from "../pages/create/FirstRunWelcome";
import { FirstRunCover, OPENING_WORKSPACE_LINE } from "./FirstRunCover";

function render(routePath: string): AnyVnode | null {
  const cover = FirstRunCover();
  const tree = (cover.view as (vnode: unknown) => m.Children)({ attrs: { routePath } });
  return tree === null ? null : (renderDeep(tree as m.Vnode) as AnyVnode);
}

describe("FirstRunCover", () => {
  afterEach(() => {
    firstRunCover.lower();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("draws nothing until it is raised", () => {
    expect(render("/workspace/agent-1")).toBeNull();
  });

  it("holds the welcome while the workspace is not ready, says it is ready for a beat, then lowers itself", () => {
    vi.useFakeTimers();
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    const requestedUrls: string[] = [];
    vi.stubGlobal("fetch", (url: string) => {
      requestedUrls.push(url);
      return Promise.reject(new Error("the cover asks the desktop client for nothing"));
    });
    firstRunCover.raise("create-attempt-a", "Welcome, Gleb!", null);

    const loading = render("/workspace/agent-1") as AnyVnode;
    expect(allText(byId(loading, "creating-welcome"))).toBe("Welcome, Gleb!");
    expect(allText(byId(loading, "creating-setting-up"))).toBe(OPENING_WORKSPACE_LINE);

    // A report for another attempt changes nothing.
    firstRunCover.markReady("create-attempt-b");
    expect(byId(render("/workspace/agent-1") as AnyVnode, "creating-ready")).toBeUndefined();

    firstRunCover.markReady("create-attempt-a");
    const ready = render("/workspace/agent-1") as AnyVnode;
    expect(allText(byId(ready, "creating-ready"))).toBe(WORKSPACE_READY_LINE);
    expect(byId(ready, "creating-setting-up")).toBeUndefined();
    expect(byId(ready, "creating-app-install")).toBeUndefined();
    expect(byId(ready, "creating-continue")).toBeUndefined();

    vi.advanceTimersByTime(READY_HOLD_MS - 1);
    expect(firstRunCover.state).not.toBeNull();
    vi.advanceTimersByTime(1);

    // The cover is down, and nothing more is handed to the workspace: its seed went at done.
    expect(firstRunCover.state).toBeNull();
    expect(render("/workspace/agent-1")).toBeNull();
    expect(requestedUrls).toEqual([]);
  });

  it("says what installing the workspace's app came to above the ready line, and waits for Continue", () => {
    vi.useFakeTimers();
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    firstRunCover.raise("create-attempt-a", "Welcome, Gleb!", {
      result: "INSTALLED",
      message: "todo is installed.",
      detail: "",
    });

    expect(byId(render("/workspace/agent-1") as AnyVnode, "creating-app-install")).toBeUndefined();

    firstRunCover.markReady("create-attempt-a");
    const ready = render("/workspace/agent-1") as AnyVnode;
    expect(allText(byId(ready, "creating-app-install"))).toBe("todo is installed.");
    expect(byId(ready, "creating-app-install-details")).toBeUndefined();
    const ids = collectVnodes(ready).map((node) => attrsOf(node).id);
    expect(ids.indexOf("creating-app-install")).toBeLessThan(ids.indexOf("creating-ready"));

    // There is something to read, so the cover does not lower by itself.
    vi.advanceTimersByTime(READY_HOLD_MS * 10);
    expect(firstRunCover.state).not.toBeNull();
    (attrsOf(byId(ready, "creating-continue") as AnyVnode).onclick as () => void)();
    expect(firstRunCover.state).toBeNull();
  });

  it("is not lowered by the hold an earlier attempt's cover was in when it was raised", () => {
    vi.useFakeTimers();
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    firstRunCover.raise("create-attempt-a", "Welcome, Gleb!", null);
    firstRunCover.markReady("create-attempt-a");
    vi.advanceTimersByTime(READY_HOLD_MS - 1);

    firstRunCover.raise("create-attempt-b", "Setting up workspace-2", {
      result: "INSTALLED",
      message: "todo is installed.",
      detail: "",
    });
    firstRunCover.markReady("create-attempt-b");
    vi.advanceTimersByTime(READY_HOLD_MS * 10);

    expect(firstRunCover.state?.createAttemptId).toBe("create-attempt-b");
  });

  it("keeps the installer's own words on an install that fell short behind a toggle, and still offers Continue", () => {
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    const cover = FirstRunCover();
    const draw = (): AnyVnode =>
      renderDeep(
        (cover.view as (vnode: unknown) => m.Children)({ attrs: { routePath: "/workspace/agent-1" } }) as m.Vnode,
      ) as AnyVnode;
    firstRunCover.raise("create-attempt-a", "Welcome, Gleb!", {
      result: "COLLISION",
      message: "The app wasn't installed: something in the workspace already uses a name it needs.",
      detail: "skill todo-triage",
    });
    firstRunCover.markReady("create-attempt-a");

    const closed = draw();
    expect(allText(byId(closed, "creating-app-install"))).toBe(
      "The app wasn't installed: something in the workspace already uses a name it needs.",
    );
    expect(allText(closed)).not.toContain("skill todo-triage");
    expect(byId(closed, "creating-continue")).toBeDefined();

    (attrsOf(byId(closed, "creating-app-install-details") as AnyVnode).onclick as () => void)();
    expect(allText(byId(draw(), "creating-app-install-details-panel"))).toBe("skill todo-triage");

    // A later attempt's cover opens with the words closed again.
    firstRunCover.raise("create-attempt-b", "Welcome, Gleb!", {
      result: "FAILED",
      message: "The app's install didn't finish.",
      detail: "uv sync exited 1",
    });
    firstRunCover.markReady("create-attempt-b");
    expect(byId(draw(), "creating-app-install-details-panel")).toBeUndefined();
  });

  it("drops when the user goes somewhere that is neither the creation page nor a workspace", async () => {
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    firstRunCover.raise("create-attempt-a", "Setting up workspace-2", null);

    expect(render("/settings")).toBeNull();
    await Promise.resolve();

    expect(firstRunCover.state).toBeNull();
  });

  /** The drawn cover's removal hook, run on ``element`` as mithril runs it when the cover lowers. */
  function lowerOnto(element: HTMLElement): Promise<void> | undefined {
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    firstRunCover.raise("create-attempt-a", "Welcome, Gleb!", null);
    const cover = byId(render("/workspace/agent-1"), "first-run-cover") as AnyVnode;
    const onbeforeremove = attrsOf(cover).onbeforeremove as (vnode: { dom: Element }) => Promise<void> | undefined;
    return onbeforeremove({ dom: element });
  }

  it("lets clicks through to the workspace while it fades, and is removed once the fade is over", async () => {
    const element = document.createElement("div");
    let finishFade: () => void = () => undefined;
    const finished = new Promise<void>((resolve) => (finishFade = resolve));
    element.animate = vi.fn(() => ({ finished }) as unknown as Animation);

    let isRemoved = false;
    void lowerOnto(element)?.then(() => (isRemoved = true));

    expect(element.style.pointerEvents).toBe("none");
    await Promise.resolve();
    expect(isRemoved).toBe(false);

    finishFade();
    await vi.waitFor(() => expect(isRemoved).toBe(true));
  });

  it("is removed at once under reduced motion", () => {
    vi.stubGlobal("matchMedia", (query: string) => ({ matches: query === "(prefers-reduced-motion: reduce)" }));
    const element = document.createElement("div");
    element.animate = vi.fn();

    expect(lowerOnto(element)).toBeUndefined();
    expect(element.animate).not.toHaveBeenCalled();
  });
});
