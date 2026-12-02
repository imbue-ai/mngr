import { describe, expect, it } from "vitest";
import type { UserFacingError } from "../../models/errors";
import type { SignInSession } from "../../platform/machine/signInSession";
import type { AnyVnode } from "../../testing";
import {
  allText,
  attrsOf,
  byId,
  collectVnodes,
  renderDeep,
  renderRoot,
  signInSessionOf,
} from "../../testing";
import {
  BLANK_FRAME_LINK_LABEL,
  PREPARING_BROWSER_SENTENCE,
  REMEMBER_BROWSER_HELP,
  REMEMBER_BROWSER_LABEL,
  SIGN_IN_OPERATOR_NOTICE,
  SignInLayer,
  isSignInLayerShown,
  signInCountdown,
  signInFrameLayout,
} from "./SignInLayer";
import type { SignInLayerAttrs, WindowSize } from "./SignInLayer";

const NOW_MS = Date.parse("2026-11-29T12:00:00Z");
const FRAME_URL =
  "https://ta-screen-1.w.modal.host/?owner_token=screen-token&strip=off";
const LARGE_WINDOW: WindowSize = { width: 1600, height: 1100 };

/** A session as the platform hands one out, with what was asked of it. */
function sessionOf(
  overrides: Partial<SignInSession> = {},
): SignInSession & { asked: string[] } {
  const asked: string[] = [];
  const session = signInSessionOf({
    service: "Slack",
    phase: "SIGNING_IN",
    frameUrl: FRAME_URL,
    tabUrl: FRAME_URL,
    expiresAt: NOW_MS + 9 * 60_000 + 30_000,
    retry: () => asked.push("retry"),
    cancel: () => asked.push("cancel"),
    ...overrides,
  });
  return { ...session, asked };
}

function layerAttrs(
  session: SignInSession | null,
  windowSize: WindowSize = LARGE_WINDOW,
): SignInLayerAttrs {
  return {
    session,
    windowSize,
    nowMs: NOW_MS,
    gettingCurrent: "RELOAD_PAGE",
  };
}

function draw(
  session: SignInSession | null,
  windowSize: WindowSize = LARGE_WINDOW,
): unknown {
  return renderDeep(renderRoot(SignInLayer, layerAttrs(session, windowSize)));
}

/** What the layer keeps behind the See details of its failure notice, which
 * draws them only once that is opened. */
function failureDetailsOf(session: SignInSession): string {
  const notice = byId(
    renderRoot(SignInLayer, layerAttrs(session)),
    "sign-in-layer-failure",
  );
  if (notice === undefined) throw new Error("no failure notice in the layer");
  return (attrsOf(notice).error as UserFacingError).details;
}

function part(root: unknown, id: string): AnyVnode {
  const found = byId(root, id);
  if (found === undefined) throw new Error(`no #${id} in the layer`);
  return found;
}

/** The button under `node` that reads `label`. */
function buttonReading(node: unknown, label: string): AnyVnode {
  const found = collectVnodes(node).find(
    (vnode) => vnode.tag === "button" && allText(vnode) === label,
  );
  if (found === undefined) throw new Error(`no button reads ${label}`);
  return found;
}

function styleOf(root: unknown, id: string): string {
  return String(attrsOf(part(root, id)).style);
}

