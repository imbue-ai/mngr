// The layer a browser sign-in is shown in, where the browser is one the page
// has to show: a streamed browser that runs somewhere else, in a frame
// (specs/sign-in-layer-cleanup/spec.md, section 4.1). The Shell draws it over
// everything a sign-in can be asked for from, whenever the platform has a
// session to show (`credentials.signInSession`).
//
// The frame is given its size before it is loaded and keeps it whether or
// not it can be seen: the streamed browser's viewer chooses its layout once,
// from the frame it finds itself in. So the size comes from the window alone,
// never from what the header happens to hold, and a session nobody has asked
// a sign-in of yet is drawn whole and kept out of sight.
//
// A sign-in whose login page the person opens in a tab of their own browser
// has no frame (specs/web-own-browser-sign-in/spec.md, section 4.8): the
// layer is a card with a button that opens the page, and says what goes on
// while they are away.

import m from "mithril";
import {
  OWN_BROWSER_NOTICE,
  OWN_BROWSER_OPEN_AGAIN_LABEL,
  OWN_BROWSER_OPENED_SENTENCE,
  OWN_BROWSER_PREPARING_SENTENCE,
  ownBrowserOpenLabel,
  ownBrowserSentence,
  shownSignInAction,
  latchkeyDetailOf,
  machineFailure,
} from "../../machine/wording";
import type { SignInOwnBrowser, SignInSession } from "../../platform/machine/signInSession";
import type { GettingCurrent } from "../../platform/workspace/routes";
import { ButtonLink } from "../components/Button";
import { ErrorNotice } from "../components/ErrorDisplay";
import { Icon16 } from "../components/Icon";
import {
  DialogCloseButton,
  Modal,
  dismissTopmostModal,
  topmostModalId,
} from "../components/Modal";
import { Spinner } from "../components/Spinner";

/** The streamed browser's display, in its own pixels. */
export const SIGN_IN_DISPLAY_WIDTH_PX = 1288;
export const SIGN_IN_DISPLAY_HEIGHT_PX = 806;

/** A window narrower than this is a phone's, or near enough: the card is the
 * window, and the frame takes the rest of it under the header. */
const NARROW_BELOW_PX = 700;
/** What a wider window keeps clear around the layer. */
const LAYER_MARGIN_PX = 16;
/** The room kept for the header above the frame in a window that is not
 * narrow, whatever the header holds. */
const HEADER_RESERVE_PX = 112;
/** The room kept for the header in a narrow window: its three rows, with the
 * countdown's row wrapped onto two lines as it is at 320 pixels of width. */
const NARROW_HEADER_RESERVE_PX = 120;
/** The least height the frame is given in a narrow window, below which the
 * card is taller than the window and the layer scrolls. */
const MIN_NARROW_FRAME_HEIGHT_PX = 240;
/** The height the frame is given in a wide window too short to hold it under
 * the header, where the window itself is that tall: the layer then scrolls,
 * and the frame fits the window once the header is scrolled away. */
const SHORT_WINDOW_FRAME_HEIGHT_PX = 400;
/** The width of the card of a sign-in with no frame, in a window that is not
 * narrow. */
const OWN_BROWSER_CARD_WIDTH_PX = 480;

export const SAVE_LOGIN_LABEL = "Save login";
export const PREPARING_BROWSER_SENTENCE = "Preparing a sign-in browser";
export const OPEN_IN_NEW_TAB_LABEL = "Open in new tab";
export const CANCEL_SIGN_IN_LABEL = "Cancel sign-in";

/** One run of a help paragraph, emphasized or plain. */
export interface HelpSegment {
  readonly text: string;
  readonly isEmphasized: boolean;
}

export const REMOTE_DESKTOP_HELP_HEADING = "Signing in via remote desktop";
export const REMOTE_DESKTOP_HELP_BUTTON_LABEL =
  "About signing in via remote desktop";
export const REMOTE_DESKTOP_HELP_PARAGRAPHS: readonly (readonly HelpSegment[])[] =
  [
    [
      { text: "Imbue Studio allows you to log in to ", isEmphasized: false },
      { text: "anything", isEmphasized: true },
      { text: ".", isEmphasized: false },
    ],
    [
      {
        text:
          "This is accomplished by using a remote desktop computer where you can log in securely without " +
          "exposing your credentials to any AI agent.",
        isEmphasized: false,
      },
    ],
    [
      {
        text:
          "The remote desktop browser experience is a little bit awkward, but there's no other way to be " +
          "compatible with ",
        isEmphasized: false,
      },
      { text: "everything", isEmphasized: true },
      {
        text:
          " on the internet. Pinch to zoom, tap to click, and use the text field to type or paste your " +
          "credentials.",
        isEmphasized: false,
      },
    ],
  ];

