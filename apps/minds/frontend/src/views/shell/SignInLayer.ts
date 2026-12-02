// The layer a browser sign-in is shown in, where the browser is one the page
// has to show: a streamed browser that runs somewhere else, in a frame
// (specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md, section
// 4.9). The Shell draws it over everything a sign-in can be asked for from,
// whenever the platform has a session to show (`credentials.signInSession`).
//
// The frame is given its size before it is loaded and keeps it whether or
// not it can be seen: the streamed browser's viewer chooses its layout once,
// from the frame it finds itself in. So the size comes from the window alone,
// never from what the header happens to hold, and a session nobody has asked
// a sign-in of yet is drawn whole and kept out of sight.

import m from "mithril";
import {
  shownSignInAction,
  latchkeyDetailOf,
  machineFailure,
} from "../../machine/wording";
import type { SignInSession } from "../../platform/machine/signInSession";
import type { GettingCurrent } from "../../platform/workspace/routes";
import { Button } from "../components/Button";
import { ErrorNotice } from "../components/ErrorDisplay";
import { Spinner } from "../components/Spinner";

/** The streamed browser's display, in its own pixels. */
export const SIGN_IN_DISPLAY_WIDTH_PX = 1288;
export const SIGN_IN_DISPLAY_HEIGHT_PX = 806;

/** A window narrower than this stacks the header's parts, and gives the
 * frame its whole width. */
const NARROW_BELOW_PX = 700;
/** What a wider window keeps clear around the layer. */
const LAYER_MARGIN_PX = 16;
/** The room kept for the header above the frame in a window that is not
 * narrow, whatever the header holds. */
const HEADER_RESERVE_PX = 112;
/** The height the frame is given in a window too short to hold it under the
 * header, where the window itself is that tall: the layer then scrolls, and
 * the frame fits the window once the header is scrolled away. */
const SHORT_WINDOW_FRAME_HEIGHT_PX = 400;
/** The least width the header's parts need side by side, which a window that
 * is not narrow gives them where it can. */
const MIN_CARD_WIDTH_PX = 860;

export const SIGN_IN_OPERATOR_NOTICE =
  "This browser is run by Imbue on Modal. It is closed when you finish signing in.";
export const REMEMBER_BROWSER_LABEL = "Remember this browser on this workspace";
export const REMEMBER_BROWSER_HELP =
  "A remembered browser is kept on this workspace's machine and opened again the next time you sign in.";
export const PREPARING_BROWSER_SENTENCE = "Preparing a sign-in browser";
export const BLANK_FRAME_LINK_LABEL = "Window blank? Open it in a new tab";

const COUNTDOWN_URGENT_BELOW_MS = 60_000;
const TICK_MS = 1_000;

export interface WindowSize {
  readonly width: number;
  readonly height: number;
}

export interface SignInFrameLayout {
  readonly width: number;
  readonly height: number;
  readonly isNarrow: boolean;
}

/** The size the frame is drawn at in a window: the display's shape, as large
 * as the window allows, and never larger than the display itself, at which a
 * pixel of the display is a pixel of the screen. */
export function signInFrameLayout(windowSize: WindowSize): SignInFrameLayout {
  const isNarrow = windowSize.width < NARROW_BELOW_PX;
  const widthScale =
    (isNarrow ? windowSize.width : windowSize.width - 2 * LAYER_MARGIN_PX) /
    SIGN_IN_DISPLAY_WIDTH_PX;
  const heightScale = isNarrow
    ? 1
    : Math.max(
        windowSize.height - 2 * LAYER_MARGIN_PX - HEADER_RESERVE_PX,
        Math.min(windowSize.height, SHORT_WINDOW_FRAME_HEIGHT_PX),
      ) / SIGN_IN_DISPLAY_HEIGHT_PX;
  const scale = Math.min(1, widthScale, heightScale);
  return {
    width: Math.round(SIGN_IN_DISPLAY_WIDTH_PX * scale),
    height: Math.round(SIGN_IN_DISPLAY_HEIGHT_PX * scale),
    isNarrow,
  };
}

/** "N:NN left to finish signing in", or null while no time is being counted. */
export function signInCountdown(
  session: SignInSession,
  nowMs: number,
): { text: string; isUrgent: boolean } | null {
  if (session.expiresAt === null || session.notice !== null) return null;
  if (
    session.phase === "DELIVERING" ||
    session.phase === "REMEMBERING" ||
    session.phase === "EXPIRED"
  )
    return null;
  const leftMs = Math.max(0, session.expiresAt - nowMs);
  const seconds = Math.ceil(leftMs / 1000);
  return {
    text: `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")} left to finish signing in`,
    isUrgent: leftMs < COUNTDOWN_URGENT_BELOW_MS,
  };
}