describe("the size of the frame", () => {
  it("is the display's own in a window with room for it, at which a pixel of the display is a pixel of the screen", () => {
    expect(signInFrameLayout(LARGE_WINDOW)).toEqual({
      width: 1288,
      height: 806,
      isNarrow: false,
    });
    expect(signInFrameLayout({ width: 4000, height: 3000 })).toMatchObject({
      width: 1288,
      height: 806,
    });
  });

  it("is as large as the window allows, less a margin, in the display's shape", () => {
    // Bounded by the window's width: 1000 less a margin of 16 on each side.
    const byWidth = signInFrameLayout({ width: 1000, height: 1100 });
    // Bounded by the window's height: 700 less the margins and the header's room.
    const byHeight = signInFrameLayout({ width: 1600, height: 700 });

    expect(byWidth).toEqual({ width: 968, height: 606, isNarrow: false });
    expect(byHeight).toEqual({ width: 888, height: 556, isNarrow: false });
    for (const layout of [byWidth, byHeight])
      expect(layout.width / layout.height).toBeCloseTo(1288 / 806, 2);
  });

  it("takes the whole width of a narrow window, however tall the window is", () => {
    expect(signInFrameLayout({ width: 390, height: 844 })).toEqual({
      width: 390,
      height: 244,
      isNarrow: true,
    });
    expect(signInFrameLayout({ width: 390, height: 300 })).toEqual({
      width: 390,
      height: 244,
      isNarrow: true,
    });
  });

  it("is as tall as a window too short to hold it under the header, so that it fits once the header is scrolled away", () => {
    // A phone on its side: more of the browser than the same phone shows upright.
    expect(signInFrameLayout({ width: 844, height: 390 })).toEqual({
      width: 623,
      height: 390,
      isNarrow: false,
    });
    expect(signInFrameLayout({ width: 1600, height: 200 })).toMatchObject({
      height: 200,
      isNarrow: false,
    });
  });

  it("is what the frame is drawn at, and the same whatever the header holds and whether or not the layer can be seen", () => {
    const windowSize = { width: 1000, height: 1100 };
    const shown = draw(
      sessionOf({ remember: { isOn: true, set: () => undefined } }),
      windowSize,
    );
    const ahead = draw(
      sessionOf({ service: null, phase: "PREPARING", expiresAt: null }),
      windowSize,
    );

    for (const root of [shown, ahead]) {
      expect(styleOf(root, "sign-in-layer-frame")).toContain(
        "width: 968px; height: 606px",
      );
      expect(styleOf(root, "sign-in-layer-stage")).toBe(
        "width: 968px; height: 606px",
      );
    }
  });
});

describe("the countdown", () => {
  it("says how long is left to finish signing in", () => {
    expect(signInCountdown(sessionOf(), NOW_MS)).toEqual({
      text: "9:30 left to finish signing in",
      isUrgent: false,
    });
    expect(
      signInCountdown(sessionOf({ expiresAt: NOW_MS + 65_000 }), NOW_MS)?.text,
    ).toBe("1:05 left to finish signing in");
    expect(
      signInCountdown(sessionOf({ expiresAt: NOW_MS - 5_000 }), NOW_MS)?.text,
    ).toBe("0:00 left to finish signing in");
  });

  it("turns red under a minute", () => {
    expect(
      signInCountdown(sessionOf({ expiresAt: NOW_MS + 60_000 }), NOW_MS)
        ?.isUrgent,
    ).toBe(false);
    expect(
      signInCountdown(sessionOf({ expiresAt: NOW_MS + 59_000 }), NOW_MS),
    ).toEqual({
      text: "0:59 left to finish signing in",
      isUrgent: true,
    });
    const root = draw(sessionOf({ expiresAt: NOW_MS + 59_000 }));
    expect(
      String(attrsOf(part(root, "sign-in-layer-countdown")).className),
    ).toContain("text-important");
  });

  it.each(["DELIVERING", "REMEMBERING", "EXPIRED"] as const)(
    "is hidden while the session is %s",
    (phase) => {
      expect(signInCountdown(sessionOf({ phase }), NOW_MS)).toBeNull();
      expect(
        byId(draw(sessionOf({ phase })), "sign-in-layer-countdown"),
      ).toBeUndefined();
    },
  );

  it("is hidden before the session's clock has started", () => {
    expect(
      signInCountdown(
        sessionOf({ phase: "PREPARING", expiresAt: null }),
        NOW_MS,
      ),
    ).toBeNull();
  });
});