export const SAVE_LOGIN_HELP_HEADING = "Save login";
export const SAVE_LOGIN_HELP_BUTTON_LABEL = "About Save login";
export const SAVE_LOGIN_HELP_PARAGRAPHS: readonly string[] = [
  "Checking 'Save login' keeps you signed in to this service for this workspace.",
  "This is useful if you have to grant more permissions, or if you want to use this service to sign in to " +
    "other services.",
  "All login data is saved in the secure container in your workspace where AI agents are unable to access it " +
    "without your explicit permission.",
];

const COUNTDOWN_URGENT_BELOW_MS = 60_000;
const TICK_MS = 1_000;

type HelpDialog = "REMOTE_DESKTOP" | "SAVE_LOGIN";
export const REMOTE_DESKTOP_HELP_DIALOG_ID =
  "sign-in-layer-remote-desktop-dialog";
export const SAVE_LOGIN_HELP_DIALOG_ID = "sign-in-layer-save-login-dialog";

/** Put away the help dialog open over the layer, if one is, reporting whether
 * one was. The shell gives the layer every Escape while it is shown, since a
 * stray one meant for the streamed browser must not end the sign-in
 * (specs/sign-in-layer-cleanup/spec.md, D5), and this is the one thing the key
 * may do there: a Modal under the layer, such as the dialog the sign-in was
 * asked from, is not reached. */
export function dismissSignInHelpDialog(): boolean {
  const top = topmostModalId();
  if (
    top !== REMOTE_DESKTOP_HELP_DIALOG_ID &&
    top !== SAVE_LOGIN_HELP_DIALOG_ID
  )
    return false;
  return dismissTopmostModal();
}

export interface WindowSize {
  readonly width: number;
  readonly height: number;
}

export interface SignInFrameLayout {
  readonly width: number;
  readonly height: number;
  readonly isNarrow: boolean;
}

/** The size the frame is drawn at in a window. In a narrow window it is the
 * window's width and the rest of its height under the header. In a wide one
 * it is the display's shape, as large as the window allows, and never larger
 * than the display itself, at which a pixel of the display is a pixel of the
 * screen. */
