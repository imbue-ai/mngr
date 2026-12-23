// Typed, optional facade over the Electron preload surface (`mindsNative`).
//
// Feature-detected: in plain-browser mode every call is a no-op / null, so
// shell code never branches on "am I in Electron" beyond what this module
// exposes. Only genuinely native affordances live here -- window controls,
// the native file picker, focus, multi-window -- everything else the legacy
// `window.minds` bridge carried is now owned by the SPA itself.

import type { UiNotificationEntry } from "./platform/feed/messages";

export interface FilePickerOptions {
  title?: string;
  defaultPath?: string;
  // The main process maps this to the Electron dialog property
  // (openFile / openDirectory); see ipcMain.handle('show-file-picker').
  mode?: "file" | "directory";
  properties?: string[];
}

/** Slowest to fastest; mirrors CHANNELS in electron/update-channel.js. */
export type UpdateChannel = "stable" | "beta" | "alpha";

export interface UpdateStatus {
  type:
    | "idle"
    | "checking"
    | "up-to-date"
    | "parked"
    | "update-available"
    | "update-downloaded"
    | "error"
    | "disabled";
  channel?: UpdateChannel;
  currentVersion?: string;
  /** What the channel serves. Below currentVersion exactly when parked. */
  feedVersion?: string | null;
  version?: string;
  message?: string;
  /** On an `error`: a check that could not reach the feed (or ran out its
   * deadline), a download of `version` that failed after a check found it, or
   * anything else. Optional: a main process from before it lacks it. */
  kind?: UpdateFailureKind;
  /** On `disabled`: which install cannot update itself. */
  reason?: UpdateDisabledReason;
  /** On a `source-install` `disabled`: the command that updates this copy. */
  updateCommand?: string;
  /** ISO-8601, carried on every status a settled check publishes. */
  lastCheckedAt?: string | null;
}

export type UpdateFailureKind = "network" | "download" | "other";

export type UpdateDisabledReason =
  | "source-install"
  | "dev-build"
  | "appimage-inactive";

export interface PeekedChannel {
  /** What this channel serves right now; null when it is unreachable. */
  version: string | null;
  /** Whether moving here would stop updates until the channel catches up. */
  wouldPark: boolean;
  /**
   * Whether this install sits outside a rollout the channel has already started.
   *
   * Optional: a preload that omits it leaves the row reading "Currently on
   * <version>".
   */
  isOutsideRollout?: boolean;
  error?: string;
}

export interface UpdateState {
  channel: UpdateChannel;
  currentVersion: string;
  /** Just ["stable"] when the tier configures no channel manifest host. */
  available: UpdateChannel[];
  status: UpdateStatus;
  /** ISO-8601 when a check last settled, null before the first one. */
  lastCheckedAt?: string | null;
  /**
   * The version staged for the next restart, null when nothing is.
   *
   * Read this rather than the status to answer "is an update waiting": a
   * completed download is handed to the OS installer and goes in on the next
   * launch, but the status it published is transient and any later check
   * replaces it.
   */
  downloadedVersion?: string | null;
  /**
   * How a staged update gets applied. `on-quit` (macOS) installs when the app
   * quits or from the restart control; `on-request` (Linux) installs only from
   * the install control. Optional because the state shape is shared with the
   * browser build and with tests that stub only part of the surface; silence
   * reads as on-quit, the policy every macOS build has.
   */
  installPolicy?: UpdateInstallPolicy;
  /** Whether installing raises the system password prompt (a Linux .deb). */
  needsPasswordToInstall?: boolean;
}

export type UpdateInstallPolicy = "on-quit" | "on-request";

/** Which window controls a window's bar shows (electron/window-controls.js):
 * the native macOS traffic lights, traffic lights the bar draws itself, the
 * bar's own buttons, or none (the native frame's title bar carries them). */
export type WindowControls = "native-mac" | "drawn-mac" | "buttons" | "native-frame";

