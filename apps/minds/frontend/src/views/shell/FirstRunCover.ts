// The cover over a new workspace while it loads: the creation page's welcome, carried on over the
// workspace's frame under the title bar. The workspace loads beneath it; once the workspace reports its provider
// ask on screen the cover says it is ready, then fades away (models/firstRunCover.ts). Over a workspace created
// with an app, what installing it came to stands above "Your workspace is ready!" and the cover waits for
// Continue: the workspace is there whatever the install came to, and its welcome chat is where an install that
// fell short is tried again.

import m from "mithril";
import { firstRunCover } from "../../models/firstRunCover";
import { isReducedMotion } from "../../models/wash";
import { appInstallNote, firstRunWelcome, readyStatus, settingUpStatus } from "../pages/create/FirstRunWelcome";

export const OPENING_WORKSPACE_LINE = "Just a sec, we're opening your workspace";

const FADE_OUT_MS = 400;

export interface FirstRunCoverAttrs {
  /** The route on screen: the cover belongs to the creation page's route and the workspace's, and drops on any other. */
  routePath: string;
}

function isCoveredRoute(routePath: string): boolean {
  return routePath.startsWith("/workspace/") || routePath.startsWith("/creating/");
}

/** Fade the cover out before mithril removes it, revealing the workspace beneath and letting clicks through to it;
 * at once under reduced motion. */
function fadeOut(element: Element): Promise<void> | undefined {
  if (isReducedMotion() || typeof element.animate !== "function") return undefined;
  if (element instanceof HTMLElement) element.style.pointerEvents = "none";
  const fade = element.animate([{ opacity: 1 }, { opacity: 0 }], {
    duration: FADE_OUT_MS,
    easing: "ease-out",
    fill: "forwards",
  });
  return fade.finished.then(() => undefined);
}

export function FirstRunCover(): m.Component<FirstRunCoverAttrs> {
  // The attempt whose installer's words are open, so a later attempt's cover starts with them closed.
  let appInstallDetailOpenFor: string | null = null;
  return {
    view(vnode) {
      const state = firstRunCover.state;
      if (state === null) return null;
      if (!isCoveredRoute(vnode.attrs.routePath)) {
        // The user went somewhere else (the home page, settings): the workspace is theirs to come back to uncovered.
        queueMicrotask(() => firstRunCover.lower());
        return null;
      }
      return m(
        "div",
        {
          id: "first-run-cover",
          class: "fixed inset-x-0 bottom-0 top-(--titlebar-height) z-[90] overflow-y-auto",
          onbeforeremove: (removed: m.VnodeDOM) => fadeOut(removed.dom),
        },
        firstRunWelcome({
          id: "first-run-cover-welcome",
          attemptId: state.createAttemptId,
          heading: state.heading,
          status: !state.isReady
            ? settingUpStatus(OPENING_WORKSPACE_LINE, 100)
            : state.appInstall === null
              ? readyStatus()
              : readyStatus(
                  appInstallNote(state.appInstall, appInstallDetailOpenFor === state.createAttemptId, () => {
                    appInstallDetailOpenFor =
                      appInstallDetailOpenFor === state.createAttemptId ? null : state.createAttemptId;
                  }),
                  () => firstRunCover.lower(),
                ),
        }),
      );
    },
  };
}