describe("the layer while a sign-in is shown", () => {
  it("is not drawn while the platform has no session", () => {
    expect(draw(null)).toBeNull();
    expect(isSignInLayerShown(null)).toBe(false);
  });

  it("names the service, says who runs the browser, and shows it in a frame that may use the clipboard and sound", () => {
    const root = draw(sessionOf());

    expect(allText(part(root, "sign-in-layer-title"))).toBe("Sign in to Slack");
    expect(allText(part(root, "sign-in-layer-operator"))).toBe(
      "This browser is run by Imbue on Modal. It is closed when you finish signing in.",
    );
    expect(SIGN_IN_OPERATOR_NOTICE).toBe(
      allText(part(root, "sign-in-layer-operator")),
    );
    expect(attrsOf(part(root, "sign-in-layer-frame"))).toMatchObject({
      src: FRAME_URL,
      allow: "clipboard-read; clipboard-write; autoplay",
    });
    expect(styleOf(root, "sign-in-layer-frame")).not.toContain("hidden");
    expect(styleOf(root, "sign-in-layer")).toBe("");
    expect(byId(root, "sign-in-layer-status")).toBeUndefined();
  });

  it("offers the same browser in a tab of its own, for a frame that stays blank", () => {
    const link = part(draw(sessionOf()), "sign-in-layer-tab-link");

    expect(allText(link)).toBe("Window blank? Open it in a new tab");
    expect(BLANK_FRAME_LINK_LABEL).toBe(allText(link));
    expect(attrsOf(link)).toMatchObject({ href: FRAME_URL, target: "_blank" });
  });

  it("offers to have the browser remembered only where the machine can keep one", () => {
    const set: boolean[] = [];
    const offered = draw(
      sessionOf({ remember: { isOn: false, set: (isOn) => set.push(isOn) } }),
    );
    const checkbox = part(offered, "sign-in-layer-remember");
    (attrsOf(checkbox).onchange as (event: Event) => void)({
      target: { checked: true },
    } as unknown as Event);

    expect(allText(offered)).toContain(
      "Remember this browser on this workspace",
    );
    expect(allText(offered)).toContain(
      "A remembered browser is kept on this workspace's machine and opened again the next time you sign in.",
    );
    expect(`${REMEMBER_BROWSER_LABEL} ${REMEMBER_BROWSER_HELP}`).toBe(
      "Remember this browser on this workspace A remembered browser is kept on this workspace's machine and opened " +
        "again the next time you sign in.",
    );
    expect(attrsOf(checkbox).checked).toBe(false);
    expect(set).toEqual([true]);
    expect(byId(draw(sessionOf()), "sign-in-layer-remember")).toBeUndefined();
  });

  it("is closed by its Cancel, which ends the sign-in", () => {
    const session = sessionOf();

    (
      attrsOf(part(draw(session), "sign-in-layer-cancel")).onclick as () => void
    )();

    expect(session.asked).toEqual(["cancel"]);
  });

  it("does nothing when what is outside it is clicked", () => {
    const root = draw(sessionOf());

    expect(attrsOf(part(root, "sign-in-layer")).onclick).toBeUndefined();
    expect(attrsOf(part(root, "sign-in-layer-card")).onclick).toBeUndefined();
  });

  it("stacks the header's parts in a narrow window, and gives the frame the window's width", () => {
    const narrow = draw(sessionOf(), { width: 390, height: 844 });
    const wide = draw(sessionOf());

    expect(
      String(attrsOf(part(narrow, "sign-in-layer-header")).className),
    ).toContain("flex-col");
    expect(
      String(attrsOf(part(wide, "sign-in-layer-header")).className),
    ).not.toContain("flex-col");
    expect(styleOf(narrow, "sign-in-layer-card")).toBe("width: 390px");
    expect(styleOf(narrow, "sign-in-layer-stage")).toBe(
      "width: 390px; height: 244px",
    );
  });
});