export function signInFrameLayout(windowSize: WindowSize): SignInFrameLayout {
  const isNarrow = windowSize.width < NARROW_BELOW_PX;
  if (isNarrow)
    return {
      width: windowSize.width,
      height: Math.max(
        windowSize.height - NARROW_HEADER_RESERVE_PX,
        MIN_NARROW_FRAME_HEIGHT_PX,
      ),
      isNarrow,
    };
  const widthScale =
    (windowSize.width - 2 * LAYER_MARGIN_PX) / SIGN_IN_DISPLAY_WIDTH_PX;
  const heightScale =
    Math.max(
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
  if (session.expiresAt === null) return null;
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
  preparingSentence: string,
): m.Children {
  if (session.phase === "SIGNING_IN") return null;
  if (session.phase === "PREPARING") return statusLine(preparingSentence);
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

const ICON_BUTTON_CLASS =
  "inline-flex items-center justify-center shrink-0 rounded-md text-tertiary hover:text-primary " +
  "hover:bg-fill-hover cursor-pointer";

function infoButton(
  id: string,
  label: string,
  onclick: () => void,
): m.Children {
  return m(
    "button",
    {
      type: "button",
      id,
      class: `${ICON_BUTTON_CLASS} w-6 h-6`,
      "aria-label": label,
      "data-tooltip": label,
      onclick,
    },
    m(Icon16, { name: "info", size: "md" }),
  );
}

function rememberRow(
  session: SignInSession,
  openHelp: () => void,
  /** Whether the row shares a line with the countdown and sits at its far end. */
  isAtLineEnd: boolean,
): m.Children {
  const remember = session.remember;
  if (remember === null) return null;
  const isSettled =
    session.phase === "REMEMBERING" || session.phase === "EXPIRED";
  return m(
    "div",
    {
      id: "sign-in-layer-remember-row",
      class:
        "flex items-center gap-2 min-w-0" + (isAtLineEnd ? " ml-auto" : ""),
    },
    [
      m("label", { class: "flex items-center gap-2 cursor-pointer min-w-0" }, [
        m("input", {
          type: "checkbox",
          id: "sign-in-layer-remember",
          class: "shrink-0",
          checked: remember.isOn,
          disabled: isSettled,
          onchange: (event: Event) =>
            remember.set((event.target as HTMLInputElement).checked),
        }),
        m("span", { class: "type-body text-primary" }, SAVE_LOGIN_LABEL),
      ]),
      infoButton(
        "sign-in-layer-save-login-help",
        SAVE_LOGIN_HELP_BUTTON_LABEL,
        openHelp,
      ),
    ],
  );
}

function header(
  session: SignInSession,
  service: string,
  nowMs: number,
  openHelp: (dialog: HelpDialog) => void,
  /** A narrow window stacks the countdown and the checkbox; a wide one puts them on one line, the checkbox at
   * its right end. */
  isNarrow: boolean,
): m.Children {
  const countdown = signInCountdown(session, nowMs);
  const isFrameShown = session.phase === "SIGNING_IN";
  const countdownRow =
    countdown === null
      ? null
      : m(
          "div",
          {
            id: "sign-in-layer-countdown-row",
            class: "flex flex-wrap items-baseline gap-x-3 gap-y-1 min-w-0",
          },
          [
            m(
              "p",
              {
                id: "sign-in-layer-countdown",
                class:
                  "type-helper " +
                  (countdown.isUrgent ? "text-important" : "text-secondary"),
              },
              countdown.text,
            ),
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
                  OPEN_IN_NEW_TAB_LABEL,
                )
              : null,
          ],
        );
  const remember = rememberRow(
    session,
    () => openHelp("SAVE_LOGIN"),
    !isNarrow,
  );
  const lowerRows =
    isNarrow || (countdownRow === null && remember === null)
      ? [countdownRow, remember]
      : [
          m(
            "div",
            {
              id: "sign-in-layer-detail-row",
              class: "flex flex-wrap items-center gap-x-3 gap-y-1",
            },
            [countdownRow, remember],
          ),
        ];
  return m(
    "div",
    { id: "sign-in-layer-header", class: "flex flex-col gap-2 px-4 py-3" },
    [
      m("div", { class: "flex items-center gap-2 min-w-0" }, [
        m(
          "h2",
          {
            id: "sign-in-layer-title",
            class: "type-heading text-primary truncate min-w-0",
          },
          session.ownBrowser === null ? `Sign in to ${service} via remote desktop` : `Sign in to ${service}`,
        ),
        session.ownBrowser === null
          ? infoButton(
              "sign-in-layer-remote-desktop-help",
              REMOTE_DESKTOP_HELP_BUTTON_LABEL,
              () => openHelp("REMOTE_DESKTOP"),
            )
          : null,
        m(
          "button",
          {
            type: "button",
            id: "sign-in-layer-cancel",
            class: `${ICON_BUTTON_CLASS} w-8 h-8 ml-auto`,
            "aria-label": CANCEL_SIGN_IN_LABEL,
            "data-tooltip": CANCEL_SIGN_IN_LABEL,
            onclick: () => session.cancel(),
          },
          m(Icon16, { name: "close", size: "lg" }),
        ),
      ]),
      ...lowerRows,
    ],
  );
}

/** What a sign-in in the person's own browser shows in place of a frame: the
 * step that is under way or failed, and while they are signing in the button
 * that opens the login page. The page is opened by a click on that link and
 * by nothing else, so no browser blocks it, and it gets no handle on this
 * window. */
function ownBrowserBody(
  session: SignInSession,
  ownBrowser: SignInOwnBrowser,
  service: string,
  gettingCurrent: GettingCurrent,
): m.Children {
  const panel = statusPanel(session, service, gettingCurrent, OWN_BROWSER_PREPARING_SENTENCE);
  if (panel !== null) return panel;
  if (ownBrowser.url === null) return statusLine(OWN_BROWSER_PREPARING_SENTENCE);
  return [
    m(
      "p",
      { id: "sign-in-layer-own-browser-sentence", class: "type-body text-primary" },
      ownBrowser.isOpened ? OWN_BROWSER_OPENED_SENTENCE : ownBrowserSentence(service),
    ),
    m(
      ButtonLink,
      {
        id: "sign-in-layer-own-browser-link",
        href: ownBrowser.url,
        target: "_blank",
        rel: "noopener noreferrer",
        variant: ownBrowser.isOpened ? "secondary" : "primary",
        onclick: () => ownBrowser.markOpened(),
      },
      ownBrowser.isOpened ? OWN_BROWSER_OPEN_AGAIN_LABEL : ownBrowserOpenLabel(service),
    ),
  ];
}

/** The streamed browser's frame, at the size the window gives it, with what
 * stands over it while the browser is not the thing to look at. */
function frameStage(
  session: SignInSession,
  service: string,
  layout: SignInFrameLayout,
  isShown: boolean,
  panel: m.Children,
): m.Children {
  return m(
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
                  (isShown && panel === null ? "" : "; visibility: hidden"),
              }),
            ],
      ),
      panel === null
        ? null
        : m(
            "div",
            {
              id: "sign-in-layer-status",
              class: "absolute inset-0 flex items-center justify-center p-4",
            },
            panel,
          ),
    ],
  );
}

