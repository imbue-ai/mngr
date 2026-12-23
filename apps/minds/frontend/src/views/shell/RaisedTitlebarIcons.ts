// The bar's flyout buttons -- the account and workspace switchers, the
// notification bell, the bug-report button, and the Settings gear -- and the
// raised copy of them that every flyout draws over the dimmed bar while it is
// open, with live copies of the bar's text buttons (Share, Download the app)
// and of the status pill beside them.
//
// Every flyout hung from the bar raises the same strip, so any button is one
// click from any other -- no clicking out first -- and the strip reads as one
// strip wherever you are. A phone's Settings, feed and Report a bug open from
// More, hang from no button of the bar, and raise none.
//
// The copies are drawn at the real buttons' own measured window rects (the
// Titlebar hides them by visibility while the strip is up, which keeps their
// boxes and so their rects true), so the raised strip lands exactly on the
// bar it stands in for. A button with no rect is one the bar is not showing
// -- the workspace button on a hub page other than Home -- and is skipped.

import m from "mithril";
import { Badge } from "../components/Badge";
import { Icon16 } from "../components/Icon";
import type { IconName } from "../components/icons";
import type { ShellState } from "./shell-state";
import { isTitlebarPopupRoutePath } from "./classify";
import { isPhoneLayout } from "./phone";
import type { TitlebarStatus } from "./titlebar-status";
import { titlebarStatusPillClass, titlebarStatusPillContent } from "./titlebar-status";
import { titlebarStatusFor } from "./workspace-notices";
import {
  ACCOUNT_BUTTON_ID,
  TRAIL_BUTTON_INSET,
  WORKSPACE_BUTTON_ID,
  accountButtonContent,
  barStatusWorkspaceAgentId,
  barWorkspaceAnyId,
  trailWorkspaceFor,
  workspaceButtonContent,
} from "./trail";
import { getPlatform } from "../../platform/current";
import { warmPermissionsOverview } from "../../models/permissionsPrefetch";

/** Which of the bar's flyouts a surface is. */
export type TitlebarPopupId = "account" | "workspace" | "notifications" | "help" | "settings";

export const SETTINGS_BUTTON_ID = "settings-btn";
export const SHARE_BUTTON_ID = "share-btn";
export const DOWNLOAD_APP_LINK_ID = "download-app-link";
export const HELP_BUTTON_ID = "help-toggle";

export interface TitlebarPopupIcon {
  id: TitlebarPopupId;
  /** DOM id of the real titlebar button this copy stands in for. */
  buttonId: string;
  /** The glyph of an icon button; null for a trail button, which draws its own content. */
  icon: IconName | null;
  label: string;
}

/** The five buttons, left to right as the bar shows them. The one place the
 * registration lives: the bar's buttons and the raised strip both resolve
 * through it. */
export const TITLEBAR_POPUP_ICONS: readonly TitlebarPopupIcon[] = [
  { id: "account", buttonId: ACCOUNT_BUTTON_ID, icon: null, label: "Switch account" },
  { id: "workspace", buttonId: WORKSPACE_BUTTON_ID, icon: null, label: "Switch workspace" },
  { id: "notifications", buttonId: "notifications-toggle", icon: "bell", label: "Notifications" },
  { id: "help", buttonId: HELP_BUTTON_ID, icon: "bug", label: "Report a bug" },
  { id: "settings", buttonId: SETTINGS_BUTTON_ID, icon: "settings", label: "Settings" },
];

