// SPA entry: open the account, read the bootstrap, seed the stores, start
// the state feed, wire the Electron bridge, and mount the router.

// First, so that a failure of any module below is caught: the listeners are
// on the window before another module of the front end has run.
import { pageCapture } from "./platform/errorReports/captureAtStart";
import m from "mithril";
import "./fonts.css";
import "./style.css";
import { registerAppContext } from "./app-context";
import { electronBridge, isBrowserSwitcherChord } from "./electron-bridge";
import { installCursorHidingWhileTyping } from "./hide-cursor-while-typing";
import { AccountGateModel } from "./models/accountGate";
import { bootFromBootstrap, createEmptyStores } from "./models/boot";
import { onboardingProgress } from "./models/onboarding";
import { followWindowAttention } from "./models/readingMoments";
import { LOCAL_PROFILE_USER_ID } from "./models/providers";
import {
  NotificationGestures,
  NotificationsUiController,
} from "./models/notificationsUi";
import { consumeWebLoginParams, webLogin } from "./models/webLogin";
import { clientPermissionPrompt } from "./models/clientPermissions";
import type { FeedHandlers } from "./platform/adapter";
import { getPlatform } from "./platform/current";
import { startErrorReports } from "./platform/errorReports/start";
import { mountRouter, navigateExternalUrl } from "./router";
import { AccountGate } from "./views/shell/AccountGate";
import { LandingNotice } from "./views/shell/LandingNotice";
import { ShellState } from "./views/shell/shell-state";
import { installTooltips } from "./views/shell/tooltips";
import { setRelayedWindowFocus } from "./window-focus";
import { setScreenLocked } from "./screen-lock";

/** `openAccountId` is the one account the platform shows, where it has one
 * and the page was served with no state that names it. */