export interface MindsNativeSurface {
  platform: string;
  /** Optional: a preload from before drawn traffic lights lacks it, and null
   * (main did not say) reads as the platform's own controls. */
  windowControls?: WindowControls | null;
  minimize(): void;
  maximize(): void;
  close(): void;
  /** Bounce the backend and re-prepare every window. Named `retry` on the
   * preload, where it started as the error takeover's button. */
  retry(): void;
  /** Optional: a preload from before the tray lacks it. Quits the whole app
   * through the same sequence the tray's Quit runs. */
  quitApp?(): void;
  /** Optional: a preload from before it lacks it. Quits the whole app the same
   * way, then starts it again (macOS only). */
  relaunchApp?(): void;
  showFilePicker(options: FilePickerOptions): Promise<string | null>;
  /** Open the OS's own notification-settings pane -- no app can force a
   * re-prompt once permission is declined, so this is the escape hatch.
   * Resolves to whether it actually opened. */
  openNotificationSettings(): Promise<boolean>;
  /** Open macOS's Full Disk Access list, which the browser-cookie import
   * needs the app on. Optional: a preload from before the import lacks it.
   * Resolves to whether it actually opened (false off macOS). */
  openFullDiskAccessSettings?(): Promise<boolean>;
  bringAppToFront(): void;
  openWorkspaceInNewWindow(agentId: string): void;
  claimWorkspaceWindow?(
    workspaceId: string,
    route: string,
  ): Promise<{ opened_elsewhere: boolean }>;
  openNotificationInExistingWindow?(
    route: string,
    entry: UiNotificationEntry,
  ): Promise<boolean>;
  onOpenNotification?(callback: (entry: UiNotificationEntry) => void): void;
  onNavigate(callback: (url: string) => void): void;
  onOpenOverlay(callback: (cmd: unknown) => void): void;
  onCloseActiveTab(callback: () => void): void;
  onEscapePressed(callback: () => void): void;
  // Main relays each window's own focus and blur (the signal the renderer
  // cannot see while keyboard focus sits inside the workspace iframe).
  onWindowFocusChanged?(callback: (isFocused: boolean) => void): void;
  // The OS locked or unlocked the screen (macOS and Windows only).
  onScreenLockChanged?(callback: (isLocked: boolean) => void): void;
  // Main asks this window to flash an in-app toast.
  onToast?(callback: (toast: NativeToast) => void): void;
  // Renderer -> main shell-event relay (workspace_stopped, focus requests).
  // Added alongside the SPA shell; older preloads lack it, hence optional.
  sendShellEvent?(event: { type: string } & Record<string, unknown>): void;
  // Display zoom (Settings > Display). Optional: a preload from before the
  // setting shipped lacks them, and the browser build scales with the browser.
  getDisplayZoom?(): Promise<number>;
  setDisplayZoom?(percent: number): Promise<number>;
  // Keyboard shortcuts (Settings > Keyboard shortcuts). Optional: a preload from
  // before the setting shipped lacks them, and the browser build has no main
  // process to catch a key pressed inside the workspace.
  getKeyboardShortcuts?(): Promise<KeyboardShortcuts>;
  setWorkspaceSwitcherShortcut?(value: ShortcutChord | null | "default"): Promise<KeyboardShortcuts>;
  captureShortcutChord?(): Promise<ShortcutCapture>;
  cancelShortcutCapture?(): Promise<void>;
  onToggleWorkspaceSwitcher?(callback: () => void): void;
  onKeyboardShortcutsChanged?(callback: (shortcuts: KeyboardShortcuts) => void): void;
  // Which app version the previous launch ran. Optional: a preload from before
  // it lacks it, and the browser build has no app version of its own.
  getLaunchVersionChange?(): Promise<LaunchVersionChange>;
  // Release channels. Optional: a preload from before channels shipped lacks
  // them, and the browser build has no binary to update at all.
  getUpdateState?(): Promise<UpdateState>;
  peekUpdateChannels?(): Promise<Record<string, PeekedChannel>>;
  setUpdateChannel?(channel: UpdateChannel): Promise<UpdateState>;
  checkForUpdates?(): Promise<UpdateState>;
  // Resolves the failure as a payload: a rejected invoke would arrive wrapped
  // in Electron's "Error invoking remote method" text. A stub that resolves
  // nothing (the browser build, a partial test surface) reads as success.
  installUpdate?(): Promise<InstallUpdateOutcome | void>;
  onUpdateStatus?(callback: (status: UpdateStatus) => void): void;
  // Pulled-out windows (the pull-out-window spec). Optional: a preload from
  // before the feature lacks them, and the browser build has no windows.
  openPopoutWindow?(request: PopoutOpenRequest): void;
  // A workspace title-bar drag main watches from here (the pull-out-window
  // spec, section 5.1); it reports each step of the tear-out through onTearOut.
  beginWorkspaceWindowDrag?(request: WorkspaceWindowDragRequest): void;
  endWorkspaceWindowDrag?(
    workspaceId: string,
    windowId: string,
    isDetached: boolean,
    isCancelled: boolean | null,
  ): void;
  onTearOut?(callback: (report: TearOutReport) => void): void;
  // The popout's own bar was pressed; main follows the cursor until the release.
  beginPopoutDrag?(grab: PopoutGrab): void;
  endPopoutBarDrag?(): void;
  // The popout's window is no longer pulled out; main destroys the window.
  closePopout?(): void;
  // The reattach main asked this popout's own page for (an OS close with no
  // desktop window to take the window back) has been sent.
  popoutReattached?(): void;
  setPopoutTitle?(title: string): void;
  onPopoutReattachRequest?(callback: () => void): void;
  // A main window is asked to return a popout's window to the desktop it
  // shows: the popout is closing.
  onReattachPopoutWindow?(callback: (ask: PopoutReattachAsk) => void): void;
  // This main window's desktop has the asked-for window back; main closes its popout.
  popoutWindowReturned?(workspaceId: string, windowId: string): void;
  // Link routing (electron/link-routing.js). Optional: a preload from before
  // it lacks them, and the browser build opens popups itself.
  reportWorkspaceLinkHandling?(
    report: WorkspaceLinkHandlingReport | null,
  ): void;
  onOpenLink?(callback: (url: string) => void): void;
  openExternalLink?(url: string): void;
  // Immersive mode (the Screen integration spec, section 5.2 step 3): the
  // window's menu shortcuts go off and its key relays pause while on.
  // Optional: a preload from before immersive mode lacks it, and the browser
  // build has no accelerators or relays to silence.
  setImmersive?(on: boolean): void;
  // Shared workspaces (specs/shared-with-me, 4.7 and 4.8). Optional: a preload
  // from before them lacks them, and the browser build holds the accounts
  // session itself.
  onSharedFrameVerdict?(callback: (report: SharedFrameVerdictReport) => void): void;
  onSharedFrameRedeemRefused?(callback: (report: SharedFrameRedeemRefusedReport) => void): void;
  onSharedFrameLoginNeeded?(callback: (report: SharedFrameLoginReport) => void): void;
  // This window's renderer process id, which names its lane in a profiling
  // trace beside Chromium's own. Optional: a preload from before profiling
  // lacks it, and the browser build has no process of its own to name.
  rendererPid?: number;
  // Client permissions (the client-permissions spec, section 5.5): main asks
  // this window's page to decide a capability of this computer for the
  // workspace it shows, and the page answers. Optional: a preload from before
  // the gate lacks them, and the browser build leaves it to the browser's own
  // per-origin prompt.
  onClientPermissionPrompt?(callback: (ask: ClientPermissionAsk) => void): void;
  answerClientPermission?(answer: ClientPermissionAnswer): void;
}

