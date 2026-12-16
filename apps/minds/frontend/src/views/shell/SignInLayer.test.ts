import { describe, expect, it } from "vitest";
import type { UserFacingError } from "../../models/errors";
import type { SignInSession } from "../../platform/machine/signInSession";
import type { AnyVnode } from "../../testing";
import {
  allText,
  attrsOf,
  byId,
  collectVnodes,
  mountRoot,
  renderDeep,
  renderRoot,
  signInSessionOf,
} from "../../testing";
import {
  CANCEL_SIGN_IN_LABEL,
  OPEN_IN_NEW_TAB_LABEL,
  PREPARING_BROWSER_SENTENCE,
  REMOTE_DESKTOP_HELP_HEADING,
  SAVE_LOGIN_HELP_HEADING,
  SAVE_LOGIN_HELP_PARAGRAPHS,
  SAVE_LOGIN_LABEL,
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
const PHONE_WINDOW: WindowSize = { width: 390, height: 844 };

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

/** One layer kept between draws, so that what a click changed is drawn. */
function mounted(
  session: SignInSession,
  windowSize: WindowSize = LARGE_WINDOW,
): () => unknown {
  const view = mountRoot(SignInLayer, layerAttrs(session, windowSize));
  return () => renderDeep(view());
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

/** The button under `node` whose accessible name is `label`: an icon button, which reads nothing. */
function buttonLabelled(node: unknown, label: string): AnyVnode {
  const found = collectVnodes(node).find(
    (vnode) => vnode.tag === "button" && attrsOf(vnode)["aria-label"] === label,
  );
  if (found === undefined) throw new Error(`no button is labelled ${label}`);
  return found;
}

function click(vnode: AnyVnode): void {
  (attrsOf(vnode).onclick as () => void)();
}

function styleOf(root: unknown, id: string): string {
  return String(attrsOf(part(root, id)).style);
}

/** The paragraphs of the dialog `id`, as their text, with the runs an emphasis splits a paragraph into joined
 * as a reader sees them. */
function paragraphsOf(root: unknown, id: string): string[] {
  return collectVnodes(part(root, id))
    .filter((vnode) => vnode.tag === "p")
    .map((vnode) => allText(vnode).replace(/\s+/g, " ").replace(/ \./g, "."));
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

  it("takes the whole width of a narrow window, and the rest of its height under the header", () => {
    expect(signInFrameLayout(PHONE_WINDOW)).toEqual({
      width: 390,
      height: 724,
      isNarrow: true,
    });
    // A phone on its side, narrower than the wide layout's threshold: the same, in little height.
    expect(signInFrameLayout({ width: 680, height: 390 })).toEqual({
      width: 680,
      height: 270,
      isNarrow: true,
    });
  });

  it("keeps a least height in a narrow window too short for the header and the frame together", () => {
    expect(signInFrameLayout({ width: 390, height: 300 })).toEqual({
      width: 390,
      height: 240,
      isNarrow: true,
    });
  });

  it("is as tall as a wide window too short to hold it under the header, so that it fits once the header is scrolled away", () => {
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

  it("names the service, and shows its browser in a frame that may use the clipboard and sound", () => {
    const root = draw(sessionOf());

    expect(allText(part(root, "sign-in-layer-title"))).toBe(
      "Sign in to Slack via remote desktop",
    );
    expect(attrsOf(part(root, "sign-in-layer-frame"))).toMatchObject({
      src: FRAME_URL,
      allow: "clipboard-read; clipboard-write; autoplay",
    });
    expect(styleOf(root, "sign-in-layer-frame")).not.toContain("hidden");
    expect(styleOf(root, "sign-in-layer")).toBe("");
    expect(byId(root, "sign-in-layer-status")).toBeUndefined();
    expect(byId(root, "sign-in-layer-operator")).toBeUndefined();
    expect(allText(root)).not.toContain("Modal");
  });

  it("offers the same browser in a tab of its own, beside the countdown, while the frame is shown", () => {
    const link = part(draw(sessionOf()), "sign-in-layer-tab-link");

    expect(allText(link)).toBe(OPEN_IN_NEW_TAB_LABEL);
    expect(OPEN_IN_NEW_TAB_LABEL).toBe("Open in new tab");
    expect(attrsOf(link)).toMatchObject({ href: FRAME_URL, target: "_blank" });
    expect(
      byId(draw(sessionOf({ phase: "PREPARING" })), "sign-in-layer-tab-link"),
    ).toBeUndefined();
  });

  it("offers to save the login only where the machine can keep a browser, with no sentence under it", () => {
    const set: boolean[] = [];
    const offered = draw(
      sessionOf({ remember: { isOn: false, set: (isOn) => set.push(isOn) } }),
    );
    const checkbox = part(offered, "sign-in-layer-remember");
    (attrsOf(checkbox).onchange as (event: Event) => void)({
      target: { checked: true },
    } as unknown as Event);

    expect(allText(part(offered, "sign-in-layer-header"))).toContain(
      SAVE_LOGIN_LABEL,
    );
    expect(SAVE_LOGIN_LABEL).toBe("Save login");
    expect(allText(part(offered, "sign-in-layer-header"))).not.toContain(
      "remembered",
    );
    expect(attrsOf(checkbox).checked).toBe(false);
    expect(set).toEqual([true]);
    expect(byId(draw(sessionOf()), "sign-in-layer-remember")).toBeUndefined();
  });

  it("is closed by the close button in its corner, which ends the sign-in, and has no button reading Cancel", () => {
    const session = sessionOf();
    const root = draw(session);
    const close = part(root, "sign-in-layer-cancel");

    click(close);

    expect(attrsOf(close)["aria-label"]).toBe(CANCEL_SIGN_IN_LABEL);
    expect(session.asked).toEqual(["cancel"]);
    expect(() => buttonReading(root, "Cancel")).toThrow();
  });

  it("does nothing when what is outside it is clicked, and nothing on Escape", () => {
    const root = draw(sessionOf());

    expect(attrsOf(part(root, "sign-in-layer")).onclick).toBeUndefined();
    expect(attrsOf(part(root, "sign-in-layer")).onkeydown).toBeUndefined();
    expect(attrsOf(part(root, "sign-in-layer-card")).onclick).toBeUndefined();
  });

  it("stacks the countdown and the checkbox in a narrow window, and puts them on one line in a wide one, and gives a narrow window's frame the window", () => {
    const remember = { isOn: true, set: () => undefined };
    const narrow = draw(sessionOf({ remember }), PHONE_WINDOW);
    const wide = draw(sessionOf({ remember }));

    for (const root of [narrow, wide]) {
      const header = part(root, "sign-in-layer-header");
      expect(String(attrsOf(header).className)).toContain("flex-col");
      expect(byId(header, "sign-in-layer-title")).toBeDefined();
      expect(byId(header, "sign-in-layer-countdown")).toBeDefined();
      expect(byId(header, "sign-in-layer-remember")).toBeDefined();
      expect(byId(header, "sign-in-layer-cancel")).toBeDefined();
    }
    // Narrow: the countdown row and the checkbox row are rows of the header's own column.
    expect(byId(narrow, "sign-in-layer-detail-row")).toBeUndefined();
    expect(
      String(attrsOf(part(narrow, "sign-in-layer-remember-row")).className),
    ).not.toContain("ml-auto");
    // Wide: one row holds both, the checkbox pushed to its right end.
    const detailRow = part(wide, "sign-in-layer-detail-row");
    expect(byId(detailRow, "sign-in-layer-countdown")).toBeDefined();
    expect(byId(detailRow, "sign-in-layer-tab-link")).toBeDefined();
    expect(byId(detailRow, "sign-in-layer-remember")).toBeDefined();
    expect(
      String(attrsOf(part(wide, "sign-in-layer-remember-row")).className),
    ).toContain("ml-auto");
    // A wide window with nothing to count still puts the checkbox on that line, at its right end.
    const uncounted = draw(sessionOf({ remember, expiresAt: null }));
    expect(byId(uncounted, "sign-in-layer-countdown")).toBeUndefined();
    expect(
      byId(
        part(uncounted, "sign-in-layer-detail-row"),
        "sign-in-layer-remember",
      ),
    ).toBeDefined();
    expect(styleOf(narrow, "sign-in-layer-card")).toBe("width: 390px");
    expect(styleOf(narrow, "sign-in-layer-stage")).toBe(
      "width: 390px; height: 724px",
    );
    expect(
      String(attrsOf(part(narrow, "sign-in-layer-card")).className),
    ).not.toContain("rounded");
  });

  it("gives a wide window's card the frame's width, and no more", () => {
    const wide = draw(sessionOf(), { width: 1000, height: 1100 });

    expect(styleOf(wide, "sign-in-layer-card")).toBe("width: 968px");
    expect(
      String(attrsOf(part(wide, "sign-in-layer-card")).className),
    ).toContain("rounded");
  });
});

describe("the help dialogs", () => {
  it("are shut until asked for", () => {
    const root = draw(
      sessionOf({ remember: { isOn: true, set: () => undefined } }),
    );

    expect(allText(root)).not.toContain(REMOTE_DESKTOP_HELP_HEADING);
    expect(allText(root)).not.toContain(SAVE_LOGIN_HELP_PARAGRAPHS[0]);
  });

  it("explain the remote desktop from the title's info button, and close", () => {
    const layer = mounted(sessionOf());

    click(part(layer(), "sign-in-layer-remote-desktop-help"));
    const open = layer();
    const dialog = part(open, "sign-in-layer-remote-desktop-dialog");

    expect(allText(dialog)).toContain(REMOTE_DESKTOP_HELP_HEADING);
    expect(paragraphsOf(open, "sign-in-layer-remote-desktop-dialog")).toEqual([
      "Imbue Studio allows you to log in to anything.",
      "This is accomplished by using a remote desktop computer where you can log in securely without exposing " +
        "your credentials to any AI agent.",
      "The remote desktop browser experience is a little bit awkward, but there's no other way to be compatible " +
        "with everything on the internet. Pinch to zoom, tap to click, and use the text field to type or paste " +
        "your credentials.",
    ]);
    expect(
      collectVnodes(dialog)
        .filter((vnode) => vnode.tag === "em")
        .map(allText),
    ).toEqual(["anything", "everything"]);

    click(buttonLabelled(dialog, "Close"));

    expect(
      byId(layer(), "sign-in-layer-remote-desktop-dialog"),
    ).toBeUndefined();
  });

  it("explain Save login from the checkbox's info button", () => {
    const layer = mounted(
      sessionOf({ remember: { isOn: true, set: () => undefined } }),
    );

    click(part(layer(), "sign-in-layer-save-login-help"));
    const open = layer();

    expect(allText(part(open, "sign-in-layer-save-login-dialog"))).toContain(
      SAVE_LOGIN_HELP_HEADING,
    );
    expect(paragraphsOf(open, "sign-in-layer-save-login-dialog")).toEqual([
      "Checking 'Save login' keeps you signed in to this service for this workspace.",
      "This is useful if you have to grant more permissions, or if you want to use this service to sign in to " +
        "other services.",
      "All login data is saved in the secure container in your workspace where AI agents are unable to access " +
        "it without your explicit permission.",
    ]);
    expect(byId(open, "sign-in-layer-remote-desktop-dialog")).toBeUndefined();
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
});

describe("the layer of a sign-in in the person's own browser", () => {
  const LOGIN_URL = "https://provider.example/authorize?client_id=web&state=nonce.payload.41873";

  /** A session with no frame, whose login page is `url`. */
  function ownBrowserSessionOf(
    url: string | null,
    overrides: Partial<SignInSession> = {},
  ): SignInSession & { asked: string[] } {
    const session = sessionOf({ frameUrl: null, tabUrl: null, ...overrides });
    const ownBrowser = {
      url,
      isOpened: false,
      markOpened: () => {
        ownBrowser.isOpened = true;
        session.asked.push("opened");
      },
    };
    return Object.assign(session, { ownBrowser });
  }

  it("has no frame, no tab of a frame's, no checkbox and no word of a remote desktop, and says who finishes the sign-in", () => {
    const root = draw(ownBrowserSessionOf(LOGIN_URL));

    expect(allText(part(root, "sign-in-layer-title"))).toBe("Sign in to Slack");
    expect(byId(root, "sign-in-layer-stage")).toBeUndefined();
    expect(byId(root, "sign-in-layer-frame")).toBeUndefined();
    expect(byId(root, "sign-in-layer-tab-link")).toBeUndefined();
    expect(byId(root, "sign-in-layer-remember")).toBeUndefined();
    expect(byId(root, "sign-in-layer-remote-desktop-help")).toBeUndefined();
    expect(allText(part(root, "sign-in-layer-own-browser-notice"))).toBe(
      "You sign in in your own browser. Imbue finishes the sign-in on a machine it runs on Modal, which is shut " +
        "down when you are done.",
    );
    expect(allText(part(root, "sign-in-layer-countdown"))).toBe("9:30 left to finish signing in");
    expect(styleOf(root, "sign-in-layer-card")).toBe("width: 480px");
    expect(styleOf(draw(ownBrowserSessionOf(LOGIN_URL), PHONE_WINDOW), "sign-in-layer-card")).toBe("width: 390px");
  });

  it("says the sign-in is being prepared until there is a login page to open", () => {
    const root = draw(ownBrowserSessionOf(null));

    expect(allText(part(root, "sign-in-layer-own-browser"))).toContain("Preparing your sign-in");
    expect(byId(root, "sign-in-layer-own-browser-link")).toBeUndefined();
    expect(
      allText(part(draw(ownBrowserSessionOf(null, { phase: "PREPARING" })), "sign-in-layer-own-browser")),
    ).toContain("Preparing your sign-in");
  });

  it("offers the login page as a link that opens a tab with no handle on this window", () => {
    const root = draw(ownBrowserSessionOf(LOGIN_URL));
    const link = part(root, "sign-in-layer-own-browser-link");

    expect(allText(part(root, "sign-in-layer-own-browser-sentence"))).toBe(
      "Sign in to Slack in a new tab of this browser.",
    );
    expect(allText(link)).toBe("Continue to Slack");
    expect(link.tag).toBe("a");
    expect(attrsOf(link)).toMatchObject({ href: LOGIN_URL, target: "_blank", rel: "noopener noreferrer" });
  });

  it("says to finish in the other tab once the link was pressed, and offers the same page again", () => {
    const session = ownBrowserSessionOf(LOGIN_URL);
    const view = mounted(session);

    click(part(view(), "sign-in-layer-own-browser-link"));
    const root = view();
    const link = part(root, "sign-in-layer-own-browser-link");

    expect(session.asked).toEqual(["opened"]);
    expect(allText(part(root, "sign-in-layer-own-browser-sentence"))).toBe(
      "Finish signing in in the other tab. This page continues by itself.",
    );
    expect(allText(link)).toBe("Open the sign-in tab again");
    expect(attrsOf(link)).toMatchObject({ href: LOGIN_URL, target: "_blank", rel: "noopener noreferrer" });
  });

  it("says why a login failed in place of the link, and offers to try again", () => {
    const session = ownBrowserSessionOf(LOGIN_URL, {
      phase: "FAILED",
      failure: { status: 422, body: { code: "SIGN_IN_FAILED", detail: "access_denied" } },
    });
    const root = draw(session);

    click(buttonReading(root, "Try again"));

    expect(allText(part(root, "sign-in-layer-own-browser"))).toContain("Signing in to Slack didn't finish.");
    expect(byId(root, "sign-in-layer-own-browser-link")).toBeUndefined();
    expect(session.asked).toEqual(["retry"]);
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
