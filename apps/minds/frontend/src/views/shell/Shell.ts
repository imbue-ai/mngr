// The persistent app shell: titlebar + switcher popover + the routed page
// body. Body modes, matching ChromeShell.jinja:
//
// - Local page: content scrolls inside #local-page-scroll, the inset card
//   on the app's ground below the fixed titlebar (accent bleeds around it).
// - Agent content surface (/workspace/<id>): the page IS the fixed iframe
//   surface; no scroll container.
// - Floating routes (/settings, /help, /inbox, the AI-keys dialog): the routed
//   content floats over the surface it was opened from -- the live workspace
//   (they forward ?workspace=) or Home -- which stays mounted behind the dim
//   backdrop. Settings and Get help hang from their bar buttons; the others
//   are centered cards. Settings has a slot of its own, so it stays mounted
//   (hidden) behind a request popup opened from it.

import m from "mithril";
import type { ShellState } from "./shell-state";
import {
  SETTINGS_PATH,
  hubPagePath,
  isAppOverlayPath,
  overlayBehindWorkspaceId,
  popoutFromPath,
  recoveryWorkspaceIdFromPath,
} from "./classify";
import { PopoutChrome } from "./PopoutChrome";
import { surfaceNoticeBand } from "./workspace-notices";
import { isUpdateOffered } from "../../models/updates";
import { NoticeBand } from "./NoticeBand";
import { platformNoticeFor } from "./notice-band";
import { NotificationsPage } from "../pages/NotificationsPage";
import type { OverlayShellAttrs } from "./OverlayShell";
import { ANCHORED_CARD_CLASS, OverlayShell } from "./OverlayShell";
import { WorkspaceSwitcherMenu } from "./WorkspaceSwitcher";
import { AccountSwitcherMenu } from "./AccountSwitcher";
import { PhoneMenu } from "./PhoneMenu";
import { isPhoneLayout } from "./phone";
import { Titlebar } from "./Titlebar";
import { ToastLayer } from "./ToastLayer";
import { FirstRunCover } from "./FirstRunCover";
import { Wash } from "./Wash";
import { WorkspaceFrame } from "./WorkspaceFrame";
import { LocalPageNotice } from "./LocalPageNotice";
import {
  dismissUpdateReady,
  installUpdateReady,
  isUpdateInstalling,
  updateInstallError,
  updateInstallTerms,
  updateReadyVersion,
  watchUpdateStatus,
} from "./update-ready";
import { UpdateReadyCard } from "./UpdateReadyCard";
import { RecoveryModal } from "../recovery/RecoveryModal";
import { AutoUpdatePromptModal } from "../components/AutoUpdatePromptModal";
import { ReportingQuestionModal } from "../components/ReportingQuestionModal";
import { UpdateApplyModal } from "../components/UpdateApplyModal";
import { WebLoginModal } from "../components/WebLoginModal";
import { ErrorDialogLayer } from "../components/ErrorDialog";
import { ClientPermissionPrompt } from "./ClientPermissionPrompt";
import { SignInLayer } from "./SignInLayer";
import { clientPermissionPrompt } from "../../models/clientPermissions";
import { askedWorkspaceOwnerNote } from "../../models/sharedWithMe";
import { electronBridge } from "../../electron-bridge";
import { getPlatform } from "../../platform/current";

/** The request popup's overlay attrs: a centered card that resizes as the
 * request loads and its Adjust editor opens (`animatesBox`; the lifecycle
 * lives in OverlayShell). */
function requestOverlayAttrs(
  shell: ShellState,
  bodyClass: string,
): OverlayShellAttrs {
  return {
    shell,
    placement: "centered",
    selected: null,
    animatesBox: true,
    panelId: "app-overlay-panel",
    backdropId: "app-overlay-backdrop",
    cardClass: "w-[600px] min-h-0 max-w-full",
    // Laid out at the width the card settles at, not at the card's animating
    // width: left to fill, every frame of the resize would re-wrap the
    // request's text and re-flow its rows, which is what a smooth box change
    // must not do. The card clips, so the wider frame simply shows more
    // surface around it. Width only -- the card is a COLUMN flex container,
    // so `shrink-0` here would refuse to shrink in HEIGHT, and the body's own
    // overflow scroller would never engage.
    bodyClass: bodyClass + " w-[600px] max-w-full",
    onDismiss: () => shell.dismissAppOverlay(),
  };
}