/** The capabilities of this computer a workspace's pages may be allowed to
 * use: W3C Permissions Policy feature names (D2). */
export type ClientPermissionName = "microphone";

/** Main's ask of this window's page to decide a client permission for the
 * workspace its frame shows: the user's stored decision is "ask", so the page
 * draws Studio's prompt and answers with `answerClientPermission`. The
 * workspace is named as the Permissions tab names it. */
export interface ClientPermissionAsk {
  promptId: string;
  workspaceId: string;
  permission: ClientPermissionName;
  workspaceName: string;
  /** Whether the answer may be stored for the workspace. An answer that may
   * not be lasts this session at most: an Allow for the session, a Don't
   * allow once. */
  isRememberable: boolean;
}

/** The page's answer to an ask. A remembered answer is already in the store
 * when this is sent (the page writes before it answers); an unremembered Allow
 * is a session grant and an unremembered Don't allow is one-shot (D12). */
export interface ClientPermissionAnswer {
  promptId: string;
  decision: "granted" | "denied";
  isRemembered: boolean;
}

/** A toast's link to a workspace's Client permissions section; `text` is the
 * words of the toast's body that open it. */
export interface ToastLink {
  kind: "client-permissions";
  workspaceId: string;
  text: string;
}

/** A one-off in-app toast main asks this window to show. */
export interface NativeToast {
  title: string;
  body: string;
  link: ToastLink | null;
}