function helpParagraph(segments: readonly HelpSegment[]): m.Children {
  return m(
    "p",
    { class: "type-body text-secondary" },
    segments.map((segment) =>
      segment.isEmphasized ? m("em", segment.text) : segment.text,
    ),
  );
}

function helpDialog(
  id: string,
  heading: string,
  paragraphs: m.Children[],
  isOpen: boolean,
  onClose: () => void,
): m.Children {
  return m(Modal, { id, isOpen, size: "sm", cardExtra: "relative", onClose }, [
    m(DialogCloseButton, { onClose }),
    m("div", { class: "flex flex-col gap-3" }, [
      m("h2", { class: "type-heading pr-8" }, heading),
      ...paragraphs,
    ]),
  ]);
}

/** The layer drawn from a session, with no DOM of its own to read. */
export function SignInLayer(): m.Component<SignInLayerAttrs> {
  let tick: ReturnType<typeof setInterval> | null = null;
  let isWatchingResize = false;
  let openDialog: HelpDialog | null = null;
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
    if (session === null) openDialog = null;
  }

  const closeDialog = (): void => {
    openDialog = null;
  };

  return {
    oncreate: (vnode) => watch(vnode.attrs.session),
    onupdate: (vnode) => watch(vnode.attrs.session),
    onremove: () => watch(null),
    view(vnode) {
      const { session, windowSize, nowMs, gettingCurrent } = vnode.attrs;
      if (session === null) return null;
      const isShown = isSignInLayerShown(session);
      // A dialog is the shown layer's alone: a sign-in that ended under one
      // may be followed by a browser readied for the next, which is drawn
      // out of sight and must not keep the dialog up, or bring it back.
      if (!isShown) openDialog = null;
      const service = session.service ?? "";
      const layout = signInFrameLayout(windowSize);
      const { ownBrowser } = session;
      const panel =
        isShown && ownBrowser === null
          ? statusPanel(session, service, gettingCurrent, PREPARING_BROWSER_SENTENCE)
          : null;
      const cardWidth = layout.isNarrow
        ? windowSize.width
        : ownBrowser === null
          ? layout.width
          : OWN_BROWSER_CARD_WIDTH_PX;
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
        [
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
              header(
                session,
                service,
                nowMs,
                (dialog) => {
                  openDialog = dialog;
                },
                layout.isNarrow,
              ),
              ownBrowser === null
                ? frameStage(session, service, layout, isShown, panel)
                : m("div", { id: "sign-in-layer-own-browser", class: "flex flex-col items-start gap-3 px-4 pb-4" }, [
                    m(
                      "p",
                      { id: "sign-in-layer-own-browser-notice", class: "type-helper text-secondary" },
                      OWN_BROWSER_NOTICE,
                    ),
                    ownBrowserBody(session, ownBrowser, service, gettingCurrent),
                  ]),
            ],
          ),
          // Drawn after the card, so that they paint over the layer, which
          // shares their z-index.
          helpDialog(
            REMOTE_DESKTOP_HELP_DIALOG_ID,
            REMOTE_DESKTOP_HELP_HEADING,
            REMOTE_DESKTOP_HELP_PARAGRAPHS.map(helpParagraph),
            openDialog === "REMOTE_DESKTOP",
            closeDialog,
          ),
          helpDialog(
            SAVE_LOGIN_HELP_DIALOG_ID,
            SAVE_LOGIN_HELP_HEADING,
            SAVE_LOGIN_HELP_PARAGRAPHS.map((text) =>
              helpParagraph([{ text, isEmphasized: false }]),
            ),
            openDialog === "SAVE_LOGIN",
            closeDialog,
          ),
        ],
      );
    },
  };
}