describe("the layer in each phase", () => {
  it("says a browser is being prepared, with the frame loaded and out of sight", () => {
    const root = draw(sessionOf({ phase: "PREPARING", expiresAt: null }));

    expect(allText(part(root, "sign-in-layer-status"))).toBe(
      "Preparing a sign-in browser",
    );
    expect(PREPARING_BROWSER_SENTENCE).toBe("Preparing a sign-in browser");
    expect(styleOf(root, "sign-in-layer-frame")).toContain(
      "visibility: hidden",
    );
    expect(byId(root, "sign-in-layer-tab-link")).toBeUndefined();
  });

  it("says the same before there is a frame to load", () => {
    const root = draw(
      sessionOf({
        phase: "PREPARING",
        expiresAt: null,
        frameUrl: null,
        tabUrl: null,
      }),
    );

    expect(allText(part(root, "sign-in-layer-status"))).toBe(
      "Preparing a sign-in browser",
    );
    expect(byId(root, "sign-in-layer-frame")).toBeUndefined();
  });

  it("says the account is being connected while it is delivered, and that it is finishing up after", () => {
    expect(
      allText(
        part(draw(sessionOf({ phase: "DELIVERING" })), "sign-in-layer-status"),
      ),
    ).toBe("Connecting Slack to this workspace");
    expect(
      allText(
        part(draw(sessionOf({ phase: "REMEMBERING" })), "sign-in-layer-status"),
      ),
    ).toBe("Finishing up");
  });

  it("says why a login failed, in latchkey's words behind See details, and offers to try again", () => {
    const session = sessionOf({
      phase: "FAILED",
      failure: {
        status: 422,
        body: {
          code: "SIGN_IN_FAILED",
          error: "The sign-in ended without storing an account.",
          detail: "The window was closed.",
        },
        answeredBy: "upstream",
      },
    });
    const root = draw(session);
    const notice = part(root, "sign-in-layer-failure");
    (attrsOf(buttonReading(notice, "Try again")).onclick as () => void)();

    expect(allText(notice)).toContain(
      "Signing in to Slack didn't finish. Try again.",
    );
    expect(failureDetailsOf(session)).toContain("The window was closed.");
    expect(session.asked).toEqual(["retry"]);
    expect(styleOf(root, "sign-in-layer-frame")).toContain(
      "visibility: hidden",
    );
  });

  it("says a login that was given too little access needs everything allowed on the next try", () => {
    const root = draw(
      sessionOf({
        phase: "FAILED",
        failure: {
          status: 422,
          body: {
            code: "SIGN_IN_FAILED",
            error: "The sign-in ended without storing an account.",
            detail: "Slack did not grant all the permissions it asked for.",
          },
          answeredBy: "upstream",
        },
      }),
    );

    expect(allText(part(root, "sign-in-layer-failure"))).toContain(
      "Slack wasn't given all the access this needs. Try again, and allow everything on Slack's sign-in page.",
    );
  });

  it("says a delivery did not reach the workspace, and offers to try again", () => {
    const root = draw(
      sessionOf({
        phase: "FAILED",
        failure: {
          status: 502,
          body: {
            code: "MACHINE_NOT_REACHED",
            error: "The machine gave no signed answer.",
            detail: null,
          },
          answeredBy: "upstream",
        },
      }),
    );

    expect(allText(part(root, "sign-in-layer-failure"))).toContain(
      "You're signed in to Slack, but Imbue Studio couldn't hand the sign-in to this workspace. Try again.",
    );
  });

  it("says the browser's time ran out, and offers to start over", () => {
    const session = sessionOf({
      phase: "EXPIRED",
      frameUrl: null,
      tabUrl: null,
      expiresAt: null,
      failure: {
        status: 410,
        body: {
          code: "SANDBOX_EXPIRED",
          error: "The sign-in browser's time ran out.",
          detail: null,
        },
        answeredBy: "upstream",
      },
    });
    const notice = part(draw(session), "sign-in-layer-failure");
    (attrsOf(buttonReading(notice, "Start over")).onclick as () => void)();

    expect(allText(notice)).toContain(
      "The sign-in browser's time ran out before the sign-in finished, so nothing was stored. Start over to sign in.",
    );
    expect(session.asked).toEqual(["retry"]);
  });

  it("stays to say what a sign-in that has ended left unsaid, until it is closed", () => {
    const session = sessionOf({
      phase: "REMEMBERING",
      frameUrl: null,
      tabUrl: null,
      expiresAt: null,
      notice:
        "You're signed in, but this browser wasn't remembered on this workspace.",
    });
    const root = draw(session);
    (attrsOf(part(root, "sign-in-layer-close")).onclick as () => void)();

    expect(allText(part(root, "sign-in-layer-notice"))).toBe(
      "You're signed in, but this browser wasn't remembered on this workspace.",
    );
    expect(allText(part(root, "sign-in-layer-status"))).toContain(
      "You're signed in to Slack.",
    );
    expect(byId(root, "sign-in-layer-cancel")).toBeUndefined();
    expect(session.asked).toEqual(["cancel"]);
  });
});

describe("a browser made ready before a sign-in is asked for", () => {
  it("is loaded in a frame nobody can see or reach, in a layer that is laid out all the same", () => {
    const ahead = sessionOf({
      service: null,
      phase: "PREPARING",
      expiresAt: null,
    });
    const root = draw(ahead);

    expect(isSignInLayerShown(ahead)).toBe(false);
    expect(attrsOf(part(root, "sign-in-layer-frame")).src).toBe(FRAME_URL);
    // Kept out of sight, and never taken out of the layout: the frame's viewer reads its size as it loads.
    expect(styleOf(root, "sign-in-layer")).toBe(
      "visibility: hidden; pointer-events: none",
    );
    expect(styleOf(root, "sign-in-layer")).not.toContain("display");
    expect(attrsOf(part(root, "sign-in-layer"))["aria-hidden"]).toBe("true");
    expect(byId(root, "sign-in-layer-status")).toBeUndefined();
  });
});