/** What a shared workspace's frame document answered, as main read it off
 * the response: which host, and the verdict the tile records. */
export interface SharedFrameVerdictReport {
  hostname: string;
  verdict: "admitted" | "refused" | "misconfigured" | "offline";
}

/** How the redeem page refused the frame navigated to it: `session_mismatch`
 * when the partition held another account's session (main has signed it out,
 * and a fresh open redeems into a clean partition), `refused` for any other
 * answer but the redirect onto the share. */
export interface SharedFrameRedeemRefusedReport {
  refusal: "session_mismatch" | "refused";
}

/** A shared workspace's frame landed on the accounts login page instead of
 * the share: with `isSignInFailed`, the redeem itself failed (a spent code);
 * without it, the broker wanted a confirmation the redeem did not carry. */
export interface SharedFrameLoginReport {
  hostname: string;
  isSignInFailed: boolean;
}

/** This launch's app version against the previous launch's, as main recorded
 * it at startup (electron/launch-version.js). */
export interface LaunchVersionChange {
  /** The version the previous launch ran; null on an install's first launch,
   * and on the first launch of a build that started recording it. */
  previousVersion: string | null;
  /** This is the first launch into a new app version. */
  isFirstLaunchAfterUpdate: boolean;
}

/** Why the main process could not install the staged update, or null when it is quitting into it. */
export interface InstallUpdateOutcome {
  error: string | null;
  /** "no-signal" when the install neither started nor reported an error, so
   * it may still be under way; optional for a main process from before it. */
  kind?: InstallFailureKind;
}

export type InstallFailureKind = "failed" | "no-signal";

/** A staged update that did not install; `message` is the main process's own text. */
export class InstallUpdateError extends Error {
  readonly kind: InstallFailureKind;

  constructor(message: string, kind: InstallFailureKind) {
    super(message);
    this.name = "InstallUpdateError";
    this.kind = kind;
  }
}

/** A workspace window to open in a desktop window of its own beside this one
 * (the pull-out-window spec): what main needs to open it. */
export interface PopoutOpenRequest {
  workspaceId: string;
  windowId: string;
  title: string;
  width: number;
  height: number;
}

/** A workspace title-bar drag for main to watch: the window's rendered size
 * and where inside it the pointer holds it, so the popout main opens once the
 * cursor leaves this window is sized and held the same way. */
export interface WorkspaceWindowDragRequest extends PopoutOpenRequest {
  grabX: number;
  grabY: number;
}

/** One step of a watched drag, as main reports it: the cursor left the window
 * by the tear-out distance and a popout follows it ("out"), came back inside
 * ("in"), or the button was released while out ("released"). */