export interface AnchorRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** A titlebar element's window rect by DOM id, or null when none is mounted to
 * hang from (or there is no DOM, as under vitest's node environment). A
 * zero-size rect is an element the titlebar is not showing and reads as absent. */
export function readAnchorRect(elementId: string): AnchorRect | null {
  if (typeof document === "undefined") return null;
  const element = document.getElementById(elementId);
  if (element === null) return null;
  const rect = element.getBoundingClientRect();
  if (rect.width === 0 && rect.height === 0) return null;
  return { x: rect.left, y: rect.top, width: rect.width, height: rect.height };
}

function isSameRect(a: AnchorRect | null, b: AnchorRect): boolean {
  return (
    a !== null &&
    a.x === b.x &&
    a.y === b.y &&
    a.width === b.width &&
    a.height === b.height
  );
}

export interface TitlebarAnchors {
  /** The rect of one popup icon's real button, or null when it is not shown. */
  rectOf(id: TitlebarPopupId): AnchorRect | null;
  /** The bar's Share button's rect, or null where the bar shows none. */
  shareRect(): AnchorRect | null;
  /** The bar's Download the app link's rect, or null where the bar shows none. */
  downloadAppRect(): AnchorRect | null;
  /** The titlebar status pill's rect, or null while there is no pill. */
  statusPillRect(): AnchorRect | null;
  /** Re-read every rect, redrawing only if one actually moved. */
  remeasure(): void;
}

/** Tracks the window rects of the titlebar's popup icons, re-measured from the
 * host component's create/update (mithril's redraw hooks). Per-instance
 * closure state rather than a module cell: each surface mounts its own, so a
 * remount always starts from a fresh measure of the titlebar as it is now. */
export function titlebarAnchors(): TitlebarAnchors {
  const rects = new Map<string, AnchorRect>();
  let share: AnchorRect | null = null;
  let downloadApp: AnchorRect | null = null;
  let statusPill: AnchorRect | null = null;

  function measure(): boolean {
    let hasChanged = false;
    for (const entry of TITLEBAR_POPUP_ICONS) {
      const next = readAnchorRect(entry.buttonId);
      const previous = rects.get(entry.buttonId) ?? null;
      if (next === null) {
        // The workspace button leaves the bar on a hub page; its copy leaves with it.
        if (previous !== null) {
          rects.delete(entry.buttonId);
          hasChanged = true;
        }
        continue;
      }
      if (!isSameRect(previous, next)) {
        rects.set(entry.buttonId, next);
        hasChanged = true;
      }
    }
    // Like the pill below, the text buttons come and go with what the bar shows.
    const nextShare = readAnchorRect(SHARE_BUTTON_ID);
    if (nextShare === null ? share !== null : !isSameRect(share, nextShare)) {
      share = nextShare;
      hasChanged = true;
    }
    const nextDownloadApp = readAnchorRect(DOWNLOAD_APP_LINK_ID);
    if (nextDownloadApp === null ? downloadApp !== null : !isSameRect(downloadApp, nextDownloadApp)) {
      downloadApp = nextDownloadApp;
      hasChanged = true;
    }
    // Unlike the icons, the pill comes and goes with its status, so its absence is a reading too.
    const nextStatusPill = readAnchorRect("titlebar-status-pill");
    if (nextStatusPill === null ? statusPill !== null : !isSameRect(statusPill, nextStatusPill)) {
      statusPill = nextStatusPill;
      hasChanged = true;
    }
    return hasChanged;
  }

  measure();

  return {
    rectOf(id) {
      const entry = TITLEBAR_POPUP_ICONS.find((icon) => icon.id === id);
      if (entry === undefined) return null;
      return rects.get(entry.buttonId) ?? null;
    },
    shareRect: () => share,
    downloadAppRect: () => downloadApp,
    statusPillRect: () => statusPill,
    remeasure() {
      if (measure()) m.redraw();
    },
  };
}

export interface RaisedTitlebarIconsAttrs {
  shell: ShellState;
  anchors: TitlebarAnchors;
  /** The button whose flyout is up: filled with the card's own surface and
   * square-bottomed, so it reads as joined to the flyout below it. */
  selected: TitlebarPopupId;
  /** Put the open flyout away -- the selected button's own click, like the
   * bar button it stands in for. */
  onDismiss: () => void;
  /** Go to another button's flyout, leaving this one. */
  onSelect: (id: TitlebarPopupId) => void;
}

const RAISED_BASE =
  "pointer-events-auto fixed inline-flex items-center justify-center rounded-md " +
  "cursor-pointer focus-visible:outline-2 focus-visible:outline-accent ";
const RAISED_SELECTED = "bg-surface-popover rounded-b-none text-primary";
// Settings hangs from the gear on the page's own ground (OverlayShell's "page" surface), so its raised gear is too.
const RAISED_SELECTED_ON_PAGE = "bg-surface-primary rounded-b-none text-primary";
const RAISED_UNSELECTED = "titlebar-surface hover:bg-fill-hover active:bg-fill-active hover:text-primary";

/** The raised copy of the bar's flyout buttons, drawn over the dimmed real
 * ones at their measured rects, with live copies of the text buttons and the
 * status pill beside them. A plain component so every flyout draws the identical strip
 * from the identical registry.
 *
 * Emit it AFTER the flyout it belongs to: the flyout's `shadow-overlay` halo
 * would otherwise bleed a few px onto the bottom of these opaque buttons and
 * read as a slightly darker shade right at the seam. */
export function RaisedTitlebarIcons(): m.Component<RaisedTitlebarIconsAttrs> {
  return {
    view(vnode) {
      const { shell, anchors, selected, onDismiss, onSelect } = vnode.attrs;
      // The same workspace the bar's own dot and pill speak for, so the copies never disagree with them.
      const agentId = barStatusWorkspaceAgentId(shell);
      const unresolvedCount = shell.stores.notifications.unresolvedCount;
      const hasWorkspaceRequestDot = shell.stores.requests.hasPendingForWorkspace(agentId);
      const status = titlebarStatusFor(shell, agentId);
      const statusPillRect = anchors.statusPillRect();
      const shareRect = anchors.shareRect();
      const downloadAppRect = anchors.downloadAppRect();
      return m(
        "div",
        {
          id: "raised-titlebar-icons",
          role: "tablist",
          "aria-label": "Titlebar panels",
          class: "contents",
        },
        [
          ...TITLEBAR_POPUP_ICONS.map((entry) => {
            const rect = anchors.rectOf(entry.id);
            if (rect === null) return null;
            const isSelected = entry.id === selected;
            const isTrail = entry.icon === null;
            return m(
              "button",
              {
                type: "button",
                role: "tab",
                id: `${entry.buttonId}-raised`,
                "data-titlebar-popup": entry.id,
                "aria-selected": isSelected ? "true" : "false",
                "aria-label": isSelected ? `Close ${entry.label}` : entry.label,
                // No tooltip on an open menu's own button: it would sit over the menu hanging right under it.
                "data-tooltip": isSelected ? (isTrail ? undefined : "Close") : entry.label,
                // The same warm the bar's gear does: a pending request opens Settings on Permissions.
                onpointerenter: () => {
                  if (entry.id === "settings" && agentId !== null && hasWorkspaceRequestDot)
                    warmPermissionsOverview(agentId, getPlatform());
                },
                class:
                  RAISED_BASE +
                  (isTrail ? `${TRAIL_BUTTON_INSET} ` : "p-1.5 ") +
                  (isSelected
                    ? entry.id === "settings"
                      ? RAISED_SELECTED_ON_PAGE
                      : RAISED_SELECTED
                    : RAISED_UNSELECTED + (isTrail ? " text-primary" : " text-secondary")),
                style: `left: ${rect.x}px; top: ${rect.y}px; width: ${rect.width}px; height: ${rect.height}px`,
                // The selected button is the flyout you are on, so it puts the
                // flyout away; the others are different flyouts, so they go
                // there.
                onclick: () => (isSelected ? onDismiss() : onSelect(entry.id)),
              },
              [
                entry.id === "account" ? accountButtonContent(shell, isSelected, null) : null,
                entry.id === "workspace"
                  ? workspaceButtonContent(trailWorkspaceFor(shell, barWorkspaceAnyId(shell)), {
                      isOpen: isSelected,
                      // The selected copy is drawn on the card's surface, not the bar's colour.
                      isOnBar: !isSelected,
                      nameId: null,
                    })
                  : null,
                entry.icon !== null ? m(Icon16, { name: entry.icon }) : null,
                entry.id === "notifications" && unresolvedCount > 0
                  ? m(
                      "span",
                      { class: "pointer-events-none absolute -top-1 -right-1 flex" },
                      m(Badge, { id: "notifications-badge-raised", count: unresolvedCount }),
                    )
                  : null,
                // The same waiting-on-you dot the bar's own gear carries, at the same corner.
                entry.id === "settings" && hasWorkspaceRequestDot
                  ? m(
                      "span",
                      { class: "pointer-events-none absolute top-0.5 right-0.5 flex" },
                      m(Badge, { id: "permissions-badge-raised" }),
                    )
                  : null,
              ],
            );
          }),
          shareRect !== null ? raisedShareButton(shell, shareRect) : null,
          downloadAppRect !== null ? raisedDownloadAppLink(downloadAppRect) : null,
          status !== null && statusPillRect !== null ? raisedStatusPill(status, statusPillRect) : null,
        ],
      );
    },
  };
}

/** What the bar's Share shows, for the real button and its raised copy alike. */
export function shareButtonContent(): m.Children {
  return [m(Icon16, { name: "share" }), m("span", { class: "type-label" }, "Share")];
}

/** What the bar's Download the app shows, for the real link and its raised copy alike. Below a tablet's width the
 * label is left to screen readers, so that the trail keeps room for its names. */
export function downloadAppLinkContent(): m.Children {
  return [m(Icon16, { name: "download" }), m("span", { class: "type-label max-md:sr-only" }, "Download the app")];
}

/** The classes the bar's text buttons and their raised copies share: a ghost in the bar's own text colour. */
export const BAR_TEXT_BUTTON_CLASS =
  "inline-flex items-center justify-center gap-1.5 h-7 px-2.5 rounded-md cursor-pointer text-primary " +
  "hover:bg-fill-hover active:bg-fill-active focus-visible:outline-2 focus-visible:outline-accent";

/** Share's raised copy, at the real button's rect: live, like the buttons beside it. */
function raisedShareButton(shell: ShellState, rect: AnchorRect): m.Children {
  return m(
    "button",
    {
      type: "button",
      id: `${SHARE_BUTTON_ID}-raised`,
      "aria-label": "Share",
      class: `titlebar-surface pointer-events-auto fixed ${BAR_TEXT_BUTTON_CLASS}`,
      style: `left: ${rect.x}px; top: ${rect.y}px; width: ${rect.width}px; height: ${rect.height}px`,
      onclick: () => shell.pressShare(),
    },
    shareButtonContent(),
  );
}

/** Download the app's raised copy, at the real link's rect: the same link, so the strip loses nothing to it. */
function raisedDownloadAppLink(rect: AnchorRect): m.Children {
  return m(
    "a",
    {
      id: `${DOWNLOAD_APP_LINK_ID}-raised`,
      href: getPlatform().account.sessions.desktopDownloadUrl(),
      target: "_blank",
      rel: "noopener",
      class: `titlebar-surface pointer-events-auto fixed no-underline ${BAR_TEXT_BUTTON_CLASS}`,
      style: `left: ${rect.x}px; top: ${rect.y}px; width: ${rect.width}px; height: ${rect.height}px`,
    },
    downloadAppLinkContent(),
  );
}

/** The status pill's raised copy, at the real pill's rect. */
function raisedStatusPill(status: TitlebarStatus, rect: AnchorRect): m.Children {
  return m(
    "button",
    {
      id: "titlebar-status-pill-raised",
      "data-status": status.key,
      class: `titlebar-surface pointer-events-auto fixed ${titlebarStatusPillClass(status)}`,
      style: `left: ${rect.x}px; top: ${rect.y}px; height: ${rect.height}px`,
      type: "button",
      "data-tooltip": status.tooltip,
      onclick: () => status.onClick(),
    },
    titlebarStatusPillContent(status),
  );
}

/** Go from whichever flyout is open to the one `id` names, putting the open
 * one away -- the strip's click on a button that is not the one you are on.
 * The one place that transition is written, so every flyout leaves for every
 * other the same way: a switch REPLACES the open flyout's route entry (each
 * opener does its own replacing), so the flyout being left is never one Back
 * away under the new one. */
export function openTitlebarPopup(shell: ShellState, id: TitlebarPopupId): void {
  switch (id) {
    case "notifications":
      shell.switchToNotifications();
      return;
    case "account":
      shell.switchToAccountSwitcher();
      return;
    case "workspace":
      shell.switchToWorkspaceSwitcher();
      return;
    // The feed (local state, not a route) is deliberately NOT closed by the
    // two routed flyouts: the navigation closes it when it lands
    // (handleRouteChanged), and until then the feed keeps the Shell's overlay
    // slot occupied -- so the slot hands its backdrop and strip straight to
    // the arriving flyout instead of rendering empty for the frames in
    // between, which read as a flash.
    case "help":
      shell.openHelp();
      return;
    case "settings":
      shell.openSettingsFromBar();
      return;
  }
}

/** Whether a flyout is up that raises the strip's copies, so the bar hides its own buttons under them. A phone's
 * Settings, feed and Report a bug are opened from More and hang from no button of the bar, so they raise none, and
 * the bar stays under the dim as it is with More open; only the switchers, hung from the bar's own buttons, do. */
export function isTitlebarStripRaised(shell: ShellState, routePath: string): boolean {
  if (isPhoneLayout()) return shell.isAccountSwitcherOpen || shell.isWorkspaceSwitcherOpen;
  return (
    isTitlebarPopupRoutePath(routePath) ||
    shell.isNotificationsOpen ||
    shell.isAccountSwitcherOpen ||
    shell.isWorkspaceSwitcherOpen
  );
}