/** Settings' overlay attrs: a flyout hung from the gear, at one size whatever
 * it shows -- its columns scroll within it, and a card that resized itself
 * per section would move the section list out from under the cursor. */
function settingsOverlayAttrs(shell: ShellState): OverlayShellAttrs {
  return {
    shell,
    placement: "anchored",
    selected: "settings",
    panelId: "settings-panel",
    backdropId: "settings-backdrop",
    // A large panel, so the page's own ground rather than a small flyout's popover white.
    surface: "page",
    cardClass: "w-[880px] h-[min(660px,calc(100%-var(--titlebar-height)-4px))]",
    // A height-bounded column, not a scroller: the two-column pane inside
    // scrolls its own columns, and a scroller here would take its section
    // list down with the panel.
    bodyClass: "flex-1 min-h-0 flex flex-col px-6 py-5",
    onDismiss: () => shell.dismissAppOverlay(),
  };
}

/** The two surfaces hung from the titlebar's right-hand pair: the bell's feed
 * and the bug button's Get help form. One box, one placement, one dismissal
 * shape -- they differ only in which icon is lit, which panel id they carry,
 * and how they are put away (the feed is local state, Get help is a route).
 * Sharing this is what keeps the window from moving when you click from one
 * icon to the other. */
function anchoredOverlayAttrs(
  shell: ShellState,
  id: "notifications" | "help",
): OverlayShellAttrs {
  const isFeed = id === "notifications";
  return {
    shell,
    placement: "anchored",
    selected: id,
    // Both right-align to the bug button, so the box does not move when you click the other one. A bar with no
    // bug button has only the feed, which then hangs from its own bell.
    alignTo: "help",
    panelId: isFeed ? "notifications-panel" : "help-panel",
    backdropId: isFeed ? "notifications-backdrop" : "help-backdrop",
    // One width, so the box does not change when you click the other icon.
    // The height is the one dimension the two genuinely differ on: a viewport
    // fraction for the feed's row list, a fixed window offset for the help
    // form, whose card must not outgrow the window it hangs in.
    cardClass:
      ANCHORED_CARD_CLASS +
      (isFeed ? " max-h-[70vh]" : " max-h-[calc(100%-64px)]"),
    // One body shape too: both pages draw their own edge-to-edge title row
    // (icon + label over a hairline) and scroll their content below it, so the
    // window keeps one header line across a switch.
    bodyClass: "flex-1 min-h-0 flex flex-col",
    onDismiss: isFeed
      ? () => shell.closeNotifications()
      : () => shell.dismissAppOverlay(),
  };
}

/** A centered app modal's card: a compact form that grows to its content. The
 * placed surfaces (Settings, the request popup, the feed, Get help) name
 * their own box where they are rendered. */
const APP_OVERLAY_CARD_CLASS = "w-[460px] min-h-0";

/** How a centered card holds its body: a single column of prose or fields that scrolls as a whole. */
const APP_OVERLAY_BODY_CLASS = "min-h-0 overflow-y-auto px-6 py-5";

export interface ShellAttrs {
  shell: ShellState;
  routePath: string;
  workspaceParam: string | null;
  content: m.Children;
  // The Home surface to paint behind an app-level modal opened over Home. The
  // router owns route->page identity, so it names this (keeping the Shell
  // page-agnostic -- it only knows there is a base to render).
  homeContent: m.Children;
  // The hub page to keep painted behind an app-level modal, for a page that
  // outranks both of the Shell's usual backdrops (Home, and the workspace
  // ?workspace= names); null when no modal floats over such a page. The router
  // owns which pages those are.
  behindContent: m.Children;
  // Settings, kept mounted behind the request popup that was opened from it;
  // null when no popup floats over Settings. Same page as the routed `content`
  // on the Settings route, so the slot below holds one component instance
  // across the popup opening and closing.
  settingsContent: m.Children;
}

