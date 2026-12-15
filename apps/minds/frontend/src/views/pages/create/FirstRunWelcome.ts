// The creation page's one layout (specs/onboarding-tweaks): its heading and whatever stands under it (the build's
// progress or its failure, then, for a workspace created with an app, that it is ready). Drawn by the creation page
// while the workspace is built, and by the shell's cover over the workspace while it loads
// (views/shell/FirstRunCover.ts), so the two read as one screen.

import m from "mithril";
import type { AppInstallStatus } from "../../../models/create";

/** The toggle under an app install that fell short, which opens the installer's own words. */
export const APP_INSTALL_DETAILS_LABEL = "See details";
export const WORKSPACE_READY_LINE = "Your workspace is ready!";
export const CONTINUE_LABEL = "Continue";

/** For a status taller than the height the welcome keeps under its heading: it takes exactly that height, and what
 * is left of it hangs below, so the heading stands where it does over a status that fits. */
export const HANGING_STATUS_CLASS = "h-[120px]";

export interface FirstRunWelcomeAttrs {
  /** The element's id: the creation page's is `creating`. */
  id: string;
  attemptId: string;
  heading: string;
  /** What stands under the heading. */
  status: m.Children;
  /** Keyed vnodes drawn over the page (the retry form's modal). */
  overlays?: m.Children[];
}

/** The welcome, whole. */
export function firstRunWelcome(attrs: FirstRunWelcomeAttrs): m.Children {
  return m(
    "div",
    {
      id: attrs.id,
      "data-agent-id": attrs.attemptId,
      "data-first-run": "true",
      class: "first-run light flex min-h-full w-full flex-col items-center justify-center px-6 py-16",
    },
    // Every child is keyed: Mithril rejects a fragment that mixes keyed vnodes with unkeyed ones, and the
    // overlays come and go.
    [
      m(
        "h1",
        { key: "heading", id: "creating-welcome", class: "first-run-title text-center" },
        attrs.heading,
      ),
      // One height for whatever stands here (progress, opening, ready), so the heading above it never moves
      // as one gives way to the next. A taller status keeps to it with HANGING_STATUS_CLASS.
      m("div", { key: "status", class: "flex min-h-[120px] w-full flex-col items-center" }, attrs.status),
      ...(attrs.overlays ?? []),
    ],
  );
}

/** The thin bar under its line, as wide as the line (an empty `line` draws the bar alone, at its least width),
 * while something is still being readied, with anything more under them. The line stands close under the heading
 * and the bar 48px under whichever is above it, the space the workspace's provider page keeps over its tiles. */
export function settingUpStatus(line: string, percent: number, extra: m.Children[] = []): m.Children {
  return m("div", { class: "flex flex-col items-center" }, [
    m("div", { class: "flex w-fit min-w-[280px] flex-col" }, [
      line === "" ? null : m("p", { id: "creating-setting-up", class: "first-run-lead mt-2" }, line),
      m(
        "div",
        { class: "first-run-bar mt-12 h-1 w-full overflow-hidden rounded-full" },
        m("div", {
          id: "creating-welcome-bar",
          class: "h-full rounded-full transition-[width] duration-300 ease-out",
          style: `width: ${percent.toFixed(1)}%`,
        }),
      ),
    ]),
    ...extra,
  ]);
}

/** What installing the workspace's app came to, with the installer's own words behind a toggle when it gave any. */
export function appInstallNote(
  appInstall: AppInstallStatus,
  isDetailOpen: boolean,
  onToggleDetail: () => void,
): m.Children {
  return m("div", { class: "flex flex-col items-center gap-2" }, [
    m("p", { id: "creating-app-install", class: "first-run-lead max-w-[720px] text-center" }, appInstall.message),
    appInstall.detail === ""
      ? null
      : m(
          "button",
          {
            id: "creating-app-install-details",
            type: "button",
            class: "first-run-link first-run-link--plain type-body",
            "aria-expanded": String(isDetailOpen),
            onclick: onToggleDetail,
          },
          APP_INSTALL_DETAILS_LABEL,
        ),
    appInstall.detail !== "" && isDetailOpen
      ? m(
          "pre",
          {
            id: "creating-app-install-details-panel",
            class:
              "w-[min(720px,90vw)] type-helper font-mono bg-fill-subtle rounded-md p-3 max-h-[22vh] " +
              "overflow-y-auto whitespace-pre-wrap text-left",
          },
          appInstall.detail,
        )
      : null,
  ]);
}

/** "Your workspace is ready!" under `note` (what installing the workspace's app came to), with Continue for the
 * user to press once they have read the note. */
export function readyStatus(note: m.Children, onContinue: () => void): m.Children {
  return m("div", { class: "mt-2 flex flex-col items-center gap-4" }, [
    note,
    m("p", { id: "creating-ready", class: "first-run-lead" }, WORKSPACE_READY_LINE),
    m(
      "button",
      {
        id: "creating-continue",
        type: "button",
        class: "first-run-button mt-8 type-heading",
        onclick: onContinue,
      },
      CONTINUE_LABEL,
    ),
  ]);
}