export interface TearOutReport {
  workspaceId: string;
  windowId: string;
  phase: "out" | "in" | "released";
}

/** Where the pointer holds a popout's bar, in the popout's own CSS pixels. */
export interface PopoutGrab {
  grabX: number;
  grabY: number;
}

/** Main's ask of a main window to return a pulled-out window of the workspace
 * it shows to the desktop, at the window's kept frame (the popout is closing). */
export interface PopoutReattachAsk {
  workspaceId: string;
  windowId: string;
}

/** What a workspace's page promised when it announced readiness: that it
 * opens the links main hands back (minds:open-link), and custom-scheme ones
 * among them. */
export interface WorkspaceLinkPromises {
  opensLinks: boolean;
  opensCustomSchemeLinks: boolean;
}

/** The workspace a window's frame shows, as main routes that window's popups,
 * with what its page promised. */
export interface WorkspaceLinkHandlingReport extends WorkspaceLinkPromises {
  workspaceId: string;
}

declare global {
  interface Window {
    mindsNative?: MindsNativeSurface;
  }
}

function native(): MindsNativeSurface | null {
  // Guarded for the sake of the view suites, which render components straight
  // to vnodes under node with no DOM at all. Every caller already treats null
  // as "not the desktop app", so there is nothing else to answer there.
  if (typeof window === "undefined") return null;
  return window.mindsNative ?? null;
}

/** One key chord, as the main process records and matches it (electron/keyboard-shortcuts.js). */
export interface ShortcutChord {
  code: string;
  key: string;
  meta: boolean;
  control: boolean;
  alt: boolean;
  shift: boolean;
}

/** One binding as Settings shows it. */
export interface ShortcutBinding {
  /** Null while the shortcut is turned off. */
  chord: ShortcutChord | null;
  /** What to show for it; null while it is off. */
  label: string | null;
  defaultLabel: string;
  isDefault: boolean;
}

export interface KeyboardShortcuts {
  workspaceSwitcher: ShortcutBinding;
}

/** What a capture resolves with: the chord pressed, or that it was cancelled. */
export interface ShortcutCapture {
  chord?: ShortcutChord;
  cancelled?: boolean;
}

/** Whether the page runs on an Apple platform, whose command key is Cmd. */
export function isApplePlatform(): boolean {
  return typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);
}

/** The switcher's shortcut in a plain browser, which has no main process to rebind it: the platform's default. A keydown
 * with no key (Chromium sends one as a plain Event for a datalist or autofill pick) is never the chord. */
export function isBrowserSwitcherChord(event: KeyboardEvent): boolean {
  if (typeof event.key !== "string") return false;
  if (event.key.toLowerCase() !== "k" || event.altKey) return false;
  return isApplePlatform()
    ? event.metaKey && !event.ctrlKey && !event.shiftKey
    : event.ctrlKey && event.shiftKey && !event.metaKey;
}