/** Whether the layer can be seen. A session nobody has asked a sign-in of is
 * drawn for its frame alone. */
export function isSignInLayerShown(session: SignInSession | null): boolean {
  return session !== null && session.service !== null;
}

export interface SignInLayerAttrs {
  session: SignInSession | null;
  windowSize: WindowSize;
  nowMs: number;
  /** How the client the layer is drawn in gets current, which words a
   * failure that asks for it. */
  gettingCurrent: GettingCurrent;
}

function statusLine(sentence: string): m.Children {
  return m("div", { class: "flex items-center gap-3" }, [
    m(Spinner, { size: "md" }),
    m("p", { class: "type-body text-secondary" }, sentence),
  ]);
}

/** What stands where the browser would be while it is not the thing to look
 * at; null while the person is signing in. */
function statusPanel(
  session: SignInSession,
  service: string,
  gettingCurrent: GettingCurrent,
): m.Children {
  if (session.notice !== null)
    return m("div", { class: "flex flex-col items-center gap-4" }, [
      m(
        "p",
        { class: "type-body text-primary" },
        `You're signed in to ${service}.`,
      ),
      m(
        Button,
        {
          variant: "primary",
          id: "sign-in-layer-close",
          onclick: () => session.cancel(),
        },
        "Close",
      ),
    ]);
  if (session.phase === "SIGNING_IN") return null;
  if (session.phase === "PREPARING")
    return statusLine(PREPARING_BROWSER_SENTENCE);
  if (session.phase === "DELIVERING")
    return statusLine(`Connecting ${service} to this workspace`);
  if (session.phase === "REMEMBERING") return statusLine("Finishing up");
  const failure = session.failure ?? { status: 0, body: null };
  const worded = machineFailure(
    shownSignInAction(service, latchkeyDetailOf(failure)),
    failure,
    gettingCurrent,
  );
  return m(ErrorNotice, {
    id: "sign-in-layer-failure",
    error: worded.error,
    // A report's form opens under this layer, where it cannot be filled in.
    isBugReportOffered: false,
    actions: [
      {
        label: session.phase === "EXPIRED" ? "Start over" : "Try again",
        onclick: () => session.retry(),
      },
    ],
    extra: "max-w-[480px]",
  });
}

function rememberChoice(session: SignInSession): m.Children {
  const remember = session.remember;
  if (remember === null) return null;
  const isSettled =
    session.phase === "REMEMBERING" || session.phase === "EXPIRED";
  return m(
    "label",
    { class: "flex items-start gap-2 cursor-pointer min-w-0" },
    [
      m("input", {
        type: "checkbox",
        id: "sign-in-layer-remember",
        class: "mt-1 shrink-0",
        checked: remember.isOn,
        disabled: isSettled,
        onchange: (event: Event) =>
          remember.set((event.target as HTMLInputElement).checked),
      }),
      m("span", { class: "flex flex-col min-w-0" }, [
        m("span", { class: "type-body text-primary" }, REMEMBER_BROWSER_LABEL),
        m(
          "span",
          { class: "type-helper text-tertiary" },
          REMEMBER_BROWSER_HELP,
        ),
      ]),
    ],
  );
}

function header(
  session: SignInSession,
  service: string,
  nowMs: number,
  isNarrow: boolean,
): m.Children {
  const countdown = signInCountdown(session, nowMs);
  const isFrameShown =
    session.phase === "SIGNING_IN" && session.notice === null;
  return m(
    "div",
    {
      id: "sign-in-layer-header",
      class: isNarrow
        ? "flex flex-col gap-3 px-4 py-3"
        : "flex items-start gap-6 px-4 py-3",
    },
    [
      m("div", { class: "flex flex-col gap-0.5 min-w-0 shrink-0" }, [
        m(
          "h2",
          { id: "sign-in-layer-title", class: "type-heading text-primary" },
          `Sign in to ${service}`,
        ),
        countdown === null
          ? null
          : m(
              "p",
              {
                id: "sign-in-layer-countdown",
                class:
                  "type-helper " +
                  (countdown.isUrgent ? "text-important" : "text-secondary"),
              },
              countdown.text,
            ),
      ]),
      m("div", { class: "flex-1 min-w-0" }, rememberChoice(session)),
      m("div", { class: "flex items-center gap-4 shrink-0" }, [
        isFrameShown && session.tabUrl !== null
          ? m(
              "a",
              {
                id: "sign-in-layer-tab-link",
                href: session.tabUrl,
                target: "_blank",
                rel: "noopener noreferrer",
                class: "type-helper text-accent hover:underline",
              },
              BLANK_FRAME_LINK_LABEL,
            )
          : null,
        // Once there is something to read and close, its own button closes it.
        session.notice === null
          ? m(
              Button,
              {
                variant: "secondary",
                id: "sign-in-layer-cancel",
                onclick: () => session.cancel(),
              },
              "Cancel",
            )
          : null,
      ]),
    ],
  );
}

