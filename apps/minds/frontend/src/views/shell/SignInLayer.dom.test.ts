// @vitest-environment jsdom

// The sign-in layer in a page: the frame it loads a browser in before anyone
// can see it is the frame the person then signs in with.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SignInSession } from "../../platform/machine/signInSession";
import { mountInBody, signInSessionOf } from "../../testing";
import { isAnyModalOpen } from "../components/Modal";
import { SignInLayer } from "./SignInLayer";

const FRAME_URL = "https://ta-screen-1.w.modal.host/?owner_token=one&strip=off";
const OTHER_FRAME_URL =
  "https://ta-screen-2.w.modal.host/?owner_token=two&strip=off";

function sessionOf(overrides: Partial<SignInSession>): SignInSession {
  return signInSessionOf({
    frameUrl: FRAME_URL,
    tabUrl: FRAME_URL,
    ...overrides,
  });
}

/** The layer mounted on `shown.session`, which a test replaces before it draws again. */
function mounted(shown: { session: SignInSession | null }): HTMLElement {
  return mountInBody(() =>
    m(SignInLayer, {
      session: shown.session,
      windowSize: { width: 1000, height: 1100 },
      nowMs: Date.parse("2026-11-29T12:00:00Z"),
      gettingCurrent: "RELOAD_PAGE",
    }),
  );
}

function frameIn(root: HTMLElement): HTMLIFrameElement | null {
  return root.querySelector<HTMLIFrameElement>("#sign-in-layer-frame");
}

/** The listeners a spy on the window saw given for its resizes. */
function resizeListenersOf(calls: readonly unknown[][]): unknown[] {
  return calls.filter(([type]) => type === "resize").map(([, heard]) => heard);
}

const COUNTING: Partial<SignInSession> = {
  service: "Slack",
  phase: "SIGNING_IN",
  expiresAt: Date.parse("2026-11-29T12:10:00Z"),
};