export const electronBridge = {
  get isDesktop(): boolean {
    return native() !== null;
  },
  get isMacPlatform(): boolean {
    return native()?.platform === "darwin";
  },
  /** Whether the bar draws macOS-style traffic lights itself, on a platform
   * that has no native ones. */
  get isTrafficLightsDrawn(): boolean {
    return native()?.windowControls === "drawn-mac";
  },
  /** Whether the window keeps its native frame, whose title bar carries the
   * window controls. */
  get isNativeFrame(): boolean {
    return native()?.windowControls === "native-frame";
  },
  minimize(): void {
    native()?.minimize();
  },
  maximize(): void {
    native()?.maximize();
  },
  close(): void {
    native()?.close();
  },
  /** Restart the app's backend -- the one action that fixes a dead discovery
   * consumer. The machines themselves keep running. */
  restartApp(): void {
    native()?.retry();
  },
  /** Whether the page can quit the whole app: the desktop app, on a preload
   * that knows how. The one way to quit on a Linux desktop with no tray. */
  get canQuitApp(): boolean {
    return native()?.quitApp !== undefined;
  },
  quitApp(): void {
    native()?.quitApp?.();
  },
  /** Whether the page can quit and reopen the whole app: the desktop app on
   * macOS, on a preload that knows how. What a Full Disk Access grant needs
   * before it applies. */
  get canRelaunchApp(): boolean {
    return native()?.relaunchApp !== undefined && electronBridge.isMacPlatform;
  },
  relaunchApp(): void {
    native()?.relaunchApp?.();
  },
  async showFilePicker(options: FilePickerOptions): Promise<string | null> {
    const surface = native();
    if (surface === null) return null;
    return surface.showFilePicker(options);
  },
  async openNotificationSettings(): Promise<boolean> {
    const surface = native();
    if (surface === null) return false;
    return surface.openNotificationSettings();
  },
  /** Whether this chrome can open macOS's Full Disk Access list: the desktop
   * app on a Mac, on a preload that knows how. */
  get canOpenFullDiskAccessSettings(): boolean {
    return this.isMacPlatform && native()?.openFullDiskAccessSettings !== undefined;
  },
  /** Resolves to whether the list actually opened. */
  async openFullDiskAccessSettings(): Promise<boolean> {
    return (await native()?.openFullDiskAccessSettings?.()) ?? false;
  },
  bringAppToFront(): void {
    native()?.bringAppToFront();
  },
  openWorkspaceInNewWindow(agentId: string): void {
    native()?.openWorkspaceInNewWindow(agentId);
  },
  /** Ask before this window navigates onto a workspace: resolves true when
   * main raised the workspace's own main window instead (this window stays
   * put), false when this window may go ahead. Null outside the desktop app,
   * where windows and tabs are not deduplicated. */
  claimWorkspaceWindow(
    workspaceId: string,
    route: string,
  ): Promise<boolean> | null {
    const claim = native()?.claimWorkspaceWindow?.(workspaceId, route);
    return claim === undefined
      ? null
      : claim.then((answer) => answer.opened_elsewhere);
  },
  /** Null when unavailable; false when this window should handle the click. */
  openNotificationInExistingWindow(
    route: string,
    entry: UiNotificationEntry,
  ): Promise<boolean> | null {
    return native()?.openNotificationInExistingWindow?.(route, entry) ?? null;
  },
  onOpenNotification(callback: (entry: UiNotificationEntry) => void): void {
    native()?.onOpenNotification?.(callback);
  },
  onNavigate(callback: (url: string) => void): void {
    native()?.onNavigate(callback);
  },
  onOpenOverlay(callback: (cmd: unknown) => void): void {
    native()?.onOpenOverlay(callback);
  },
  onCloseActiveTab(callback: () => void): void {
    native()?.onCloseActiveTab(callback);
  },
  onEscapePressed(callback: () => void): void {
    native()?.onEscapePressed(callback);
  },
  onWindowFocusChanged(callback: (isFocused: boolean) => void): void {
    native()?.onWindowFocusChanged?.(callback);
  },
  onScreenLockChanged(callback: (isLocked: boolean) => void): void {
    native()?.onScreenLockChanged?.(callback);
  },
  onToast(callback: (toast: NativeToast) => void): void {
    native()?.onToast?.(callback);
  },
  sendShellEvent(event: { type: string } & Record<string, unknown>): void {
    native()?.sendShellEvent?.(event);
  },

  /** The stored display zoom percent; null in the browser, and on a desktop
   * build older than the setting. */
  async getDisplayZoom(): Promise<number | null> {
    return (await native()?.getDisplayZoom?.()) ?? null;
  },
  /** Store and apply a display zoom percent; resolves the stored value, or
   * null where the shell cannot scale windows. */
  async setDisplayZoom(percent: number): Promise<number | null> {
    return (await native()?.setDisplayZoom?.(percent)) ?? null;
  },

  /** Whether this chrome can rebind keyboard shortcuts: the desktop app, on a preload that knows how. */
  get canConfigureShortcuts(): boolean {
    return native()?.getKeyboardShortcuts !== undefined;
  },
  /** The bindings the main process holds; null where there is no main process to hold them. */
  async getKeyboardShortcuts(): Promise<KeyboardShortcuts | null> {
    return (await native()?.getKeyboardShortcuts?.()) ?? null;
  },
  /** Store a chord, turn the shortcut off (null), or restore the default. Rejects with main's own sentence when
   * the chord cannot be used. */
  async setWorkspaceSwitcherShortcut(value: ShortcutChord | null | "default"): Promise<KeyboardShortcuts | null> {
    return (await native()?.setWorkspaceSwitcherShortcut?.(value)) ?? null;
  },
  /** The next chord pressed in this window, which main swallows; cancelled on Escape. */
  async captureShortcutChord(): Promise<ShortcutCapture> {
    return (await native()?.captureShortcutChord?.()) ?? { cancelled: true };
  },
  cancelShortcutCapture(): void {
    void native()?.cancelShortcutCapture?.();
  },
  onToggleWorkspaceSwitcher(callback: () => void): void {
    native()?.onToggleWorkspaceSwitcher?.(callback);
  },
  onKeyboardShortcutsChanged(callback: (shortcuts: KeyboardShortcuts) => void): void {
    native()?.onKeyboardShortcutsChanged?.(callback);
  },
  /** What the workspace menu shows for the shortcut that opens it: main's binding in the desktop app (null while it
   * is off), the fixed default in a browser. */
  async workspaceSwitcherShortcutLabel(): Promise<string | null> {
    const surface = native();
    if (surface === null) return isApplePlatform() ? "⌘K" : "Ctrl+Shift+K";
    return (await surface.getKeyboardShortcuts?.())?.workspaceSwitcher.label ?? null;
  },

  /** Whether this is the first launch into a new app version. False in the
   * browser, which has no app version of its own to have updated. */
  async isFirstLaunchAfterAppUpdate(): Promise<boolean> {
    return (await native()?.getLaunchVersionChange?.())?.isFirstLaunchAfterUpdate ?? false;
  },

  /** Null in the browser, and on a desktop build older than release channels. */
  async getUpdateState(): Promise<UpdateState | null> {
    return (await native()?.getUpdateState?.()) ?? null;
  },
  async peekUpdateChannels(): Promise<Record<string, PeekedChannel>> {
    return (await native()?.peekUpdateChannels?.()) ?? {};
  },
  async setUpdateChannel(channel: UpdateChannel): Promise<UpdateState | null> {
    return (await native()?.setUpdateChannel?.(channel)) ?? null;
  },
  async checkForUpdates(): Promise<UpdateState | null> {
    return (await native()?.checkForUpdates?.()) ?? null;
  },
  /**
   * Rejects with an InstallUpdateError when the install did not go through.
   * Resolves only when the app is staying up after a successful install --
   * the quit was cancelled at the running-workspaces prompt; when
   * the quit goes ahead the app exits and the call never settles.
   */
  async installUpdate(): Promise<void> {
    const outcome = await native()?.installUpdate?.();
    if (outcome && outcome.error !== null)
      throw new InstallUpdateError(outcome.error, outcome.kind ?? "failed");
  },
  onUpdateStatus(callback: (status: UpdateStatus) => void): void {
    native()?.onUpdateStatus?.(callback);
  },

  /** Whether this chrome can pull a workspace window out into its own desktop
   * window: only the desktop app, on a preload that knows how. */
  get canPopOut(): boolean {
    return native()?.openPopoutWindow !== undefined;
  },
  openPopoutWindow(request: PopoutOpenRequest): void {
    native()?.openPopoutWindow?.(request);
  },
  beginWorkspaceWindowDrag(request: WorkspaceWindowDragRequest): void {
    native()?.beginWorkspaceWindowDrag?.(request);
  },
  endWorkspaceWindowDrag(
    workspaceId: string,
    windowId: string,
    isDetached: boolean,
    isCancelled: boolean | null,
  ): void {
    native()?.endWorkspaceWindowDrag?.(
      workspaceId,
      windowId,
      isDetached,
      isCancelled,
    );
  },
  onTearOut(callback: (report: TearOutReport) => void): void {
    native()?.onTearOut?.(callback);
  },
  beginPopoutDrag(grab: PopoutGrab): void {
    native()?.beginPopoutDrag?.(grab);
  },
  endPopoutBarDrag(): void {
    native()?.endPopoutBarDrag?.();
  },
  closePopout(): void {
    native()?.closePopout?.();
  },
  popoutReattached(): void {
    native()?.popoutReattached?.();
  },
  setPopoutTitle(title: string): void {
    native()?.setPopoutTitle?.(title);
  },
  onPopoutReattachRequest(callback: () => void): void {
    native()?.onPopoutReattachRequest?.(callback);
  },
  onReattachPopoutWindow(callback: (ask: PopoutReattachAsk) => void): void {
    native()?.onReattachPopoutWindow?.(callback);
  },
  popoutWindowReturned(workspaceId: string, windowId: string): void {
    native()?.popoutWindowReturned?.(workspaceId, windowId);
  },

  /** Tell main which workspace this window's frame shows and whether it opens
   * links, or null when no frame is mounted. */
  reportWorkspaceLinkHandling(
    report: WorkspaceLinkHandlingReport | null,
  ): void {
    native()?.reportWorkspaceLinkHandling?.(report);
  },
  /** Main caught a popup or frame navigation the mounted workspace asked for
   * and hands its URL back, for the workspace to open where it belongs. */
  onOpenLink(callback: (url: string) => void): void {
    native()?.onOpenLink?.(callback);
  },
  /** Whether main decides every client-permission request of a workspace's
   * frames (its gate, specs/workspace-microphone-permission): only the desktop
   * app, on a preload that relays the gate's prompts. */
  get decidesClientPermissions(): boolean {
    return native()?.onClientPermissionPrompt !== undefined;
  },
  /** Whether main opens the external links a workspace hands it (minds:open-external). */
  get opensExternalLinks(): boolean {
    return native()?.openExternalLink !== undefined;
  },
  /** Open an external link the mounted workspace handed over outside the app (minds:open-external); a mailto:,
   * tel: or custom-scheme link asks the user first. */
  openExternalLink(url: string): void {
    native()?.openExternalLink?.(url);
  },
  /** Tell main this window's frame entered or left immersive mode, so its
   * menu shortcuts and key relays stay out of the way while it lasts. */
  setImmersive(on: boolean): void {
    native()?.setImmersive?.(on);
  },

  onSharedFrameVerdict(callback: (report: SharedFrameVerdictReport) => void): void {
    native()?.onSharedFrameVerdict?.(callback);
  },
  onSharedFrameRedeemRefused(callback: (report: SharedFrameRedeemRefusedReport) => void): void {
    native()?.onSharedFrameRedeemRefused?.(callback);
  },
  onSharedFrameLoginNeeded(callback: (report: SharedFrameLoginReport) => void): void {
    native()?.onSharedFrameLoginNeeded?.(callback);
  },
  /** This window's renderer process id; null in the browser, and on a
   * desktop build older than profiling. */
  get rendererPid(): number | null {
    return native()?.rendererPid ?? null;
  },
  /** Main asks this window's page to decide a client permission (the
   * microphone) for the workspace it shows. Never fires in the browser. */
  onClientPermissionPrompt(callback: (ask: ClientPermissionAsk) => void): void {
    native()?.onClientPermissionPrompt?.(callback);
  },
  answerClientPermission(answer: ClientPermissionAnswer): void {
    native()?.answerClientPermission?.(answer);
  },
};