/** The layer drawn from a session, with no DOM of its own to read. */
export function SignInLayer(): m.Component<SignInLayerAttrs> {
  let tick: ReturnType<typeof setInterval> | null = null;
  let isWatchingResize = false;
  const redraw = (): void => m.redraw();

  /** Keep the countdown and the frame's size current while there is a
   * session, and ask for nothing while there is none. */
  function watch(session: SignInSession | null): void {
    const isCounting = session !== null && session.expiresAt !== null;
    if (isCounting && tick === null) tick = setInterval(redraw, TICK_MS);
    if (!isCounting && tick !== null) {
      clearInterval(tick);
      tick = null;
    }
    const isSized = session !== null;
    if (isSized && !isWatchingResize) window.addEventListener("resize", redraw);
    if (!isSized && isWatchingResize)
      window.removeEventListener("resize", redraw);
    isWatchingResize = isSized;
  }

  return {
    oncreate: (vnode) => watch(vnode.attrs.session),
    onupdate: (vnode) => watch(vnode.attrs.session),
    onremove: () => watch(null),
    view(vnode) {
      const { session, windowSize, nowMs, gettingCurrent } = vnode.attrs;
      if (session === null) return null;
      const isShown = isSignInLayerShown(session);
      const service = session.service ?? "";
      const layout = signInFrameLayout(windowSize);
      const panel = isShown
        ? statusPanel(session, service, gettingCurrent)
        : null;
      const cardWidth = layout.isNarrow
        ? windowSize.width
        : Math.max(
            layout.width,
            Math.min(MIN_CARD_WIDTH_PX, windowSize.width - 2 * LAYER_MARGIN_PX),
          );
      return m(
        "div",
        {
          id: "sign-in-layer",
          role: "dialog",
          "aria-modal": "true",
          "aria-labelledby": "sign-in-layer-title",
          "aria-hidden": isShown ? undefined : "true",
          class: "fixed inset-0 z-[110] flex overflow-auto bg-surface-overlay",
          // Kept out of sight, and never taken out of the layout: a frame
          // that is not laid out has no size for its viewer to read.
          style: isShown ? "" : "visibility: hidden; pointer-events: none",
        },
        m(
          "div",
          {
            id: "sign-in-layer-card",
            class:
              "flex flex-col shrink-0 bg-surface-primary shadow-overlay overflow-hidden " +
              // Centred by its margins, which keep its top in reach in a
              // window too short for it.
              (layout.isNarrow
                ? "mb-auto"
                : "m-auto rounded-xl border border-default"),
            style: `width: ${cardWidth}px`,
          },
          [
            header(session, service, nowMs, layout.isNarrow),
            m(
              "p",
              {
                id: "sign-in-layer-operator",
                class: "type-helper text-tertiary px-4 pb-2",
              },
              SIGN_IN_OPERATOR_NOTICE,
            ),
            m(
              "div",
              {
                id: "sign-in-layer-stage",
                class: "relative self-center bg-fill-subtle",
                style: `width: ${layout.width}px; height: ${layout.height}px`,
              },
              [
                // A holder of its own, so that the frame is the same element
                // whatever is drawn beside it, and another one only for
                // another address: a sign-in that starts over in another
                // browser loads another frame.
                m(
                  "div",
                  { class: "absolute inset-0" },
                  session.frameUrl === null
                    ? []
                    : [
                        m("iframe", {
                          key: session.frameUrl,
                          id: "sign-in-layer-frame",
                          src: session.frameUrl,
                          title: `The browser you sign in to ${service} with`,
                          allow: "clipboard-read; clipboard-write; autoplay",
                          class: "border-0",
                          style:
                            `width: ${layout.width}px; height: ${layout.height}px` +
                            (isShown && panel === null
                              ? ""
                              : "; visibility: hidden"),
                        }),
                      ],
                ),
                panel === null
                  ? null
                  : m(
                      "div",
                      {
                        id: "sign-in-layer-status",
                        class:
                          "absolute inset-0 flex items-center justify-center p-4",
                      },
                      panel,
                    ),
              ],
            ),
            session.notice === null
              ? null
              : m(
                  "p",
                  {
                    id: "sign-in-layer-notice",
                    role: "status",
                    class: "type-body text-secondary px-4 py-3",
                  },
                  session.notice,
                ),
          ],
        ),
      );
    },
  };
}