export function Shell(): m.Component<ShellAttrs> {
  let promptLoadedForRoutePath: string | null = null;

  /** Read the auto-update prompt's answer, again on each navigation: a read
   * that failed is retried there rather than on every redraw. */
  function loadAutoUpdatePrompt({ shell, routePath }: ShellAttrs): void {
    // The offer turns on a setting of the app's own, which the user's computer keeps.
    if (!getPlatform().capabilities.hasComputer) return;
    if (routePath === promptLoadedForRoutePath) return;
    promptLoadedForRoutePath = routePath;
    void shell.autoUpdatePrompt.load(shell.accountId);
  }

  /** Whether the bar is put away: a phone's workspace asked for its room, and that workspace's frame is what the
   * window shows. A pulled-out window has a bar of its own, which stays. */
  function isTitlebarHidden({ shell, routePath, workspaceParam }: ShellAttrs): boolean {
    return (
      shell.isTitlebarHiddenByWorkspace &&
      isPhoneLayout() &&
      workspaceParam !== null &&
      popoutFromPath(routePath) === null
    );
  }

  /** Give the bar's room to everything laid out under it (the workspace surface, the notice band, the toasts):
   * they all place themselves by --titlebar-height, which is zero on the root while the bar is away. */
  function markTitlebarHidden(attrs: ShellAttrs): void {
    // vitest's node environment has no document.
    const root = typeof document === "undefined" ? undefined : document.documentElement;
    if (root === undefined || root === null) return;
    const isHidden = isTitlebarHidden(attrs);
    root.toggleAttribute("data-titlebar-hidden", isHidden);
    if (isHidden) root.style.setProperty("--titlebar-height", "0px");
    else root.style.removeProperty("--titlebar-height");
  }

  // Escape is handled by the app's single in-document listener (index.ts),
  // which routes through ShellState.handleEscape -- not here, so the Shell
  // never competes with it for the same keypress.
  return {
    oncreate(vnode) {
      if (getPlatform().capabilities.hasAppUpdates) watchUpdateStatus(() => m.redraw());
      loadAutoUpdatePrompt(vnode.attrs);
      markTitlebarHidden(vnode.attrs);
    },
    onupdate(vnode) {
      loadAutoUpdatePrompt(vnode.attrs);
      markTitlebarHidden(vnode.attrs);
    },
    view(vnode) {
      const {
        shell,
        routePath,
        workspaceParam,
        content,
        homeContent,
        behindContent,
        settingsContent,
      } = vnode.attrs;
      // The visual-diff harness captures with ?visual-diff=1 and no live
      // channel; suppress the indicator so screenshots stay deterministic.
      const isCaptureMode = new URLSearchParams(window.location.search).has(
        "visual-diff",
      );
      const isReconnecting =
        (shell.feed?.isVisiblyReconnecting ?? false) && !isCaptureMode;
      const updateReady = getPlatform().capabilities.hasAppUpdates ? updateReadyVersion() : null;

      const routeSearch = shell.currentRouteSearch();
      // A pulled-out window: the same surface, one window edge to edge, under
      // the popout's own bar instead of the titlebar and the sidebar.
      const popout = popoutFromPath(routePath);
      const isAppOverlay = isAppOverlayPath(routePath);
      // The New workspace template stepper floats as a modal only when it is
      // over a machine (?workspace=); opened with none it redirects to the full
      // create form, so it is not an overlay then.
      const isTemplateRoute = hubPagePath(routePath) === "/create/template";
      // The workspace surface kept mounted underneath: the agent surface itself,
      // or the workspace a Get help / request popup / template modal was
      // opened over. Rendering it at a stable vtree position keeps its iframe
      // from reloading across open/close.
      const behindWorkspaceId =
        isAppOverlay || isTemplateRoute
          ? overlayBehindWorkspaceId(routePath, routeSearch)
          : null;
      const isTemplateModal = isTemplateRoute && behindWorkspaceId !== null;
      // A page kept behind the modal IS the surface, so the workspace the modal
      // forwards does not become one: mounting that machine's frame is exactly
      // what the remembered page is there to prevent.
      const isPageKeptBehind =
        isAppOverlay && behindContent !== null && behindContent !== undefined;
      const surfaceWorkspaceId =
        workspaceParam ?? (isPageKeptBehind ? null : behindWorkspaceId);
      // The page painted in the local slot: the kept page under an app modal
      // (the router builds it from the same remembered route), else Home
      // under one, else the routed page.
      const paintedPagePath = isAppOverlay
        ? isPageKeptBehind
          ? (shell.pageRouteBehindOverlay ?? "").split("?")[0]
          : "/"
        : routePath;
      const localScrollClass =
        "bg-surface-app overflow-y-auto overflow-x-hidden [scrollbar-gutter:stable]";

      const base =
        surfaceWorkspaceId !== null
          ? m(WorkspaceFrame, {
              shell,
              workspaceAnyId: surfaceWorkspaceId,
              soloWindowId: popout?.windowId ?? null,
              isSoloReopened: popout !== null && new URLSearchParams(routeSearch).get("reopened") === "1",
            })
          : m(
              "div#local-page-scroll",
              { class: localScrollClass },
              // LocalPageNotice sits here rather than in each page: the
              // takeover it replaced covered every window, so leaving pages to
              // opt in would silently drop the condition on the ones that
              // forget. Pages that want it inline place their own.
              // An app modal keeps its opener painted behind its backdrop --
              // the page the router remembered, else Home; otherwise the routed
              // page is the surface itself.
              [
                // The recovery page places its own, beside the card that may
                // say this device's condition itself.
                recoveryWorkspaceIdFromPath(paintedPagePath) === null
                  ? m(LocalPageNotice, { isDeviceConditionShown: false })
                  : null,
                isAppOverlay
                  ? isPageKeptBehind
                    ? behindContent
                    : homeContent
                  : content,
              ],
            );

      // Settings is its own overlay layer: the Shell floats it over the
      // mounted surface, from the route while it IS the route and from the
      // router's remembered copy while a request popup floats over it. Not
      // while the feed is open, though: the feed only ever opens over the LIVE
      // Settings route in the beat between a strip switch and its dismissal
      // navigation landing, and rendering Settings under it for that beat
      // would double the backdrop -- the flash the one overlay slot below
      // exists to prevent.
      const isSettingsRoute = routePath === SETTINGS_PATH;
      const settingsLayerContent = isSettingsRoute && !shell.isNotificationsOpen ? content : settingsContent;
      const settingsLayer =
        settingsLayerContent === null || settingsLayerContent === undefined
          ? null
          : m(OverlayShell, settingsOverlayAttrs(shell), settingsLayerContent);
      // Hidden while the request popup opened from it is up, rather than
      // unmounted: Settings keeps its scroll, its section and its in-flight
      // edits for the return trip.
      const isSettingsCovered = routePath === "/inbox" && settingsLayer !== null;

      // THE ONE OVERLAY SLOT: whichever of the Shell's floating surfaces is up
      // -- the bell's feed, the request popup, Get help, a centered app modal,
      // the template stepper; all but Settings -- renders as ONE OverlayShell at this one vtree
      // position. One position means one component instance across a strip
      // switch, so the backdrop, the raised strip, and the card are the SAME
      // DOM nodes on both sides of it: switching from Get help to the feed
      // swaps the card's contents in place instead of tearing one overlay
      // down and mounting another, which flashed a doubled (or missing)
      // backdrop for the frames in between.
      //
      // The feed leads. It is local state, not a route, and it is OPEN during
      // the beat between a strip switch and the dismissal navigation landing
      // (switchToNotifications arms it across exactly that arrival) -- so
      // while both the feed and a popup route are up, the feed is the surface
      // being switched TO, and the one the slot must show. (Settings is the
      // one floating surface with a slot of its own, above: it must stay
      // mounted -- models, scroll, edits -- behind a request popup, which
      // means the two genuinely coexist.)
      let overlayAttrs: OverlayShellAttrs | null = null;
      let overlayContent: m.Children = null;
      if (shell.isNotificationsOpen) {
        overlayAttrs = anchoredOverlayAttrs(shell, "notifications");
        overlayContent = m(NotificationsPage);
      } else if (isAppOverlay && !isSettingsRoute) {
        // Get help hangs from the bug button; the request popup and every
        // other app modal is a centered card.
        overlayAttrs =
          routePath === "/inbox"
            ? requestOverlayAttrs(shell, APP_OVERLAY_BODY_CLASS)
            : routePath === "/help"
              ? anchoredOverlayAttrs(shell, "help")
              : {
                  shell,
                  placement: "centered",
                  selected: null,
                  panelId: "app-overlay-panel",
                  backdropId: "app-overlay-backdrop",
                  cardClass: APP_OVERLAY_CARD_CLASS,
                  bodyClass: APP_OVERLAY_BODY_CLASS,
                  onDismiss: () => shell.dismissAppOverlay(),
                };
        overlayContent = content;
      } else if (isTemplateModal) {
        // The New workspace template stepper over a live machine: a centered
        // card, dismissed back to that machine (closeAppOverlay handles it).
        overlayAttrs = {
          shell,
          placement: "centered",
          selected: null,
          panelId: "app-overlay-panel",
          backdropId: "app-overlay-backdrop",
          cardClass: "w-[600px] min-h-0 max-w-full",
          bodyClass: APP_OVERLAY_BODY_CLASS,
          onDismiss: () => shell.dismissAppOverlay(),
        };
        overlayContent = content;
      }
      const overlay =
        overlayAttrs === null
          ? null
          : m(OverlayShell, overlayAttrs, overlayContent);

      // The band speaks for whichever machine is painted: the workspace
      // route's own frame, and equally the machine an app-level modal was
      // opened over. A hub page with no machine behind it reports these
      // conditions in its own flow instead.
      //
      // Not gated on capture mode, unlike the reconnecting indicator above:
      // that one reads live channel liveness, which no capture has, while
      // these read health the fixture bootstrap sets deterministically. The
      // harness is how these surfaces get looked at.
      const agentScoped =
        surfaceWorkspaceId === null
          ? null
          : shell.stores.workspaces.toAgentScopedId(surfaceWorkspaceId);
      // What the platform itself has to say takes the strip only while the
      // workspace on screen has nothing to say of its own.
      const platformNotices = surfaceWorkspaceId === null ? [] : getPlatform().notices.current();
      const band = surfaceNoticeBand(shell, surfaceWorkspaceId) ?? platformNoticeFor(platformNotices);
      // The card is a modal of its own, so it is raised only where it can sit
      // on top: the machine's own route. A floating route shares its z and is
      // emitted after it, so a card raised behind one would be dimmed and
      // unclickable. A
      // machine behind an app modal keeps its band and gets its card back on
      // the way out.
      const isRecoveryOpen =
        workspaceParam !== null &&
        agentScoped !== null &&
        shell.isRecoveryModalOpenFor(agentScoped);
      // Covers only the machine the apply is landing in; up exactly while the
      // run is applying.
      const isApplyCovering =
        workspaceParam !== null &&
        agentScoped !== null &&
        shell.stores.updates.isApplying(agentScoped);
      // The one-time auto-update offer goes over Home or a machine in the main
      // window -- a launch can restore straight into a machine -- and waits out
      // any of the Shell's own modals rather than stacking on one.
      const isAutoUpdatePromptPlaceable =
        getPlatform().capabilities.hasComputer &&
        popout === null &&
        (hubPagePath(routePath) === "/" || workspaceParam !== null) &&
        overlay === null &&
        settingsLayer === null &&
        !isRecoveryOpen &&
        !isApplyCovering;
      const autoUpdatePromptTrigger = isAutoUpdatePromptPlaceable
        ? shell.autoUpdatePrompt.triggerFor(
            shell.stores.updates.hasReceivedUpdates
              ? shell.stores.updates.isAutoUpdateEnabled
              : null,
            // Only a workspace that follows Studio settings: the offer turns on
            // Studio's switch, which one with its own setting ignores.
            shell.stores.workspaces.workspaces.some(
              (workspace) =>
                shell.stores.updates.autoUpdateFor(workspace.id).override === null &&
                isUpdateOffered(shell.stores.updates.forAgent(workspace.id)),
            ),
          )
        : null;

      // The question an account that never answered is asked once a failure
      // of the page waits on its answer, over whatever page it is on. It
      // waits out Settings, any other dialog of the Shell's and a browser
      // sign-in rather than stacking on one.
      const isReportingQuestionDue =
        getPlatform().capabilities.hasAccountReportingChoice &&
        popout === null &&
        overlay === null &&
        settingsLayer === null &&
        !isRecoveryOpen &&
        !isApplyCovering &&
        getPlatform().machine.credentials.signInSession() === null &&
        shell.reportingChoice.isQuestionDue;

      return m("div", { style: "display: contents" }, [
        popout === null
          ? isTitlebarHidden(vnode.attrs)
            ? null
            : m(Titlebar, { shell, routePath })
          : m(PopoutChrome, { shell, workspaceAnyId: popout.workspaceAnyId, windowId: popout.windowId }),
        popout === null ? m(WorkspaceSwitcherMenu, { shell }) : null,
        popout === null && isPhoneLayout() ? m(PhoneMenu, { shell, routePath }) : null,
        popout === null &&
        (getPlatform().capabilities.hasMultipleAccounts || getPlatform().capabilities.hasAccountChoicePage)
          ? m(AccountSwitcherMenu, { shell })
          : null,
        // The open recovery card says what such a band says, and the band's
        // own button would only open it.
        band !== null &&
        !(
          isRecoveryOpen &&
          band.actions.some((action) => action.kind === "open-recovery")
        )
          ? m(NoticeBand, {
              shell,
              payload: band,
              onAction: (action) => {
                if (action.kind === "restart-app") {
                  electronBridge.restartApp();
                } else if (action.kind === "platform") {
                  platformNotices[0]?.action?.run();
                } else if (agentScoped !== null) {
                  shell.openRecoveryModal(agentScoped);
                }
              },
            })
          : null,
        isRecoveryOpen && workspaceParam !== null && agentScoped !== null
          ? m(RecoveryModal, {
              workspaceAnyId: workspaceParam,
              isAutoRaised: shell.isRecoveryModalAutoRaised(agentScoped),
              onClose: () => shell.closeRecoveryModal(),
              webWorkspaceUrl: shell.webWorkspaceUrlFor(agentScoped),
            })
          : null,
        isApplyCovering && workspaceParam !== null
          ? m(UpdateApplyModal, {
              workspaceName:
                shell.stores.workspaces.entryByAnyId(workspaceParam)?.name ??
                "this workspace",
            })
          : null,
        autoUpdatePromptTrigger !== null
          ? m(AutoUpdatePromptModal, { model: shell.autoUpdatePrompt })
          : null,
        isReportingQuestionDue
          ? m(ReportingQuestionModal, { model: shell.reportingChoice })
          : null,
        // The color that covers the window as a first run's provider page is
        // left; it covers the title bar too, so the shell owns it.
        m(Wash),
        // A new workspace loads under the heading of the page it was created from.
        m(FirstRunCover, { routePath }),
        isReconnecting
          ? m(
              "div",
              {
                class:
                  "fixed top-[calc(var(--titlebar-height)+4px)] right-2 z-[150] type-helper text-secondary bg-surface-primary border border-subtle rounded-md px-2 py-1 shadow-raised",
              },
              "Reconnecting…",
            )
          : null,
        // The floating toast stack, below the Reconnecting chip's spot (it
        // starts under the chip whenever the chip is visible).
        shell.notificationsUi !== null
          ? m(ToastLayer, {
              // The bell's feed IS the toasts' durable home: while it is
              // open the floating cards are redundant (opening it also
              // retires them).
              toasts: shell.isNotificationsOpen
                ? []
                : shell.notificationsUi.liveToastItems(
                    shell.stores.notifications.entries,
                  ),
              isReconnecting,
              onDismiss: (id) => shell.notificationsUi?.dismissToast(id),
              onOpen: (item) => {
                if (item.entry !== null)
                  shell.notificationsUi?.openEntry(item.entry);
                else if (item.link !== null)
                  shell.notificationsUi?.openToastLink(item.link);
              },
            })
          : null,
        // Bottom right, out of the way: the update is not urgent, and the app
        // stays fully usable with it on screen.
        updateReady !== null && !isCaptureMode
          ? m(
              "div",
              {
                class:
                  "fixed bottom-4 right-4 z-[150] max-w-[calc(100vw-2rem)]",
              },
              m(UpdateReadyCard, {
                version: updateReady,
                installPolicy: updateInstallTerms().policy,
                needsPassword: updateInstallTerms().needsPassword,
                error: updateInstallError(),
                isInstalling: isUpdateInstalling(),
                onRestart: () => void installUpdateReady(() => m.redraw()),
                onDismiss: () => dismissUpdateReady(),
              }),
            )
          : null,
        m("div#local-page-root", { style: "display: contents" }, [
          base,
          m(
            "div#settings-layer",
            {
              // Always present so Settings keeps one vtree slot (and so one
              // component instance) whether or not the popup is over it.
              style: isSettingsCovered ? "display: contents; visibility: hidden" : "display: contents",
            },
            settingsLayer,
          ),
          // The one overlay slot (see above). Emitted after RecoveryModal
          // (both share z-[110]; later DOM siblings paint on top) so the feed
          // visually wins when both are open at once, matching handleEscape's
          // coded precedence (notifications closes ahead of the recovery
          // card -- see shell-state.ts).
          overlay,
        ]),
        // The browser sign-in modal, raised through the shared webLogin model.
        // After the overlay slot, which shares its z-[110], so it paints over
        // the Settings that opened it.
        m(WebLoginModal, { backdrop: routePath === "/start" ? "wash" : "dim" }),
        // Main's question about the workspace underneath (may its pages use
        // the microphone?), whose request waits on the answer. Last of the
        // z-[110] surfaces, so it paints over every other one, the sign-in
        // included.
        m(ClientPermissionPrompt, {
          model: clientPermissionPrompt,
          accent:
            clientPermissionPrompt.current === null
              ? null
              : (shell.stores.workspaces.accentEntry(clientPermissionPrompt.current.workspaceId)?.accent ?? null),
          ownerNote: askedWorkspaceOwnerNote(
            clientPermissionPrompt.current === null
              ? null
              : shell.stores.workspaces.entryByAnyId(clientPermissionPrompt.current.workspaceId),
          ),
        }),
        // The same question where no gate asks it: a workspace's page asked
        // this page for the microphone held back from its frame.
        m(ClientPermissionPrompt, {
          model: shell.workspaceMicrophone.prompt,
          accent:
            shell.workspaceMicrophone.prompt.current === null
              ? null
              : shell.stores.workspaces.entryByAnyId(shell.workspaceMicrophone.prompt.current.workspaceId)?.accent ||
                null,
          ownerNote: askedWorkspaceOwnerNote(
            shell.workspaceMicrophone.prompt.current === null
              ? null
              : shell.stores.workspaces.entryByAnyId(shell.workspaceMicrophone.prompt.current.workspaceId),
          ),
        }),
        // The browser a sign-in runs in, where the page is what shows it:
        // over the request popup and the Settings it was asked for from.
        m(SignInLayer, {
          session: getPlatform().machine.credentials.signInSession(),
          windowSize: { width: window.innerWidth, height: window.innerHeight },
          nowMs: Date.now(),
          gettingCurrent: getPlatform().workspace.routes.gettingCurrent,
        }),
        m(ErrorDialogLayer),
      ]);
    },
  };
}