function main(root: HTMLElement, openAccountId: string | null): void {
  const platform = getPlatform();
  const bootstrap = platform.readBootstrap();
  // Started before anything fetches, so the first request already carries
  // its traceparent and lands in the trace.
  platform.startTracing(bootstrap);
  const bootContext = bootstrap
    ? bootFromBootstrap(bootstrap)
    : {
        stores: createEmptyStores(),
        seed: {
          accent: "",
          isMac: electronBridge.isMacPlatform,
          // No bootstrap means no server verdict; treat the install as past
          // onboarding so a bare page never bounces to the start flow.
          isOnboardingComplete: true,
          // And no account named: the device's.
          accountId: LOCAL_PROFILE_USER_ID,
        },
        // No inline bootstrap means no version to compare; null disables the
        // mismatch reload instead of guaranteeing one on the first hello.
        schemaVersion: null,
      };

  const shell = new ShellState(bootContext.stores);
  shell.isMac = bootContext.seed.isMac;
  shell.isTrafficLightsDrawn = electronBridge.isTrafficLightsDrawn;
  shell.isNativeFrame = electronBridge.isNativeFrame;
  shell.accountId = openAccountId ?? bootContext.seed.accountId;
  onboardingProgress.seed(bootContext.seed.isOnboardingComplete);

  // Arrival behavior for the notification feed (toasts, dock badge); the
  // store itself stays a dumb wire mirror.
  // The open gestures' view of the world: the review gesture navigates only
  // to machines that are actually enterable, lands mid-create machines on
  // their own creating page, and otherwise opens the popup over the current
  // surface; the chat gesture asks the displayed workspace's frame directly.
  const gestures = new NotificationGestures({
    toAgentScopedId: (anyId) =>
      bootContext.stores.workspaces.toAgentScopedId(anyId),
    createAttemptStateOf: (agentScopedId) => {
      const entry = bootContext.stores.workspaces.entryByAnyId(agentScopedId);
      return entry === null ? null : (entry.create_attempt_state ?? "");
    },
    displayedWorkspaceAgentId: () => {
      const displayed = shell.displayedWorkspaceAnyId;
      return displayed === null
        ? null
        : bootContext.stores.workspaces.toAgentScopedId(displayed);
    },
    openInPlace: (requestId) => shell.openInbox({ selected: requestId }),
    overlayQuery: (params) => shell.overlayQuery(params),
    currentRoutePath: () => shell.currentRoutePath(),
    sendWorkspaceMessage: (workspaceAgentId, message) =>
      shell.requestWorkspaceMessage(workspaceAgentId, message),
  });
  const notificationsUi = new NotificationsUiController({
    isFeedOverlayOpen: () => shell.isNotificationsOpen,
    isPopoutWindow: () => shell.popoutRoute() !== null,
    accountId: () => shell.accountId,
    onEntryOpened: () => shell.closeNotifications(),
    gestures,
  });
  shell.notificationsUi = notificationsUi;
  // Before a workspace is framed, so its frame is given the microphone the
  // account allowed it from its first load.
  shell.workspaceMicrophone.prepare();
  // The bootstrap snapshot is old news: seed the seen set silently (no
  // flashes for it) and tell the dock badge the starting count.
  notificationsUi.seedFromSnapshot(bootContext.stores.notifications);
  // Prefs (enabled + style) gate arrivals; the defaults stand until this
  // lands or the settings modal pushes fresher ones.
  void notificationsUi.loadPrefs();
  // Refreshing prefs at focus-gain closes the cross-window staleness gap
  // (prefs changed in another window or tab) without a new wire frame.
  // loadPrefs dedupes concurrent loads and discards a response that a newer
  // local write outran.
  window.addEventListener("focus", () => {
    void notificationsUi.loadPrefs();
  });

  // Seed the accent before first paint so a workspace-scoped boot never
  // flashes neutral (the bootstrap seed carries the server-known accent).
  if (bootContext.seed.accent) {
    document.documentElement.style.setProperty(
      "--titlebar-bg",
      bootContext.seed.accent,
    );
  }

  const feed = platform.feed;
  const feedHandlers: FeedHandlers = {
    stores: bootContext.stores,
    expectedSchemaVersion: bootContext.schemaVersion,
    onWorkspaceStopped: (message) => {
      // Main closes other windows showing this workspace (the feed relays the
      // message to it); locally, leave the dead workspace if we display it. A
      // popout is never navigated elsewhere: main closes it with the workspace's
      // other windows, and mid-recovery it keeps showing its window, whose
      // health band says what is going on.
      if (shell.popoutRoute() !== null) return;
      const displayed = shell.displayedWorkspaceAnyId;
      if (
        displayed !== null &&
        shell.stores.workspaces.toAgentScopedId(displayed) === message.agent_id
      ) {
        shell.routeToHub();
      }
    },
    onHealthChanged: (message) => {
      // Optional in the generated type only because the field has a server-side
      // default; every frame on the wire sets it. Absent means live.
      shell.handleHealthChanged(
        message.agent_id,
        message.status,
        message.is_snapshot === true,
      );
    },
    onSnapshotStart: () => {
      shell.handleSnapshotStart();
    },
    onNotificationsChanged: (message) => {
      notificationsUi.handleNotificationsMessage(message);
    },
    onBringAppToFront: (message) => {
      // Every window gets the frame; only the one showing the workspace that signed in comes forward.
      if (shell.isWorkspaceFrameOn(message.agent_id)) electronBridge.bringAppToFront();
    },
    onOpenHelp: (message) => {
      // An in-workspace agent escalated its diagnosis. In Electron, main
      // routes the (window-broadcast) event to exactly ONE window and asks
      // it to open help via 'open-overlay' (handled below); acting here too
      // would open help in every window. In plain-browser mode there is no
      // main process, so each tab handles it locally.
      if (electronBridge.isDesktop) return;
      shell.openHelpForAgentAsk(
        message.workspace_agent_id,
        message.description,
      );
    },
    onWorkspaceRefresh: (message) => {
      // An in-workspace agent says the interface this view is running is stale.
      // Every window acts on its own frame -- no main process involvement.
      shell.reloadWorkspaceFrame(
        message.agent_id,
        message.loaded_before == null ? null : Date.parse(message.loaded_before),
      );
    },
  };
  shell.feed = feed;

  // The server's OS-dispatch gate needs this window's live focus state, not
  // just what it is displaying (see _FocusedMainWindowReader): with no main
  // window in front of the reader, the OS banner is the only nudge they see.
  // Neither route nor workspace changes on a bare focus/blur, so this can't
  // piggyback on setClientState's own call sites.
  // The window's own events only fire while keyboard focus sits in this
  // document (not inside the workspace iframe); in the desktop app, main
  // relays every window focus and blur, which is the signal that holds.
  window.addEventListener("focus", () => feed.resendClientState());
  window.addEventListener("blur", () => feed.resendClientState());
  electronBridge.onWindowFocusChanged((isFocused) => {
    setRelayedWindowFocus(isFocused);
    feed.resendClientState();
    if (isFocused) void notificationsUi.loadPrefs();
  });
  electronBridge.onScreenLockChanged((isLocked) => {
    setScreenLocked(isLocked);
    feed.resendClientState();
  });
  // A one-off message from main flashes as an in-app toast in the window it
  // happened in.
  electronBridge.onToast((toast) => {
    notificationsUi.showTransientToast(toast.title, toast.body, toast.link);
  });
  // A shared workspace's frame answered (specs/shared-with-me, 4.7): main read
  // the document's status off the response, and the tile records the verdict
  // under the window's account.
  electronBridge.onSharedFrameVerdict((report) => {
    void shell.recordSharedFrameVerdict(report.hostname, report.verdict);
  });
  // The redeem page the frame went through refused it (specs/shared-with-me,
  // 4.8): main signed a partition out of another account's session, and the
  // shell opens once more with a fresh code, or shows the open as failed.
  electronBridge.onSharedFrameRedeemRefused((report) => {
    console.warn(`[shared-with-me] the redeem refused the frame (${report.refusal})`);
    void shell.handleSharedFrameRedeemRefused(report.refusal);
  });
  // The frame landed on the accounts login page instead of the share: the
  // shell opens the workspace again (which signs the partition in afresh) or
  // shows the open as failed; the sign-in form is never left in the frame.
  electronBridge.onSharedFrameLoginNeeded((report) => {
    console.warn(`[shared-with-me] the frame on ${report.hostname} landed on the login page (sign-in failed: ${String(report.isSignInFailed)})`);
    void shell.handleSharedFrameLoginLanding(report.isSignInFailed);
  });
  // Main's ask to decide a client permission (the microphone) for the
  // workspace this window shows: the Shell draws the prompt over the frame
  // and the model answers main once the user has.
  electronBridge.onClientPermissionPrompt((ask) => clientPermissionPrompt.show(ask));

  // Register the shared page-level context BEFORE mounting so page
  // components (which the router mounts without attrs) can read the stores.
  registerAppContext({ stores: bootContext.stores, shell });

  // Another window, or another client, may have changed a workspace while
  // this window was away: what it shows of each is read again as it comes back.
  followWindowAttention(platform.workspace.readings);

  // Repaint the accent when the workspace list (and its accent cache)
  // changes -- covers the boot-before-mapping case and live color edits.
  bootContext.stores.workspaces.onChanged(() =>
    shell.repaintAccentForCurrentRoute(),
  );

  electronBridge.onNavigate((url) => {
    navigateExternalUrl(shell, url);
    m.redraw();
  });
  // The pull-out-window spec's asks from main. To a main window: return a
  // popout's window to the desktop this window shows (the popout is closing),
  // answering once the desktop has it back. To a popout with no desktop
  // window to take its window back: the OS close was pressed, so the window
  // goes back to the desktop through this popout's own page before the
  // window is destroyed.
  electronBridge.onReattachPopoutWindow((ask) => {
    void shell.handleReattachPopoutWindow(ask).then((isReportedBack) => {
      if (isReportedBack) electronBridge.popoutWindowReturned(ask.workspaceId, ask.windowId);
    });
  });
  electronBridge.onPopoutReattachRequest(() => {
    void shell.returnPopoutToDesktop().then(() => electronBridge.popoutReattached());
  });
  electronBridge.onTearOut((report) => shell.handleTearOut(report));
  electronBridge.onOpenLink((url) => shell.handleOpenLink(url));
  // Main-process asks that target exactly ONE window (main picks it): the
  // deduped open_help routing sends {kind:'help'} to the window showing the
  // affected workspace (else the most recent one).
  electronBridge.onOpenOverlay((cmd) => {
    if (typeof cmd !== "object" || cmd === null) return;
    const record = cmd as Record<string, unknown>;
    if (record.kind !== "help") return;
    shell.openHelpForAgentAsk(
      typeof record.workspace === "string" ? record.workspace : "",
      typeof record.description === "string" ? record.description : "",
    );
    m.redraw();
  });
  // The app's only in-document Escape handler. Capture phase so it runs ahead
  // of anything a page or panel registers, and the key is consumed only when a
  // surface actually took it -- an Escape nobody wanted still reaches whatever
  // is focused.
  document.addEventListener(
    "keydown",
    (event: KeyboardEvent) => {
      // The switcher's shortcut in a plain browser, where no main process catches it: the platform default,
      // and only while focus is on this document (the workspace's key presses never reach it).
      if (!electronBridge.canConfigureShortcuts && isBrowserSwitcherChord(event)) {
        event.preventDefault();
        shell.toggleWorkspaceSwitcher();
        return;
      }
      if (event.key !== "Escape") return;
      if (!shell.handleEscape()) return;
      event.stopPropagation();
      m.redraw();
    },
    true,
  );
  // The switcher's shortcut in the desktop app: main matches the binding on every key press, wherever focus
  // is, and asks the window it was pressed in.
  electronBridge.onToggleWorkspaceSwitcher(() => shell.toggleWorkspaceSwitcher());
  // The same Escape, forwarded by Electron main, which forwards EVERY one. It
  // is needed only for the case the listener above cannot see -- focus inside a
  // cross-origin iframe, whose key events never reach this document -- so it is
  // gated on that: acting on both deliveries would spend one keypress on two
  // surfaces.
  electronBridge.onEscapePressed(() => {
    if (!(document.activeElement instanceof HTMLIFrameElement)) return;
    shell.handleEscape();
    m.redraw();
  });

  mountRouter(root, shell);
  // Register after the router: preload may immediately drain clicks received
  // during bootstrap, and their shared action can navigate synchronously.
  electronBridge.onOpenNotification((entry) => {
    notificationsUi.openEntryHere(entry);
    m.redraw();
  });
  // Delegated hover/focus tooltips for the [data-tooltip] chrome (titlebar
  // buttons, etc.); one document-level install survives mithril's re-renders.
  installTooltips();
  installCursorHidingWhileTyping(document);
  feed.start(feedHandlers);

  // ``?web-login=1`` asks this window to start the browser sign-in as soon
  // as it loads: the backend's legacy /auth page URLs redirect here, and the
  // Electron shell navigates here on auth_required events. The optional
  // message explains why the sign-in is being asked for. Both senders are on
  // the user's computer. A page with none takes no such ask: its address is
  // one anybody can write, message and all.
  const bootParams = new URLSearchParams(window.location.search);
  const webLoginMessage = platform.capabilities.hasComputer
    ? consumeWebLoginParams(bootParams)
    : null;
  if (webLoginMessage !== null) {
    // The boot params are one-shot: consumed here so a later reload of the
    // same URL does not restart the flow.
    const query = bootParams.toString();
    history.replaceState(
      null,
      "",
      window.location.pathname +
        (query ? `?${query}` : "") +
        window.location.hash,
    );
    void webLogin.start(webLoginMessage);
  }
}

/** Draw the gate for as long as something stands between the page and its
 * account, or its account takes long to read, then the app. A platform whose
 * pages are served with their accounts open answers at once and never draws
 * it. An address that asks for none of the app is answered with the
 * platform's sentence instead, and no account is read for it. */
function start(): void {
  // Reporting that could not be started leaves the page as it was.
  try {
    startErrorReports(getPlatform().errorReports, pageCapture, {
      origin: window.location.origin,
      userAgent: navigator.userAgent,
    });
  } catch (error) {
    console.warn("Error reporting could not be started", error);
  }
  const root =
    document.getElementById("app") ??
    document.body.appendChild(document.createElement("div"));
  root.id = "app";
  const landingNotice = getPlatform().landingNotice();
  if (landingNotice !== null) {
    m.mount(root, { view: () => m(LandingNotice, { sentence: landingNotice }) });
    return;
  }
  const gate = new AccountGateModel();
  let isGateShown = false;
  void gate
    .open(() => {
      isGateShown = true;
      m.mount(root, { view: () => m(AccountGate, { model: gate }) });
    })
    .then((openAccountId) => {
      if (isGateShown) m.mount(root, null);
      main(root, openAccountId);
    });
}

start();
