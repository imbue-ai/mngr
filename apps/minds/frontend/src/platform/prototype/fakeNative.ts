// A stand-in for the Electron preload's surface, so the prototype draws the
// desktop app's own chrome (window controls, the update card, the shortcut
// settings) in a plain browser tab. Window actions do nothing; what main
// would answer is the scenario's.

import type {
  KeyboardShortcuts,
  LaunchVersionChange,
  MindsNativeSurface,
  PeekedChannel,
  UpdateState,
  WindowControls,
} from "../../electron-bridge";
import type { PrototypeChrome } from "./session";

const PLATFORM_OF_CHROME: Record<Exclude<PrototypeChrome, "browser">, string> = {
  mac: "darwin",
  windows: "win32",
  "linux-native-frame": "linux",
};

const CONTROLS_OF_CHROME: Record<Exclude<PrototypeChrome, "browser">, WindowControls> = {
  mac: "native-mac",
  windows: "buttons",
  "linux-native-frame": "native-frame",
};

export const UP_TO_DATE: UpdateState = {
  channel: "stable",
  currentVersion: "0.6.2",
  available: ["stable", "beta", "alpha"],
  status: { type: "up-to-date", channel: "stable", currentVersion: "0.6.2", lastCheckedAt: "2026-12-14T09:12:00Z" },
  lastCheckedAt: "2026-12-14T09:12:00Z",
  downloadedVersion: null,
  installPolicy: "on-quit",
};

const SHORTCUTS: KeyboardShortcuts = {
  workspaceSwitcher: {
    chord: { code: "KeyK", key: "k", meta: true, control: false, alt: false, shift: false },
    label: "⌘K",
    defaultLabel: "⌘K",
    isDefault: true,
  },
};

function ignore(): void {}

export const NOT_AFTER_AN_UPDATE: LaunchVersionChange = { previousVersion: null, isFirstLaunchAfterUpdate: false };

export function fakeNativeSurface(
  chrome: Exclude<PrototypeChrome, "browser">,
  updateState: UpdateState,
  launchVersionChange: LaunchVersionChange,
): MindsNativeSurface {
  const channels: Record<string, PeekedChannel> = {
    stable: { version: "0.6.2", wouldPark: false },
    beta: { version: "0.7.0-beta.3", wouldPark: false },
    alpha: { version: "0.7.0-alpha.9", wouldPark: false },
  };
  return {
    platform: PLATFORM_OF_CHROME[chrome],
    windowControls: CONTROLS_OF_CHROME[chrome],
    minimize: ignore,
    maximize: ignore,
    close: ignore,
    retry: ignore,
    quitApp: ignore,
    relaunchApp: ignore,
    showFilePicker: () => Promise.resolve("/Users/you/Documents"),
    openNotificationSettings: () => Promise.resolve(true),
    openFullDiskAccessSettings: () => Promise.resolve(true),
    bringAppToFront: ignore,
    openWorkspaceInNewWindow: ignore,
    onNavigate: ignore,
    onOpenOverlay: ignore,
    onCloseActiveTab: ignore,
    onEscapePressed: ignore,
    onWindowFocusChanged: ignore,
    onScreenLockChanged: ignore,
    onToast: ignore,
    sendShellEvent: ignore,
    getDisplayZoom: () => Promise.resolve(100),
    setDisplayZoom: (percent) => Promise.resolve(percent),
    getKeyboardShortcuts: () => Promise.resolve(SHORTCUTS),
    setWorkspaceSwitcherShortcut: () => Promise.resolve(SHORTCUTS),
    captureShortcutChord: () => Promise.resolve({ cancelled: true }),
    cancelShortcutCapture: () => Promise.resolve(),
    onToggleWorkspaceSwitcher: ignore,
    onKeyboardShortcutsChanged: ignore,
    getLaunchVersionChange: () => Promise.resolve(launchVersionChange),
    getUpdateState: () => Promise.resolve(updateState),
    peekUpdateChannels: () => Promise.resolve(channels),
    setUpdateChannel: () => Promise.resolve(updateState),
    checkForUpdates: () => Promise.resolve(updateState),
    installUpdate: () => Promise.resolve(),
    onUpdateStatus: ignore,
    openPopoutWindow: ignore,
    onTearOut: ignore,
    onPopoutReattachRequest: ignore,
    onReattachPopoutWindow: ignore,
    onOpenLink: ignore,
    openExternalLink: ignore,
    setImmersive: ignore,
    onSharedFrameVerdict: ignore,
    onSharedFrameRedeemRefused: ignore,
    onSharedFrameLoginNeeded: ignore,
    onClientPermissionPrompt: ignore,
    answerClientPermission: ignore,
  };
}