afterEach(() => {
  document.body.replaceChildren();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("the sign-in layer's frame in the page", () => {
  it("is loaded at its final size before the sign-in is asked for, and is the same frame once it is shown", () => {
    const shown = { session: sessionOf({}) as SignInSession | null };
    const root = mounted(shown);
    const layer = root.querySelector<HTMLElement>("#sign-in-layer");
    const loadedAhead = frameIn(root);

    const styleAhead = {
      visibility: layer?.style.visibility,
      display: layer?.style.display,
    };
    const sizeAhead = {
      width: loadedAhead?.style.width,
      height: loadedAhead?.style.height,
    };
    shown.session = sessionOf({ service: "Slack", phase: "PREPARING" });
    m.redraw.sync();
    const whilePreparing = frameIn(root);
    shown.session = sessionOf({
      service: "Slack",
      phase: "SIGNING_IN",
      expiresAt: Date.parse("2026-11-29T12:10:00Z"),
    });
    m.redraw.sync();
    const signingIn = frameIn(root);

    expect(loadedAhead?.getAttribute("src")).toBe(FRAME_URL);
    expect(loadedAhead?.getAttribute("allow")).toBe(
      "clipboard-read; clipboard-write; autoplay",
    );
    // Out of sight, and still laid out: a frame taken out of the layout has no size for its viewer to read.
    expect(styleAhead).toEqual({ visibility: "hidden", display: "" });
    expect(sizeAhead).toEqual({ width: "968px", height: "606px" });
    expect(whilePreparing).toBe(loadedAhead);
    expect(signingIn).toBe(loadedAhead);
    expect({
      width: signingIn?.style.width,
      height: signingIn?.style.height,
    }).toEqual(sizeAhead);
    expect(signingIn?.style.visibility).toBe("");
    expect(
      root.querySelector<HTMLElement>("#sign-in-layer")?.style.visibility,
    ).toBe("");
    m.mount(root, null);
  });

  it("is another frame for a sign-in that starts over in another browser, and is gone with the session", () => {
    const shown = {
      session: sessionOf({
        service: "Slack",
        phase: "SIGNING_IN",
      }) as SignInSession | null,
    };
    const root = mounted(shown);
    const first = frameIn(root);

    shown.session = sessionOf({
      service: "Slack",
      phase: "EXPIRED",
      frameUrl: null,
      tabUrl: null,
    });
    m.redraw.sync();
    const whileExpired = frameIn(root);
    shown.session = sessionOf({
      service: "Slack",
      phase: "SIGNING_IN",
      frameUrl: OTHER_FRAME_URL,
      tabUrl: OTHER_FRAME_URL,
    });
    m.redraw.sync();
    const second = frameIn(root);
    shown.session = null;
    m.redraw.sync();

    expect(whileExpired).toBeNull();
    expect(second).not.toBe(first);
    expect(second?.getAttribute("src")).toBe(OTHER_FRAME_URL);
    expect(root.querySelector("#sign-in-layer")).toBeNull();
    m.mount(root, null);
  });

  it("drops a help dialog with the sign-in it was opened over, when a browser readied for the next follows at once", () => {
    const shown = { session: sessionOf(COUNTING) as SignInSession | null };
    const root = mounted(shown);
    root
      .querySelector<HTMLButtonElement>("#sign-in-layer-remote-desktop-help")
      ?.click();
    m.redraw.sync();
    const isDialogOpenWhileShown =
      root.querySelector("#sign-in-layer-remote-desktop-dialog") !== null;

    // The finished sign-in's caller prepares the next browser before the
    // page is drawn again: the layer never sees a null session between.
    shown.session = sessionOf({ phase: "PREPARING" });
    m.redraw.sync();
    const isDialogOpenWhileHidden =
      root.querySelector("#sign-in-layer-remote-desktop-dialog") !== null;
    const isModalRegisteredWhileHidden = isAnyModalOpen();
    shown.session = sessionOf(COUNTING);
    m.redraw.sync();

    expect(isDialogOpenWhileShown).toBe(true);
    expect(isDialogOpenWhileHidden).toBe(false);
    expect(isModalRegisteredWhileHidden).toBe(false);
    expect(
      root.querySelector("#sign-in-layer-remote-desktop-dialog"),
    ).toBeNull();
    m.mount(root, null);
  });
});

describe("what the sign-in layer keeps current", () => {
  it("ticks only while a session has an end to count to, and follows the window's size until the session ends", () => {
    vi.useFakeTimers();
    const added = vi.spyOn(window, "addEventListener");
    const removed = vi.spyOn(window, "removeEventListener");
    const shown = {
      session: sessionOf({
        service: "Slack",
        phase: "PREPARING",
      }) as SignInSession | null,
    };
    const root = mounted(shown);
    const ticksWhilePreparing = vi.getTimerCount();

    shown.session = sessionOf(COUNTING);
    m.redraw.sync();
    const ticksWhileCounting = vi.getTimerCount();
    shown.session = sessionOf({ service: "Slack", phase: "DELIVERING" });
    m.redraw.sync();
    const ticksWhileDelivering = vi.getTimerCount();
    const removedWhileThereIsASession = resizeListenersOf(removed.mock.calls);
    shown.session = null;
    m.redraw.sync();

    expect(ticksWhilePreparing).toBe(0);
    expect(ticksWhileCounting).toBe(1);
    expect(ticksWhileDelivering).toBe(0);
    expect(resizeListenersOf(added.mock.calls)).toHaveLength(1);
    expect(removedWhileThereIsASession).toEqual([]);
    expect(resizeListenersOf(removed.mock.calls)).toEqual(
      resizeListenersOf(added.mock.calls),
    );
    m.mount(root, null);
  });

  it("stops both when it is taken off the page with a session still counting", () => {
    vi.useFakeTimers();
    const added = vi.spyOn(window, "addEventListener");
    const removed = vi.spyOn(window, "removeEventListener");
    const root = mounted({ session: sessionOf(COUNTING) });
    const ticksWhileMounted = vi.getTimerCount();

    m.mount(root, null);

    expect(ticksWhileMounted).toBe(1);
    expect(vi.getTimerCount()).toBe(0);
    expect(resizeListenersOf(added.mock.calls)).toHaveLength(1);
    expect(resizeListenersOf(removed.mock.calls)).toEqual(
      resizeListenersOf(added.mock.calls),
    );
  });
});
