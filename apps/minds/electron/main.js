const { BrowserWindow, Menu, Notification, Tray, clipboard, contentTracing, crashReporter, dialog, ipcMain, net, shell, app, session, screen, nativeImage, powerMonitor } = require('electron');
const crypto = require('crypto');
const os = require('os');
const path = require('path');
const fs = require('fs');
const { spawn, execFile } = require('child_process');
const paths = require('./paths');
const { initElectronLogging, closeElectronLogging } = require('./logger');
const { initConsoleCapture, recordConsoleMessage, closeConsoleCapture } = require('./console-capture');
const { initSentry, captureManualReport, isNativeCrashReportingEnabled } = require('./sentry');
const { createCrashAnnotator } = require('./crash-annotations');
const { ensureLegacyLatchkeyLink, migrateLegacyDataDir, recordMigrationFailure } = require('./migrate-data-dir');
const { runEnvSetup } = require('./env-setup');
const {
  RETRY_START,
  crashTakeover,
  logFileNameFor,
  retryStartsFrom,
  setupFailureTakeover,
  startFailureTakeover,
} = require('./startup-failure');
const { isSecretStartupLogLine } = require('./startup-log');
const { startBackend, shutdown, getBackendProcess } = require('./backend');
const { decideStartupRoute } = require('./startup-routing');
const { declaredUrlSchemes, deeplinkTargetPath, extractDeeplinkUrlFromArgv, protocolClientRegistrations } = require('./deeplink');
const {
  SCHEME_MIME_TYPES,
  DESKTOP_ENTRY_FILENAME,
  ICON_PIXEL_SIZE,
  desktopEntryPaths,
  renderDesktopEntry,
} = require('./linux-desktop-entry');
const {
  NO_SANDBOX_SWITCH,
  decideSandboxRelaunch,
  detectSandboxAvailability,
  isSandboxRelaunched,
} = require('./linux-sandbox');
const { startRelaunchAfterExit } = require('./linux-relaunch');
const { createCertificateVerifyProc, loadForwardProxyCa } = require('./forward-proxy-trust');
const { createWorkspaceRequestFailureRecorder } = require('./workspace-request-failures');
// Workspace-URL classification lives in ./surface-routing so it can be
// unit-tested under plain node (main.js can't be required outside Electron).
const {
  SPA_WORKSPACE_ID,
  SPA_WORKSPACE_ID_RE,
  parseOverlayBehindWorkspaceId,
  parseWorkspaceId,
  parsePopoutRoute,
  popoutRoutePath,
} = require('./surface-routing');
// The SPA routes that show a workspace surface: /workspace/<id>, and its
// legacy /options spelling, which the SPA redirects into Settings floated
// over that workspace (so a saved session on it restores there).
const SPA_WORKSPACE_SURFACE_RE = new RegExp(`^/workspace/(${SPA_WORKSPACE_ID})(?:/options)?/?$`, 'i');
const {
  DEVICE_ACCOUNT_ID,
  accountHomePath,
  accountIdAfterNavigation,
} = require('./account-routing');
const { findWorkspaceRow, withAccountRows, workspaceRowFromFrameEntry } = require('./workspace-lists');
const {
  accountIdForWindowUrl,
  backendSessionCookieFor,
  BACKEND_SESSION_COOKIE_NAME,
  headersWithoutFrameAncestors,
  loginPageLanding,
  isHostUnderSharedDomain,
  isSharedRouteId,
  partitionNameForAccount,
  redeemFrameRefusal,
  workspaceRowKeyOfRouteId,
  sharedCookieRemovals,
  sharedDomainsOfRows,
  sharedFramePolicyFor,
  sharedFrameVerdictOfLoadFailure,
  sharedRowKeysOfRows,
  sharedWorkspacesOfRows,
} = require('./account-partitions');
// Pulled-out workspace windows (the pull-out-window spec): the pure decisions
// live in ./popout-policy so they can be unit-tested under plain node.
const {
  followPosition,
  windowGrab,
  popoutOpenBounds,
  surfaceBounds,
  isTornOut,
  canWatchDragForTearOut,
  isReattachHandshakeNeeded,
  isNavigationTarget,
  TITLEBAR_HEIGHT,
  POPOUT_MIN_WIDTH,
  POPOUT_MIN_HEIGHT,
} = require('./popout-policy');
const { createTearOutWatch } = require('./tear-out-watch');
const {
  createBannerRegistry,
  isInAppNotificationRoute,
  linkFallbackFor,
  nativeNotificationOptionsFor,
  routeNotificationClick,
} = require('./notifications');
const {
  decideWorkspaceWindowTarget,
  dedupeRestoreEntries,
  isBareWorkspaceRoute,
  resolveDuplicateWorkspaceLanding,
} = require('./window-policy');
const {
  OPEN_EXTERNAL_PERMISSION,
  decidePermissionRequest,
  isKeyRelaySilenced,
  originOf,
} = require('./immersive-policy');
const {
  shouldWriteSessionState,
  createDebouncedSaver,
  isSameSavedWindow,
  splitRestoreEntries,
} = require('./session-persistence');
const updater = require('./updater');
const { INSTALL_NO_SIGNAL_CODE } = require('./install-policy');
const displayZoom = require('./display-zoom');
const keyboardShortcuts = require('./keyboard-shortcuts');
const launchVersion = require('./launch-version');
const { NATIVE_FRAME, resolveWindowControls, windowControlsSwitch } = require('./window-controls');
const { removeLegacyNameDirs } = require('./legacy-name-cleanup');
const { PRODUCT_DISPLAY_NAME } = require('./product-name');
// Window / quit lifecycle decisions live in ./lifecycle-policy so they can be
// unit-tested under plain node (main.js can't be required outside Electron).
const {
  shouldOpenWindowOnActivate,
  decideNewWindowTarget,
  isBackgroundLaunch,
  decideSecondInstanceAction,
  shouldShowDockIcon,
} = require('./lifecycle-policy');
const { chromiumTracingOptions, flushChromiumTrace, profilePathFromLaunch, sidecarPathFor } = require('./profiling');
// Right-click (context) menu logic lives in ./context-menu so it can be
// unit-tested under plain node (main.js can't be required outside Electron).
const { registerContextMenuFor } = require('./context-menu');
const { formatGpuProcessGone } = require('./gpu-diagnostics');
const {
  formatActivateStart,
  formatActivateEnd,
  formatFocusRelayStart,
  formatFocusRelayEnd,
} = require('./activation-diagnostics');
const { createExternalOpener, createLinkRouter, isCustomSchemeUrl, isExternalUrl } = require('./link-routing');
const { createExternalLinkPermissions } = require('./external-link-permissions');
const { askingShellHostname, createShellClientIds } = require('./shell-client-ids');
const { runLegacyShellClientIdImport } = require('./legacy-shell-client-id-import');
const { readLegacyShellClientIds } = require('./legacy-shell-client-ids');
const { clientPermissionNameOf, createClientPermissionGate, parseDecisionBody } = require('./client-permission-policy');
const { isLaunchRefused, offerMoveToApplications } = require('./install-location');
// Imported for ToDesktop's smoke test, which the import itself arms when
// TODESKTOP_SMOKE_TEST is set. Never `init()`ed: that builds an updater agent
// whose constructor sets `allowDowngrade = true` on the shared electron-updater
// singleton, and electron/updater.js drives updates instead.
const todesktop = require('@todesktop/runtime');

// A packaged macOS app outside an Applications folder starts nothing: it only
// offers to move itself (see install-location.js).
if (
  isLaunchRefused({
    platform: process.platform,
    isPackaged: app.isPackaged,
    isSmokeTest: todesktop.isSmokeTestMode,
    isInApplicationsFolder: () => app.isInApplicationsFolder(),
  })
) {
  // Chromium writes its profile into userData once ready. Left at Electron's
  // default, that is the folder holding every tier's state root, and the
  // tier's own root is not used because the migration below has not run.
  app.setPath('userData', path.join(app.getPath('temp'), 'imbue-studio-refused-launch'));
  app
    .whenReady()
    .then(() => offerMoveToApplications({ app, dialog }))
    .catch((err) => {
      console.error(`[install-location] could not offer the move to Applications: ${err.stack || err}`);
      app.exit(1);
    });
  return;
}

// After the single-web-context collapse each window is ONE BrowserWindow whose
// page is the Imbue Studio SPA (titlebar + hub pages + the sandboxed workspace
// iframe + in-DOM modals, all Mithril-rendered). The main process no longer
// consumes any event stream of its own: each renderer owns a /ui/ws
// WebSocket and relays the few events main acts on over the 'shell-event'
// IPC channel. Main owns the backend lifecycle, native dialogs/menus,
// session restore, deeplinks, and the quit sequence.

// Point Electron's own userData at this tier's state root, replacing the
// per-productName default, so that dev, staging, and production installs stay
// fully isolated from each other (cookies, sessions, Local Storage). Assignment
// only -- nothing is created yet -- so it is safe to do before the migration
// below, and it must precede initSentry(): Sentry starts a Crashpad handler that
// resolves userData once, and would otherwise put crash dumps and the unsent
// event queue outside the tier directory, shared across every tier.
app.setPath('userData', paths.getStateDir());

// Point Electron's own log path at this tier's log root too: it is the one role
// that does not follow userData the way crashDumps and sessionData do, so
// without this it lands on a directory no layout documents. Unlike the
// assignment above, this one creates the directory -- only the log root, whose
// children the migration below moves one by one.
app.setAppLogsPath(paths.getLogDir());

// Move this tier's files off the legacy ~/.<MINDS_ROOT_NAME> root, once. Runs
// before logging and Sentry because both open files under the roots it moves.
// A failure ends the launch: a half-migrated tier has some files at the new
// roots and some at the old, and booting on top of that is worse than not
// booting. Neither of those two reporting channels exists yet, so the failure
// is written to the log root and the person is told in a native box, the only
// surface there is before a window exists.
const legacyDataDir = paths.getLegacyDataDir();
const platformRoots = paths.getPlatformRoots();
try {
  migrateLegacyDataDir({ legacyDir: legacyDataDir, roots: platformRoots });
} catch (err) {
  const isFailureRecorded = recordMigrationFailure({ roots: platformRoots, legacyDir: legacyDataDir, error: err });
  dialog.showErrorBox(
    `${PRODUCT_DISPLAY_NAME} couldn't finish moving its files`,
    `${PRODUCT_DISPLAY_NAME} is moving its files to a new folder and couldn't finish. ` +
      "Nothing was deleted -- whatever hasn't moved yet is still where it was. " +
      `Open ${PRODUCT_DISPLAY_NAME} again to finish the move. If this persists, report a bug.` +
      (isFailureRecorded ? ' See the log for details.' : ''),
  );
  app.exit(1);
  return;
}

// Tee console output into the tier's log root and record uncaught main-process
// failures BEFORE anything else runs.
initElectronLogging();

// CLEANUP: remove alongside the migration above (specs/minds-platform-canonical-dirs/spec.md, "Retiring the migration").
// Not fatal: only workspaces created before the move depend on the link.
try {
  ensureLegacyLatchkeyLink({ legacyDir: legacyDataDir, roots: platformRoots });
} catch (err) {
  console.error(`[migrate] could not keep the legacy latchkey directory resolving: ${err.stack || err}`);
}

// A Linux launch with a --no-sandbox the sandbox did not need (see
// linux-sandbox.js) is corrected here, before anything else starts.
const launchArgs = process.argv.slice(1);
// An agent starting the app for its API: the backend and the tray come up, no
// window does (specs/imbue-studio-agent-access/spec.md).
const isBackgroundStart = isBackgroundLaunch(launchArgs);
const profilePath = profilePathFromLaunch({ args: launchArgs, env: process.env });
const sandboxRelaunch = decideSandboxRelaunch({
  platform: process.platform,
  isPackaged: app.isPackaged,
  args: launchArgs,
  detectAvailability: () => detectSandboxAvailability(process.execPath),
});
if (sandboxRelaunch.action === 'relaunch') {
  console.log(`[sandbox] Relaunching without ${NO_SANDBOX_SWITCH}: ${sandboxRelaunch.reason}`);
  // Not app.relaunch: its relauncher helper would hand the replacement
  // no_new_privs, and with that flag no .deb update can ever run pkexec (see
  // linux-relaunch.js). The replacement waits for this process to exit.
  const replacement = startRelaunchAfterExit({
    pid: process.pid,
    executablePath: process.execPath,
    args: sandboxRelaunch.args,
  });
  // Exiting before the event loop has flushed electron.log's async stream
  // would lose the lines logged here, so the exit waits for the flush, and
  // the flush waits for the spawn's outcome ('spawn' or 'error', both
  // delivered on a later tick) so a failure is on disk too. The rest of this
  // module belongs to the relaunched process, not this one.
  replacement.once('spawn', () => {
    closeElectronLogging().then(() => app.exit(0));
  });
  replacement.once('error', (err) => {
    console.error(`[sandbox] Could not start the replacement process: ${err.message}`);
    closeElectronLogging().then(() => app.exit(1));
  });
  return;
}
if (launchArgs.includes(NO_SANDBOX_SWITCH)) {
  console.log(`[sandbox] Running without the Chromium sandbox: ${sandboxRelaunch.reason}`);
} else if (isSandboxRelaunched(launchArgs)) {
  console.log(`[sandbox] Running with the Chromium sandbox after relaunching without ${NO_SANDBOX_SWITCH}`);
}

// Open the rolling renderer-console tail beside it, so every window created
// below has somewhere to record what its page printed.
initConsoleCapture(paths.getLogDir());

// Initialize Sentry as early as possible. The SDK only sends when the user has
// enabled error reporting (read live per event) -- see electron/sentry.js.
initSentry({ getRendererName: rendererNameForWebContents });
// Crashpad annotations recording what the main process was doing, copied into
// a native-crash minidump (see electron/crash-annotations.js). Only valid once
// initSentry has started Crashpad.
const crashAnnotations = createCrashAnnotator(isNativeCrashReportingEnabled() ? crashReporter : null);
// How often the memory annotation is refreshed: often enough that the dump's
// reading is at most a minute old, rare enough to cost nothing.
const MEMORY_ANNOTATION_INTERVAL_MS = 60 * 1000;

// Expose Chromium's DevTools protocol (CDP) when MINDS_REMOTE_DEBUGGING_PORT is
// set, for driving the real client with Playwright/CDP during development.
if (process.env.MINDS_REMOTE_DEBUGGING_PORT) {
  app.commandLine.appendSwitch('remote-debugging-port', process.env.MINDS_REMOTE_DEBUGGING_PORT);
}

// Keeps WebRTC from starting Chromium's mDNS responder, which joins the
// multicast group that macOS gates behind its local network prompt.
app.commandLine.appendSwitch('disable-features', 'WebRtcHideLocalIpsWithMdns');

// Surface the git SHA the build was cut from in the standard macOS About panel.
if (app.isPackaged) {
  try {
    const { gitSha } = JSON.parse(fs.readFileSync(path.join(__dirname, 'build-info.json'), 'utf8'));
    const pkg = require('../package.json');
    const shortSha = gitSha.slice(0, 8);
    app.setAboutPanelOptions({
      applicationName: PRODUCT_DISPLAY_NAME,
      applicationVersion: pkg.version,
      version: pkg.tdBuildId ? `${pkg.tdBuildId} · ${shortSha}` : shortSha,
    });
  } catch (err) {
    console.warn(`[about-panel] Could not load build-info.json: ${err.message}`);
  }
}

const isMac = process.platform === 'darwin';
// Resolved once, before any window: a bad setting fails the launch outright.
const windowControls = resolveWindowControls(process.platform, process.env, os.release());

// A popout follows the cursor on a timer (Electron cannot hand a live drag
// to a new native window): once per frame is smooth enough and cheap.
const POPOUT_FOLLOW_INTERVAL_MS = 16;
// How long a popout whose window is returning to the desktop (an OS close)
// waits for the desktop to take the window back before it goes anyway.
const POPOUT_REATTACH_TIMEOUT_MS = 2000;
// Window ids as the workspace shell mints them; mirrors the embed contract's
// WINDOW_ID_PATTERN (never trust the renderer).
const WINDOW_ID_PATTERN = /^win-[a-f0-9]{1,64}$/i;
// The shell's own bound on a window title, applied wherever a popout's title
// enters from the renderer.
const POPOUT_TITLE_MAX_LENGTH = 256;

// Local crash strip shown when a window's renderer process dies.
const CHROME_CRASHED_PAGE_FILE = path.join(__dirname, 'chrome-crashed.html');

// Retry budget for failed top-level loads: the dominant failure mode is
// transient (ERR_NETWORK_CHANGED from a docker/lima teardown flapping an
// interface mid-navigation), so a short escalating pause recovers invisibly.
const CHROME_LOAD_MAX_RETRIES = 2;
const CHROME_LOAD_RETRY_DELAY_MS = 500;

const bundles = new Set();
const mruWindows = []; // most recently focused first
let appMenuInstalled = false;

let backendBaseUrl = null;
let mngrForwardBaseUrl = null;
// Every partition's workspace requests that failed without an answer, into electron.log.
const recordWorkspaceRequestFailure = createWorkspaceRequestFailureRecorder({ write: (line) => console.warn(line) });

// Per-account session partitions (specs/shared-with-me, S10): every window
// runs in its account's partition, prepared once with the permission policy,
// the forward proxy's CA, the forward session cookie, and the shared-workspace
// frame policy (S11): the `frame-ancestors` directive is dropped from the
// responses of a shared workspace's origins and from the accounts origin's
// pages shown in the window's workspace frame (the redeem page the page
// navigates it to, and the broker's steps), and the frame document's status
// is relayed to the window as the tile's verdict, or as the redeem's refusal.
const preparedSessionsByPartition = new Map();
// Per partition, the cookie writes its preparation started: a window's first
// page waits for them, or its request could go out before the backend session
// cookie is in the jar and land on /login.
const partitionReadyByName = new Map();
let forwardProxyCaPath = null;
let forwardPreauthCookie = null;
// The value the running backend accepts as this app's session cookie, set in
// every cookie store: each partition (the pages run there) and the default
// session (main's own net.request calls).
let backendPreauthCookie = null;
// The shared workspace domains every account's rows name, as the relayed
// ``workspaces`` frames last said (account id -> domains), and their union.
const sharedDomainsByAccount = new Map();
let sharedDomains = new Set();
// The row keys of every account's shared rows (account id -> keys) and their
// union: someone else's workspace, which this device may show but never pull
// out into a window of its own (specs/shared-with-me, S12).
const sharedRowKeysByAccount = new Map();
let sharedRowKeys = new Set();
// Each account's shared rows as the microphone gate reads them (account id ->
// rows): the gate asks about a frame on the share domain of the shared
// workspace its window shows, looked up among the rows of that window's
// account. All of them together answer a check Electron attributes to no window.
const sharedWorkspacesByAccount = new Map();
let sharedWorkspaces = [];
// The tier's accounts origin, where a shared workspace's frame signs in
// through the redeem page and the broker: told by the backend's
// mngr_forward_started event.
let accountsOrigin = null;

// The union of the Sets a Map holds (the per-account shared sets, across accounts).
function unionOfSets(setsByKey) {
  const union = new Set();
  for (const values of setsByKey.values()) {
    for (const value of values) union.add(value);
  }
  return union;
}

function recomputeSharedDomains() {
  sharedDomains = unionOfSets(sharedDomainsByAccount);
}

function recomputeSharedRowKeys() {
  sharedRowKeys = unionOfSets(sharedRowKeysByAccount);
}

function recomputeSharedWorkspaces() {
  sharedWorkspaces = [...sharedWorkspacesByAccount.values()].flat();
}

/** Whether a workspace id (either coordinate, or the `shared-` alias) names a row shared with an account here. */
function isSharedRowWorkspaceId(workspaceId) {
  if (typeof workspaceId !== 'string') return false;
  const key = workspaceRowKeyOfRouteId(workspaceId);
  return sharedRowKeys.has(key) || sharedRowKeys.has(toAgentScopedWorkspaceId(key));
}

// The host of a URL, '' for one that does not parse.
function hostnameOf(url) {
  try {
    return new URL(url).hostname;
  } catch {
    return '';
  }
}

function isSharedWorkspaceUrl(url) {
  return isHostUnderSharedDomain(hostnameOf(url), sharedDomains);
}

// Whether a URL is on the accounts origin: where a shared workspace's frame
// redeems its sign-in, and where the broker may send it. Those pages carry
// the connector's `frame-ancestors`, which admits the hosted chrome but not
// the desktop's page, so the frame policy drops it from them as well.
function isAccountsOriginUrl(url) {
  if (accountsOrigin === null) return false;
  try {
    return new URL(url).origin === accountsOrigin;
  } catch {
    return false;
  }
}

function sendToBundle(bundle, channel, payload) {
  if (!bundle || bundle.window.isDestroyed() || bundle.window.webContents.isDestroyed()) return;
  try {
    bundle.window.webContents.send(channel, payload);
  } catch (err) {
    console.warn(`[shared-with-me] could not send ${channel} to a window:`, err && err.message);
  }
}

// The permission policy of one session: openExternal goes through the link
// router's ask-first opener, a client permission (the microphone) is decided
// per workspace by clientPermissionGate, and everything else is decided by the
// immersive policy (lock permissions only for the chrome's own top-level page).
function installPermissionHandlersOn(ses) {
  const decide = (contents, permission) =>
    decidePermissionRequest({
      permission,
      topLevelOrigin: originOf(contents && !contents.isDestroyed() ? contents.getURL() : null),
      chromeOrigin: originOf(backendBaseUrl),
    });
  ses.setPermissionRequestHandler((contents, permission, callback, details) => {
    const isAllowed = decide(contents, permission);
    const clientPermission = isAllowed ? clientPermissionNameOf(permission, details) : null;
    if (clientPermission === null) callback(isAllowed);
    else clientPermissionGate.request(contents, clientPermission, details && details.requestingUrl, callback);
    if (permission === OPEN_EXTERNAL_PERMISSION) linkRouter.openExternalRequested(contents, details);
  });
  ses.setPermissionCheckHandler((contents, permission, _requestingOrigin, details) => {
    if (!decide(contents, permission)) return false;
    const clientPermission = clientPermissionNameOf(permission, details);
    if (clientPermission === null) return true;
    return clientPermissionGate.check(contents || null, clientPermission, details && details.requestingUrl);
  });
}

// The port the forward proxy listens on this launch, null until it has reported it.
function currentForwardPort() {
  return mngrForwardBaseUrl ? Number(new URL(mngrForwardBaseUrl).port) : null;
}

// Electron keeps one listener per webRequest event and session, so every use of one is installed here.
function installWebRequestHandlersOn(ses) {
  const filter = { urls: ['https://*/*'] };
  ses.webRequest.onHeadersReceived(filter, (details, callback) => {
    const policy = sharedFramePolicyFor(details, { sharedDomains, accountsOrigin });
    if (!policy.isRewritten) {
      callback({});
      return;
    }
    relaySharedFrameVerdict(details, policy.verdict);
    relaySharedFrameRedeemRefusal(ses, details, redeemFrameRefusal(details, accountsOrigin));
    const rewritten = headersWithoutFrameAncestors(details.responseHeaders);
    callback(rewritten === null ? {} : { responseHeaders: rewritten });
  });
  ses.webRequest.onErrorOccurred(filter, (details) => {
    recordWorkspaceRequestFailure(details, currentForwardPort());
    if (!isSharedWorkspaceUrl(details.url)) return;
    relaySharedFrameVerdict(details, sharedFrameVerdictOfLoadFailure(details));
  });
}

// Report what a shared frame's document answered to the window the request came from.
function relaySharedFrameVerdict(details, verdict) {
  if (verdict === null) return;
  const hostname = hostnameOf(details.url);
  sendToBundle(bundleOfWebContentsId(details.webContentsId), 'shared-frame-verdict', { hostname, verdict });
}

// Report how the redeem page refused the window's frame (specs/shared-with-me,
// 4.8). A 409 means the partition holds another account's session: it is
// signed out of the accounts origin and of every share gateway it visited
// first, so the page's next open redeems into a clean partition.
function relaySharedFrameRedeemRefusal(ses, details, refusal) {
  if (refusal === null) return;
  const bundle = bundleOfWebContentsId(details.webContentsId);
  const report = () => sendToBundle(bundle, 'shared-frame-redeem-refused', { refusal });
  if (refusal !== 'session_mismatch') {
    report();
    return;
  }
  signPartitionOutOfSharedOrigins(ses).then(report, (err) => {
    console.warn('[shared-with-me] could not sign the partition out after a session mismatch:', err);
    report();
  });
}

function applyForwardProxyTrustTo(ses) {
  if (!forwardProxyCaPath) return;
  try {
    ses.setCertificateVerifyProc(createCertificateVerifyProc(loadForwardProxyCa(forwardProxyCaPath)));
  } catch (err) {
    // Without the CA every workspace origin fails TLS, which the first
    // navigation reports; nothing here can stand in for it.
    console.warn('[startup] Failed to read the forward proxy CA at', forwardProxyCaPath, err);
  }
}

async function applyForwardSessionCookieTo(ses) {
  if (!mngrForwardBaseUrl || !forwardPreauthCookie) return;
  // The workspace iframe is cross-site to the chrome page, so the pre-set
  // cookie must be SameSite=None (Electron: 'no_restriction') + Secure to be
  // sent from inside it -- matching the attributes the plugin itself sets.
  try {
    await ses.cookies.set({
      url: mngrForwardBaseUrl,
      name: 'mngr_forward_session',
      value: forwardPreauthCookie,
      httpOnly: true,
      sameSite: 'no_restriction',
      path: '/',
      secure: true,
    });
  } catch (err) {
    console.warn('[startup] Failed to set mngr_forward_session cookie:', err);
  }
}

async function applyBackendSessionCookieTo(ses) {
  const cookie = backendSessionCookieFor(backendPreauthCookie, backendBaseUrl);
  if (!cookie) return;
  try {
    await ses.cookies.set(cookie);
  } catch (err) {
    console.warn(`[startup] Failed to set the ${BACKEND_SESSION_COOKIE_NAME} cookie in a cookie store:`, err);
  }
}

// Every backend run mints its own preauth value, so each start sets it in
// every cookie store that exists; a partition prepared later picks it up in
// preparePartition.
async function presetBackendSessionCookie(preauthCookie) {
  backendPreauthCookie = preauthCookie;
  for (const ses of [session.defaultSession, ...preparedSessionsByPartition.values()]) {
    await applyBackendSessionCookieTo(ses);
  }
}

/** The session of `partition`, prepared on first use; the same object afterwards. */
function preparePartition(partition) {
  const prepared = preparedSessionsByPartition.get(partition);
  if (prepared) return prepared;
  const ses = session.fromPartition(partition);
  preparedSessionsByPartition.set(partition, ses);
  installPermissionHandlersOn(ses);
  installWebRequestHandlersOn(ses);
  applyForwardProxyTrustTo(ses);
  partitionReadyByName.set(
    partition,
    Promise.all([applyForwardSessionCookieTo(ses), applyBackendSessionCookieTo(ses)]).then(() => undefined),
  );
  return ses;
}

// Load a window's first page once its partition's cookies are in place (at
// once for a partition prepared earlier); a window gone meanwhile is left alone.
function loadWhenPartitionReady(bundle, url) {
  bundle.partitionReady
    .then(() => {
      if (bundle.window.isDestroyed() || bundle.window.webContents.isDestroyed()) return undefined;
      return bundle.window.webContents.loadURL(url);
    })
    .catch(() => {});
}

/** The account the focused window shows, else the device's. */
function focusedAccountId() {
  const focused = getMostRecentWindow();
  return (focused && focused.accountId) || DEVICE_ACCOUNT_ID;
}

/** The account a window opening on `url` is for: what the URL says, else the focused window's. */
function accountIdForNewWindow(url) {
  return accountIdForWindowUrl(url, workspaceAccountIdOf) || focusedAccountId();
}

/** The account of the window the last session launched on, from its saved URL; the device's when none. */
function savedLaunchAccountId() {
  const first = launchWindowEntry(loadSessionState().windows);
  if (!first || typeof first.url !== 'string') return DEVICE_ACCOUNT_ID;
  try {
    const absolute = new URL(first.url, 'http://127.0.0.1').toString();
    return accountIdForWindowUrl(absolute, workspaceAccountIdOf) || DEVICE_ACCOUNT_ID;
  } catch {
    return DEVICE_ACCOUNT_ID;
  }
}
// Each account's rows, as the last ``workspaces`` shell event about that
// account said: account id -> [{id, name, account, accountUserId}]. Every
// window's frame is scoped to its own account, so one frame replaces one
// account's rows, never the install's (see ./workspace-lists).
let workspaceRowsByAccount = new Map();
// Agent ids ever seen in a relayed ``workspaces`` shell event's
// ``destroying_agent_ids`` payload: a workspace disappearing from the list is
// only treated as destroyed (windows detached) when it was seen destroying
// first.
const everSeenDestroying = new Set();
// Latest per-agent system-interface health as relayed by the renderers'
// ``health`` shell events.
const systemInterfaceStatusByAgent = new Map();
let isShuttingDown = false;
let initialBundle = null;
// An 'activate' that arrived before 'ready', awaiting replay by onReady (see the
// 'activate' handler).
let isActivateDeferredUntilReady = false;
let hasCompletedInitialStart = false;
// The app's FIRST-window route (session restore / start flow / consent) has not
// landed on a window yet: either it is still being computed, or the window it
// was for was closed mid-startup. Set once per launch and cleared by
// applyStartupRouting, which IS that landing.
let isStartupRoutingPending = false;
// The launch's own computation of that route, while it is still running.
// startBackendWithRetry lands its result on the most recent window -- including
// one opened while it runs -- so such a window must not compute a route for
// itself as well (see openStartupRoutedWindow).
let isStartupRoutingBeingComputed = false;
// A deeplink URL that arrived before the app could act on it.
let pendingDeeplinkUrl = null;
let canApplyDeeplinks = false;

// Dedupe for renderer-relayed one-shot events: every window's WS receives the
// same broadcast and every window relays it, so main keeps a tiny recent-key
// set and acts once per payload.
const recentShellEventKeys = new Map(); // key -> timestamp
const SHELL_EVENT_DEDUPE_WINDOW_MS = 3000;

function getSessionStatePath() {
  return path.join(paths.getStateDir(), 'window-state.json');
}

function toAbsoluteUrl(url) {
  if (!url) return url;
  if (url.startsWith('/') && backendBaseUrl) return backendBaseUrl + url;
  return url;
}

// Coordinate aliases from the relayed ``workspaces`` shell events: content
// URLs are HOST-keyed while Imbue Studio records and channel events stay
// AGENT-keyed.
const workspaceHostIdByAgentId = new Map();
const workspaceAgentIdByHostId = new Map();
function sameWorkspaceId(a, b) {
  if (!a || !b) return false;
  // A pasted share link's row is routed (and recorded) under its `shared-`
  // alias but listed under its bare key.
  const keyA = workspaceRowKeyOfRouteId(a);
  const keyB = workspaceRowKeyOfRouteId(b);
  if (keyA === keyB) return true;
  return workspaceHostIdByAgentId.get(keyA) === keyB || workspaceAgentIdByHostId.get(keyA) === keyB;
}

function toAgentScopedWorkspaceId(workspaceId) {
  if (!workspaceId) return workspaceId;
  return workspaceAgentIdByHostId.get(workspaceId) || workspaceId;
}

function toHostScopedWorkspaceId(workspaceId) {
  if (!workspaceId) return workspaceId;
  return workspaceHostIdByAgentId.get(workspaceId) || workspaceId;
}

function updateWorkspaceAliasMaps(workspaces) {
  for (const w of workspaces) {
    if (w && w.id && w.host_id) {
      workspaceHostIdByAgentId.set(String(w.id), String(w.host_id));
      workspaceAgentIdByHostId.set(String(w.host_id), String(w.id));
    }
  }
}

// The account a workspace belongs to, as the relayed ``workspaces`` shell event
// last said; null for one associated with none, or one the list does not know.
function workspaceAccountIdOf(workspaceId) {
  const entry = findWorkspaceRow(workspaceRowsByAccount, workspaceId, sameWorkspaceId);
  return entry && entry.accountUserId ? entry.accountUserId : null;
}

// The home page a new window opens on: the focused window's account's home.
function newWindowHomePath() {
  const focused = getMostRecentWindow();
  return accountHomePath(focused ? focused.accountId : null);
}

// The SPA URL that opens a window displaying ``workspaceId``. The host-scoped
// coordinate rides through when no agent alias is known yet (cold-start
// restore of a workspace the last-good topology keeps restorable but
// discovery has not re-confirmed) -- the SPA's workspace route accepts either
// coordinate and resolves once its snapshot lands.
function wrapperUrlForWorkspace(workspaceId) {
  if (!workspaceId || !backendBaseUrl) return null;
  const agentScoped = toAgentScopedWorkspaceId(workspaceId);
  if (!SPA_WORKSPACE_ID_RE.test(agentScoped)) return backendBaseUrl + '/';
  return backendBaseUrl + '/workspace/' + encodeURIComponent(agentScoped);
}

// The SPA URL that shows one pulled-out window of ``workspaceId`` in a popout
// window (the pull-out-window spec). Like wrapperUrlForWorkspace, the
// host-scoped coordinate rides through when no agent alias is known yet.
// ``isReopened`` marks a popout the app opens again rather than for a
// tear-out or the window menu just now (see popoutRoutePath).
function popoutUrlFor(workspaceId, windowId, { isReopened }) {
  if (!workspaceId || !windowId || !backendBaseUrl) return null;
  const agentScoped = toAgentScopedWorkspaceId(workspaceId);
  if (!/^(?:agent|host)-[a-f0-9]+$/i.test(agentScoped)) return null;
  if (!WINDOW_ID_PATTERN.test(windowId)) return null;
  return backendBaseUrl + popoutRoutePath(agentScoped, windowId, { isReopened });
}

function isPopoutBundle(bundle) {
  return bundle.kind === 'popout';
}

// The live popout showing ``windowId`` of ``workspaceId``, or null.
function findPopoutBundle(workspaceId, windowId) {
  for (const b of bundles) {
    if (b.window.isDestroyed() || !isPopoutBundle(b)) continue;
    if (b.popout.windowId === windowId && sameWorkspaceId(b.popout.workspaceId, workspaceId)) return b;
  }
  return null;
}

// The workspace a window holds: the one it shows, or the one an app overlay
// on it floats over.
function heldWorkspaceIdOf(bundle) {
  return bundle.currentWorkspaceId || bundle.overlayOverWorkspaceId;
}

// Windows currently holding ``workspaceId``: its one main window (see
// window-policy.js) and any of its pulled-out windows.
function findBundlesForWorkspace(workspaceId) {
  const found = [];
  if (!workspaceId) return found;
  for (const b of bundles) {
    if (!b.window.isDestroyed() && sameWorkspaceId(heldWorkspaceIdOf(b), workspaceId)) found.push(b);
  }
  return found;
}

// ``bundle`` landed on a workspace ``holder`` already holds: raise the holder
// with what the landing was for, and send ``bundle`` back where it came from.
function yieldDuplicateWorkspaceLanding(bundle, holder, route, isArrivedByGoingBack) {
  const history = bundle.window.webContents.navigationHistory;
  const { isRouteHandedOver, retreat } = resolveDuplicateWorkspaceLanding({
    route,
    isArrivedByGoingBack,
    canGoBack: history.canGoBack(),
    canGoForward: history.canGoForward(),
  });
  console.log(`[nav] ${route} is held by another window; raising it and sending this one ${retreat}`);
  focusBundle(holder);
  if (isRouteHandedOver) navigateBundle(holder, route);
  if (retreat === 'back') history.goBack();
  else if (retreat === 'forward') history.goForward();
  else if (backendBaseUrl) navigateBundle(bundle, backendBaseUrl + '/');
}

// The main window currently showing ``workspaceId``, or null. It scans
// ``mruWindows`` (most-recently-focused order) so a transient second main
// window -- one caught mid-claim -- resolves to the one the user last used.
// Popouts are excluded: a gesture that navigates "the window showing this
// workspace" must never land on a popout, which shows exactly one pulled-out
// window and nothing else. ``excludedBundle``, when given, is never the answer.
function mostRecentBundleForWorkspace(workspaceId, excludedBundle = null) {
  if (!workspaceId) return null;
  for (const b of mruWindows) {
    if (b === excludedBundle || b.window.isDestroyed() || !isNavigationTarget(b.kind)) continue;
    if (sameWorkspaceId(heldWorkspaceIdOf(b), workspaceId)) return b;
  }
  return null;
}

// The bundle whose window's webContents has the id (a frame's request carries
// its window's), or null for a webContents no bundle owns.
function bundleOfWebContentsId(webContentsId) {
  for (const b of bundles) {
    if (b.window.isDestroyed()) continue;
    if (!b.window.webContents.isDestroyed() && b.window.webContents.id === webContentsId) return b;
  }
  return null;
}

function getBundleFromEvent(event) {
  if (!event || !event.sender) return null;
  return bundleOfWebContentsId(event.sender.id);
}

// Label renderer-death Sentry events. With one webContents per window the only
// distinction left is which window's renderer died.
function rendererNameForWebContents(contents) {
  if (!contents) return undefined;
  return bundleOfWebContentsId(contents.id) ? 'chrome' : undefined;
}

// After the machine wakes from sleep, a renderer can survive but stop
// painting; webContents.invalidate() schedules a full repaint without a
// reload (see the old multi-view incarnation for the full war story).
function repaintAllWindowsAfterWake(trigger) {
  let repainted = 0;
  for (const b of bundles) {
    if (b.window.isDestroyed() || b.window.webContents.isDestroyed()) continue;
    b.window.webContents.invalidate();
    repainted += 1;
  }
  console.log(`[wake-repaint] ${trigger}: forced repaint of ${repainted} window(s)`);
}

// The last lock state relayed, so a page that loads while the screen is
// locked starts out knowing it.
let isScreenLocked = false;

function relayScreenLockToAllWindows(isLocked) {
  isScreenLocked = isLocked;
  for (const b of bundles) {
    if (b.window.isDestroyed() || b.window.webContents.isDestroyed()) continue;
    b.window.webContents.send('screen-lock-changed', isLocked);
  }
}

// Popouts are excluded unless asked for, as in mostRecentBundleForWorkspace;
// only "is anything open at all" and "bring the app forward" count one.
function getMostRecentWindow({ includePopouts = false } = {}) {
  for (const b of mruWindows) {
    if (b.window.isDestroyed()) continue;
    if (includePopouts || isNavigationTarget(b.kind)) return b;
  }
  for (const b of bundles) {
    if (b.window.isDestroyed()) continue;
    if (includePopouts || isNavigationTarget(b.kind)) return b;
  }
  return null;
}

function focusBundle(bundle) {
  if (!bundle || bundle.window.isDestroyed()) return;
  if (bundle.window.isMinimized()) bundle.window.restore();
  if (!bundle.window.isVisible()) bundle.window.show();
  bundle.window.focus();
}

// focusBundle alone only focuses among the app's OWN windows -- on macOS it
// does not reliably activate the app over whichever other app currently has
// focus. Stealing focus first (mac only; the concept doesn't exist on other
// platforms, where a window-level focus is already enough) covers both the
// renderer-triggered 'bring-app-to-front' IPC and a notification click: both
// are the reader acting from OUTSIDE the app, so bringing "a" window to
// front is not enough if the app itself never comes forward.
function stealFocusAndFocusBundle(bundle) {
  if (!bundle || bundle.window.isDestroyed()) return;
  if (isMac) app.focus({ steal: true });
  focusBundle(bundle);
}

// A notification click needs the same treatment as bring-app-to-front (see
// stealFocusAndFocusBundle) -- the reader clicked from outside the app.
function focusBundleFromNotificationClick(bundle) {
  stealFocusAndFocusBundle(bundle);
}

function computeTitleFor(bundle) {
  const agentId = bundle.currentWorkspaceId;
  if (agentId) {
    const ws = findWorkspaceRow(workspaceRowsByAccount, agentId, sameWorkspaceId);
    const name = ws ? (ws.name || ws.id) : null;
    if (isPopoutBundle(bundle)) {
      const windowTitle = bundle.popout.title;
      const parts = [windowTitle, name, PRODUCT_DISPLAY_NAME].filter((part) => Boolean(part));
      return parts.join(' — ');
    }
    return name ? `${name} — ${PRODUCT_DISPLAY_NAME}` : PRODUCT_DISPLAY_NAME;
  }
  return PRODUCT_DISPLAY_NAME;
}

// The display zoom preference (Settings > Display), applied to every window.
// Read from disk once and kept here for the app's life; `set-display-zoom` is
// the only writer. Chromium keys zoom by origin and each window moves between
// the file:// loading document and the backend origin, so the factor is
// re-applied on every main-frame navigation rather than set once.
let displayZoomPercent = null;

function currentDisplayZoomPercent() {
  if (displayZoomPercent === null) {
    const read = displayZoom.readZoomPercent(paths.getStateDir());
    if (read.reason !== null) {
      console.warn(`[display-zoom] falling back to ${read.percent}%: stored preference ${read.reason}`);
    }
    displayZoomPercent = read.percent;
  }
  return displayZoomPercent;
}

function applyDisplayZoomTo(webContents) {
  if (!webContents || webContents.isDestroyed()) return;
  try {
    webContents.setZoomFactor(displayZoom.zoomFactorForPercent(currentDisplayZoomPercent()));
  } catch (err) {
    console.warn('[display-zoom] could not apply the zoom factor:', err && err.message);
  }
}

function applyDisplayZoomToAllWindows() {
  for (const bundle of bundles) {
    if (!bundle.window.isDestroyed()) applyDisplayZoomTo(bundle.window.webContents);
  }
}

// The workspace switcher's shortcut (Settings > Studio > Keyboard shortcuts).
// Read from disk once and kept here for the app's life, wrapped so that a
// binding turned off (a null chord) still counts as read;
// `set-workspace-switcher-shortcut` is the only writer.
let workspaceSwitcherBinding = null;

function currentWorkspaceSwitcherChord() {
  if (workspaceSwitcherBinding === null) {
    const read = keyboardShortcuts.readWorkspaceSwitcherChord(paths.getStateDir(), process.platform);
    if (read.reason !== null) {
      console.warn(`[keyboard-shortcuts] falling back to the default workspace switcher shortcut: stored preference ${read.reason}`);
    }
    workspaceSwitcherBinding = { chord: read.chord };
  }
  return workspaceSwitcherBinding.chord;
}

function broadcastKeyboardShortcuts(shortcuts) {
  for (const bundle of bundles) {
    if (!bundle.window.isDestroyed() && !bundle.window.webContents.isDestroyed()) {
      bundle.window.webContents.send('keyboard-shortcuts-changed', shortcuts);
    }
  }
}

function updateOsTitle(bundle) {
  if (!bundle || bundle.window.isDestroyed()) return;
  bundle.window.setTitle(computeTitleFor(bundle));
}

function updateAllOsTitles() {
  for (const b of bundles) updateOsTitle(b);
}

// Tear down every live window currently open to ``agentId`` (the workspace was
// destroyed or stopped). Never leaves the app without a main window: when no
// main window showing something ELSE would survive, the affected main windows
// are all navigated home instead of closed (closing them would commit an app
// shutdown, or leave only popouts, which can show nothing else).
function detachWindowsForWorkspace(workspaceId) {
  if (!workspaceId) return;
  const affected = findBundlesForWorkspace(workspaceId);
  if (affected.length === 0) return;
  const isLiveMainBundle = (b) => !b.window.isDestroyed() && !isPopoutBundle(b);
  const liveMainCount = [...bundles].filter(isLiveMainBundle).length;
  const affectedMainCount = affected.filter(isLiveMainBundle).length;
  for (const b of affected) {
    if (isPopoutBundle(b)) {
      // The workspace is going: nothing to return the window to, so the
      // popout closes without asking its page to reattach. Its placement
      // keeps the window pulled out; the ghost's "Bring back" works when the
      // workspace returns.
      settlePopout(b);
      b.window.close();
    } else if (liveMainCount - affectedMainCount >= 1) {
      b.window.close();
    } else if (backendBaseUrl) {
      navigateBundle(b, backendBaseUrl + '/');
    }
  }
}

// The SPA owns in-app navigation; main only drives windows for its own flows
// (startup routing, session restore, deeplinks, notifications, detaches
// triggered by relayed shell events). A live SPA page gets a 'shell-navigate'
// IPC (which lands in the SPA's navigateExternalUrl -- route change or
// workspace-iframe entry); a window not on a backend page gets a full load of
// the right document.
function isOnBackendPage(bundle) {
  if (!backendBaseUrl || bundle.window.isDestroyed() || bundle.window.webContents.isDestroyed()) return false;
  try {
    return new URL(bundle.window.webContents.getURL()).origin === new URL(backendBaseUrl).origin;
  } catch {
    return false;
  }
}

function navigateBundle(bundle, url) {
  if (!bundle || bundle.window.isDestroyed() || !url) return;
  const absolute = toAbsoluteUrl(url);
  const workspaceId = parseWorkspaceId(absolute);
  if (isOnBackendPage(bundle) && !bundle.window.webContents.isLoading()) {
    // The page's navigateContent handles both local paths and workspace entry.
    const target = workspaceId ? '/goto/' + toHostScopedWorkspaceId(workspaceId) + '/' : absolute;
    try {
      bundle.window.webContents.send('shell-navigate', target);
      return;
    } catch { /* fall through to a full load */ }
  }
  const loadTarget = workspaceId ? wrapperUrlForWorkspace(workspaceId) : absolute;
  if (loadTarget) bundle.window.webContents.loadURL(loadTarget).catch(() => {});
}

function buildBundleWindowOptions(kind, bounds, partition) {
  const windowOptions = {
    width: 1200,
    height: 800,
    minWidth: 800,
    minHeight: 600,
    title: PRODUCT_DISPLAY_NAME,
    show: false,
    autoHideMenuBar: true,
    backgroundColor: '#ffffff',
    acceptFirstMouse: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      // The window's account's session partition (specs/shared-with-me, S10).
      partition,
      // Runs the preload in the window's frames too, so the workspace shell's
      // frame gets its client id from main before it boots; the preload gives
      // a frame nothing else (preload.js).
      nodeIntegrationInSubFrames: true,
      // The preload cannot see main's environment, so the window controls the
      // bar should draw travel to it as a switch.
      additionalArguments: [windowControlsSwitch(windowControls)],
    },
  };
  if (kind === 'popout') {
    // A popout opens at the size the workspace drew the window; its own bar
    // (drawn by the SPA) is the drag handle.
    windowOptions.minWidth = POPOUT_MIN_WIDTH;
    windowOptions.minHeight = POPOUT_MIN_HEIGHT;
    if (bounds) {
      windowOptions.x = bounds.x;
      windowOptions.y = bounds.y;
      windowOptions.width = bounds.width;
      windowOptions.height = bounds.height;
    }
    // The workspace drew the page at that size; a native frame goes around it.
    if (windowControls === NATIVE_FRAME) windowOptions.useContentSize = true;
  }
  // The SPA draws every window's bar. On macOS it sits under the native
  // traffic lights (the bar leaves room for them); under WSL it sits below the
  // native frame's title bar (window-controls.js says why); elsewhere the
  // window is frameless and the bar carries the controls itself (its own
  // buttons, or traffic lights it draws when MINDS_WINDOW_CONTROLS asks for
  // them).
  if (isMac) {
    windowOptions.titleBarStyle = 'hiddenInset';
    windowOptions.trafficLightPosition = { x: 12, y: (TITLEBAR_HEIGHT - 16) / 2 };
  } else if (windowControls !== NATIVE_FRAME) {
    windowOptions.frame = false;
  }
  return windowOptions;
}

// ``kind`` is 'main' (the app's ordinary window: the SPA's hub pages and the
// workspace surface) or 'popout' (one pulled-out workspace window, see the
// pull-out-window spec); a popout names its workspace and window up front.
function createBundle({ kind = 'main', popout = null, bounds = null, accountId = null } = {}) {
  // The dock icon comes back before the window, so the window opens into a
  // regular, activatable app rather than an agent-style one with no dock entry.
  syncDockIcon({ isWindowAboutToOpen: true });
  // The partition is fixed at creation: a window that later moves to another
  // account keeps it, and a shared workspace it opens then signs the partition
  // in as that account through the redeem its frame is navigated to.
  const partition = partitionNameForAccount(accountId || DEVICE_ACCOUNT_ID);
  preparePartition(partition);
  const win = new BrowserWindow(buildBundleWindowOptions(kind, bounds, partition));

  const bundle = {
    window: win,
    kind,
    partition,
    partitionReady: partitionReadyByName.get(partition) || Promise.resolve(),
    // For a popout: the workspace and window it shows, the follow loop while
    // the cursor drags it, whether its page has settled the window (so an OS
    // close needs no reattach handshake), and the window's title for the OS
    // title.
    popout:
      popout === null
        ? null
        : {
            workspaceId: popout.workspaceId,
            windowId: popout.windowId,
            title: (popout.title || '').slice(0, POPOUT_TITLE_MAX_LENGTH),
            followTimer: null,
            followGrab: null,
            isReattachSettled: false,
            reattachTimer: null,
          },
    // For a main window: the workspace title-bar drag main is watching, if
    // any (see startDragWatch).
    dragWatch: null,
    // Whether the page's workspace frame is in immersive mode (the Screen
    // integration spec, section 5): menu shortcuts are off and the
    // before-input-event relays are silenced while it is.
    isImmersive: false,
    // The chord capture the page's shortcut recorder asked for, if any: while
    // one is pending every key-down in this window is its, and none is relayed.
    shortcutCapture: keyboardShortcuts.createShortcutCapture(),
    // The URL this window's content is "at" for session persistence and
    // titles: the displayed workspace's /goto path, or the local page path.
    currentContentUrl: null,
    currentWorkspaceId: null,
    overlayOverWorkspaceId: null,
    // The account this window shows (a user id, or 'local' for the device),
    // read off each committed URL: a hub window is saved under it, and a new
    // window opens on the focused window's. Null until the first navigation.
    accountId: null,
    // The account whose workspaces this window's page last listed, which no
    // navigation moves: `accountId` follows a workspace to whichever account's
    // list names it first, and another account here may own a workspace that
    // is shared with this one. Null until the page relays a list.
    listedAccountId: null,
    // The window's place in its history at its last committed navigation,
    // which tells a step back from a step forward.
    historyIndex: null,
    preErrorUrl: null,
    isErrorState: false,
    isLoadingState: true,
    isQuittingState: false,
    isChromeCrashed: false,
    chromeLoadRetryCount: 0,
    chromeLoadRetryPendingUrl: null,
    chromeLoadFailedUrl: null,
    pendingNotificationEntries: [],
    showInactiveOnFirstShow: false,
    _maximizedByUs: false,
    _boundsBeforeMaximize: null,
    // Resolves once this window's loading document reports its intro over
    // (played, skipped, or never shown). Only the startup window can play it;
    // every other window starts already resolved.
    introFinished: Promise.resolve(),
    resolveIntroFinished: () => {},
    // Settles once the shell.html this window opened on has loaded or failed
    // to; a window opened on anything else starts settled. The first-window
    // route (applyStartupRouting) lands only after it: a navigation that
    // overtakes a fresh window's first one can hide the window from a
    // DevTools-protocol client such as Playwright.
    loadingDocumentLoaded: Promise.resolve(),
  };
  bundles.add(bundle);
  mruWindows.unshift(bundle);

  wireBundleWindowEvents(bundle);
  wireBundleNavigationEvents(bundle);
  registerShortcutsFor(bundle, win.webContents);
  registerContextMenuFor(win, win.webContents, {
    Menu,
    clipboard,
    createMenuSymbol: (name) => nativeImage.createMenuSymbol(name),
    platform: process.platform,
    showsInspectElement: !app.isPackaged,
  });
  wireBundleShowLogic(bundle);

  win.webContents.on('did-finish-load', () => {
    updateOsTitle(bundle);
    applyDisplayZoomTo(win.webContents);
    if (isScreenLocked) win.webContents.send('screen-lock-changed', true);
  });
  win.webContents.on('did-navigate', () => applyDisplayZoomTo(win.webContents));

  // Every level from every frame of this window -- the SPA's own output and the
  // workspace iframe's, which share this webContents -- into the rolling
  // console tail, so a bug report can carry what the UI actually printed.
  win.webContents.on('console-message', (details) => {
    recordConsoleMessage(details);
  });

  if (process.env.MINDS_OPEN_DEVTOOLS === '1') {
    win.webContents.once('did-finish-load', () => {
      if (!win.webContents.isDestroyed()) {
        win.webContents.openDevTools({ mode: 'detach' });
      }
    });
  }

  return bundle;
}

function wireBundleWindowEvents(bundle) {
  const { window: win } = bundle;

  // Relay every focus and blur to the page: the renderer only sees the
  // top-level window's own focus events while keyboard focus sits in the
  // chrome document, so with focus inside the workspace iframe a switch to
  // another app and back goes unseen there. Main's window events fire
  // reliably, and the backend's OS-banner gate reads the page's report.
  const relayFocus = (isFocused) => {
    if (win.isDestroyed() || win.webContents.isDestroyed()) return;
    try { win.webContents.send('window-focus-changed', isFocused); } catch { /* noop */ }
  };
  // Read up front, so the focus lines never read the id off a destroyed window.
  const windowId = win.id;
  win.on('focus', () => {
    const idx = mruWindows.indexOf(bundle);
    if (idx >= 0) mruWindows.splice(idx, 1);
    mruWindows.unshift(bundle);
    // See activation-diagnostics.js for why the relay is bracketed.
    const isWindowDestroyed = win.isDestroyed();
    console.log(formatFocusRelayStart({
      windowId,
      isWindowDestroyed,
      isContentsDestroyed: isWindowDestroyed || win.webContents.isDestroyed(),
      isPopout: isPopoutBundle(bundle),
    }));
    relayFocus(true);
    console.log(formatFocusRelayEnd({ windowId }));
    crashAnnotations.recordMainEvent('window-focus');
  });
  win.on('blur', () => {
    bundle.shortcutCapture.cancel();
    relayFocus(false);
    crashAnnotations.recordMainEvent('window-blur');
  });
  win.on('show', () => crashAnnotations.recordMainEvent('window-show'));

  win.on('maximize', () => { bundle._maximizedByUs = true; });
  win.on('unmaximize', () => { bundle._maximizedByUs = false; });
  win.on('resize', () => scheduleSessionSave());
  win.on('move', () => scheduleSessionSave());

  win.on('close', (event) => {
    // Closing a window, the last one included, is only ever a window close:
    // the app keeps running behind its tray icon on every platform, so the
    // running-workspaces prompt fires only on an explicit Quit.
    // A popout's OS close returns its window to the desktop first: the page
    // is asked to reattach and the close is retried once it answers (or
    // after a short wait). Not during a quit, when the popout is restored
    // next launch instead, and not when the page cannot be asked, which
    // settles the popout and lets this close go through.
    if (
      isPopoutBundle(bundle) &&
      isReattachHandshakeNeeded({
        isShuttingDown,
        isQuitSequenceRunning,
        isReattachSettled: bundle.popout.isReattachSettled,
      }) &&
      requestPopoutReattach(bundle)
    ) {
      event.preventDefault();
      return;
    }
    if (isShuttingDown) return;
    if (isLeavingSession(bundle)) forgetPopoutSessionEntry(bundle);
    else saveSessionState();
  });

  win.on('closed', () => {
    bundle.shortcutCapture.cancel();
    if (isPopoutBundle(bundle)) {
      stopFollowingCursor(bundle);
      // A pending reattach handshake ends with the window: its timer must not
      // fire against a window that is already gone.
      settlePopout(bundle);
      // A drag watch ends with the popout it opened: left running, its next
      // tick would open another one under the still-held cursor.
      for (const other of bundles) {
        if (other.dragWatch && other.dragWatch.tearOut.popout === bundle) stopDragWatch(other);
      }
    } else {
      abandonDragWatch(bundle);
    }
    bundles.delete(bundle);
    const mruIdx = mruWindows.indexOf(bundle);
    if (mruIdx >= 0) mruWindows.splice(mruIdx, 1);
    if (initialBundle === bundle) initialBundle = null;
    // With the last window gone the tray is the app's only presence.
    syncDockIcon();
    // A window closed mid-intro can never report the film over; the startup
    // route waiting on it must not wait forever.
    bundle.resolveIntroFinished();
    // Electron keeps its own visibilityChanged listener on the window for
    // show/hide/minimize/maximize/restore, and that listener reads the native
    // window destroy() already took away, so a visibility event arriving after
    // teardown throws and strands the app in the dock (#480).
    win.removeAllListeners();
  });
}

function wireBundleNavigationEvents(bundle) {
  const wc = bundle.window.webContents;

  // Navigation milestones of every frame, as crashpad annotations: a native
  // browser-process crash mid-navigation then names the phase it died in and
  // the class of the target (see electron/crash-annotations.js). Registered
  // before the handlers below so each milestone precedes the work it triggers.
  const windowId = bundle.window.id;
  const annotateNavigation = (phase, url, isMainFrame, isSameDocument) => {
    crashAnnotations.recordNavigation({ windowId, isMainFrame, phase, url, isSameDocument });
  };
  wc.on('did-start-navigation', (event) => {
    annotateNavigation('start', event.url, event.isMainFrame, event.isSameDocument);
  });
  wc.on('did-redirect-navigation', (event) => {
    annotateNavigation('redirect', event.url, event.isMainFrame, event.isSameDocument);
  });
  wc.on('did-frame-navigate', (_e, url, _code, _status, isMainFrame) => {
    annotateNavigation('commit', url, isMainFrame, false);
  });
  wc.on('did-navigate-in-page', (_e, url, isMainFrame) => {
    annotateNavigation('commit', url, isMainFrame, true);
  });
  wc.on('did-fail-load', (_e, _code, _description, validatedURL, isMainFrame) => {
    annotateNavigation('fail', validatedURL, isMainFrame, false);
  });

  // Top-level navigation: the SPA's routes (hub pages and /workspace/<id>).
  // The SPA owns the UI; main records what it needs for session persistence,
  // titles, and error recovery, and holds each workspace to one main window.
  const onTopLevelNavigate = (url) => {
    if (bundle.isErrorState) return;
    let parsed = null;
    try { parsed = new URL(url); } catch { return; }
    // Ignore the loading/quitting/error takeover pages (shell.html): they
    // must not clobber preErrorUrl (the page restored on a quit backout).
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return;
    bundle.chromeLoadRetryCount = 0;
    bundle.chromeLoadRetryPendingUrl = null;
    bundle.chromeLoadFailedUrl = null;
    bundle.isChromeCrashed = false;
    console.log(`[nav] window committed ${url}`);
    const historyIndex = wc.navigationHistory.getActiveIndex();
    const isArrivedByGoingBack = bundle.historyIndex !== null && historyIndex < bundle.historyIndex;
    bundle.historyIndex = historyIndex;
    // The SPA's workspace routes (/workspace/<id>, and its legacy /options
    // spelling, which redirects into Settings over the workspace -- but NOT
    // /workspace/<id>/settings, the older redirect route) show a workspace:
    // the path id is the authoritative record until the iframe commits.
    // Other SPA routes clear the displayed workspace. Either workspace
    // coordinate counts (a cold-start restore may carry the host-scoped id
    // before discovery re-confirms the agent).
    const workspaceRouteMatch = parsed.pathname.match(SPA_WORKSPACE_SURFACE_RE);
    const popoutRoute = parsePopoutRoute(url);
    // An app overlay keeps the workspace it was opened over mounted behind
    // it, so the window still holds that workspace: another window asking for
    // it is sent here, and closing the overlay never leaves two main windows
    // on it.
    const overlayBehind = parseOverlayBehindWorkspaceId(url);
    const landedWorkspaceId = toHostScopedWorkspaceId(workspaceRouteMatch ? workspaceRouteMatch[1] : overlayBehind);
    // The one checkpoint of the one-main-window rule: every path onto a
    // workspace commits here, history steps included.
    const holder = mostRecentBundleForWorkspace(landedWorkspaceId, bundle);
    if (holder) {
      yieldDuplicateWorkspaceLanding(bundle, holder, parsed.pathname + parsed.search, isArrivedByGoingBack);
      return;
    }
    bundle.overlayOverWorkspaceId = overlayBehind ? landedWorkspaceId : null;
    if (workspaceRouteMatch) {
      bundle.currentWorkspaceId = landedWorkspaceId;
      // A pasted link's row has no /goto entry (its alias is the SPA's
      // alone), so its page is recorded as the route it is.
      bundle.currentContentUrl = isSharedRouteId(landedWorkspaceId)
        ? parsed.pathname + parsed.search
        : '/goto/' + bundle.currentWorkspaceId + '/';
    } else if (popoutRoute) {
      // A popout persists as its own port-independent route, host-keyed like
      // the workspace windows, and is restored through it.
      bundle.currentWorkspaceId = toHostScopedWorkspaceId(popoutRoute.workspaceId);
      bundle.currentContentUrl = popoutRoutePath(bundle.currentWorkspaceId, popoutRoute.windowId, { isReopened: false });
    } else {
      bundle.currentWorkspaceId = null;
      bundle.currentContentUrl = parsed.pathname + parsed.search;
    }
    bundle.accountId = accountIdAfterNavigation({
      url,
      workspaceAccountId: workspaceAccountIdOf(bundle.currentWorkspaceId),
      isWorkspaceUrl: bundle.currentWorkspaceId !== null,
      previousAccountId: bundle.accountId,
    });
    bundle.preErrorUrl = bundle.currentContentUrl;
    scheduleSessionSave();
    updateOsTitle(bundle);
  };
  wc.on('did-navigate', (_e, url) => {
    // A new document: whatever workspace the old page had mounted is gone
    // with it, and the new page reports its own. Immersive mode went with
    // the old page too (fullscreen ends with the document).
    linkRouter.forgetMount(wc);
    clientPermissionGate.mountChanged(wc);
    setImmersiveFor(bundle, false);
    onTopLevelNavigate(url);
  });
  // Unlike did-navigate, this one also fires for the frames inside the page
  // (a pushState in the workspace shell or a chat page), which are not the
  // window's own route.
  wc.on('did-navigate-in-page', (_e, url, isMainFrame) => {
    if (isMainFrame) onTopLevelNavigate(url);
  });

  // Subframe navigation: the workspace iframe. This is main's tamper-proof
  // record of which workspace the window displays (used for session
  // persistence, the OS title, and notification routing) -- the chrome page
  // derives its own UI state from its navigation intents instead.
  wc.on('did-frame-navigate', (_e, url, _code, _status, isMainFrame) => {
    if (isMainFrame || bundle.isErrorState) return;
    // A shared workspace's frame that landed on the accounts login page was
    // not carried onto the share by its redeem (specs/shared-with-me, 4.7):
    // the page is told, and opens the workspace again or shows the open as
    // failed; the desktop never shows the sign-in form in the frame.
    const loginLanding = loginPageLanding(url, accountsOrigin);
    if (loginLanding !== null) {
      sendToBundle(bundle, 'shared-frame-login-needed', {
        hostname: hostnameOf(url),
        isSignInFailed: loginLanding.isSignInFailed,
      });
      return;
    }
    // A popout's content URL is its own route (recorded above); the frame
    // inside it is that route's workspace by construction.
    if (isPopoutBundle(bundle)) return;
    const workspaceId = parseWorkspaceId(url);
    if (!workspaceId) return;
    if (bundle.currentWorkspaceId !== workspaceId) {
      bundle.currentWorkspaceId = workspaceId;
      bundle.currentContentUrl = '/goto/' + toHostScopedWorkspaceId(workspaceId) + '/';
      bundle.preErrorUrl = bundle.currentContentUrl;
      scheduleSessionSave();
      updateOsTitle(bundle);
    }
  });

  // The window hosts ONLY trusted backend pages top-level; workspace content
  // lives in the sandboxed iframe. Block top-level navigations to workspace
  // origins (a compromised page trying to escape the sandbox boundary).
  // Both events fire for EVERY frame in this Electron, so the guard must
  // exempt subframes: the workspace iframe's own redirect chain
  // (/forward-bridge -> /_bridge -> /goto/<host-id>/ -> workspace origin) is
  // precisely a subframe navigation to a workspace origin.
  wc.on('will-navigate', (event, url) => {
    if (!event.isMainFrame) return;
    if (parseWorkspaceId(url)) {
      event.preventDefault();
      console.warn('[chrome-guard] Blocked a top-level workspace-origin navigation:', url);
    }
  });
  wc.on('will-redirect', (event, url) => {
    if (!event.isMainFrame) return;
    if (parseWorkspaceId(url)) {
      event.preventDefault();
      console.warn('[chrome-guard] Blocked a top-level workspace-origin redirect:', url);
    }
  });

  // When the window's renderer dies, show a local crash strip with a Reload
  // button. Never navigate synchronously inside this handler (electron#19887).
  wc.on('render-process-gone', (_e, details) => {
    linkRouter.forgetMount(wc);
    clientPermissionGate.mountChanged(wc);
    const reason = details && details.reason;
    if (reason === 'clean-exit') return;
    if (isShuttingDown || bundle.window.isDestroyed()) return;
    if (bundle.isErrorState) return;
    console.error(`[chrome-crash] window renderer gone (reason=${reason})`);
    bundle.isChromeCrashed = true;
    setImmediate(() => {
      if (bundle.window.isDestroyed() || wc.isDestroyed()) return;
      if (!bundle.isChromeCrashed) return;
      wc.loadFile(CHROME_CRASHED_PAGE_FILE).catch((err) => {
        console.error('[chrome-crash] failed to load crash page:', err && err.message);
      });
    });
  });

  // A failed top-level load commits Electron's blank error document over the
  // entire UI; retry (the dominant causes are transient), then fall back to
  // the local error page whose Reload button re-loads the failed URL.
  wc.on('did-fail-load', (_e, errorCode, errorDescription, validatedURL, isMainFrame) => {
    if (!isMainFrame) return;
    if (errorCode === -3) return; // ERR_ABORTED: superseded, not a failure
    if (isShuttingDown || bundle.window.isDestroyed() || bundle.isErrorState) return;
    if (!backendBaseUrl || !validatedURL || !validatedURL.startsWith(backendBaseUrl + '/')) return;
    if (bundle.chromeLoadRetryCount < CHROME_LOAD_MAX_RETRIES) {
      bundle.chromeLoadRetryCount += 1;
      bundle.chromeLoadRetryPendingUrl = validatedURL;
      const attempt = bundle.chromeLoadRetryCount;
      console.warn(
        `[chrome-load-failed] load failed (errorCode=${errorCode}, error=${errorDescription || 'unknown'}, ` +
          `url=${validatedURL}); retrying (${attempt}/${CHROME_LOAD_MAX_RETRIES})`
      );
      setTimeout(() => {
        if (isShuttingDown || bundle.window.isDestroyed() || bundle.isErrorState) return;
        if (wc.isDestroyed()) return;
        if (bundle.chromeLoadRetryPendingUrl !== validatedURL) return;
        if (wc.isLoading()) return;
        wc.loadURL(validatedURL).catch(() => {});
      }, CHROME_LOAD_RETRY_DELAY_MS * attempt);
      return;
    }
    console.error(
      `[chrome-load-failed] load failed after ${CHROME_LOAD_MAX_RETRIES} retries ` +
        `(errorCode=${errorCode}, url=${validatedURL}); showing the error page`
    );
    bundle.chromeLoadFailedUrl = validatedURL;
    bundle.chromeLoadRetryPendingUrl = null;
    bundle.isChromeCrashed = true;
    setImmediate(() => {
      if (bundle.window.isDestroyed() || wc.isDestroyed()) return;
      if (!bundle.isChromeCrashed) return;
      wc.loadFile(CHROME_CRASHED_PAGE_FILE, { query: { reason: 'load-failed' } }).catch((err) => {
        console.error('[chrome-load-failed] failed to load error page:', err && err.message);
      });
    });
  });
}

function registerShortcutsFor(bundle, wc) {
  // The release of a watched title-bar drag reaches this window wherever the
  // cursor is by then, which the workspace shell's own pointer events do not
  // on every platform (see startDragWatch).
  wc.on('input-event', (_event, input) => {
    if (input.type === 'mouseUp' && bundle.dragWatch) releaseDragWatch(bundle);
  });

  // The page that asked for a capture is gone once the window navigates, and
  // nothing else would end it short of a blur.
  wc.on('did-navigate', () => bundle.shortcutCapture.cancel());

  wc.on('before-input-event', (event, input) => {
    if (input.type !== 'keyDown') return;
    if (bundle.shortcutCapture.isPending()) {
      event.preventDefault();
      bundle.shortcutCapture.offerKeyDown(input);
      return;
    }
    // In immersive mode every key is the remote desktop's; the held Escape
    // that ends it is Chromium's, handled before any page or relay sees it.
    if (isKeyRelaySilenced(bundle)) return;
    const key = input.key ? input.key.toLowerCase() : '';
    const modifier = isMac ? input.meta : input.control;
    // Match on `input.code` (physical key): on macOS, Option transforms
    // `input.key` into the composed character.
    const devTools =
      (isMac && input.meta && input.alt && input.code === 'KeyI') ||
      (!isMac && input.control && input.shift && input.code === 'KeyC');
    if (devTools) {
      event.preventDefault();
      if (!wc.isDestroyed()) wc.toggleDevTools();
      return;
    }
    // Escape backstop for the in-DOM overlay: keydowns inside the workspace
    // iframe (or its nested service iframes) don't reach the chrome page's
    // own listeners, but before-input-event sees every keystroke.
    if (input.key === 'Escape') {
      try { wc.send('escape-pressed'); } catch { /* noop */ }
      return;
    }
    // Cmd+W (macOS) / Ctrl+W closes the focused window INSIDE the
    // displayed workspace, not the Electron window. before-input-event sees the
    // keystroke even when focus is inside the workspace iframe; the chrome
    // page relays it into the workspace through the embed contract.
    const closeTabCombo = isMac
      ? input.meta && !input.shift && !input.alt && !input.control
      : input.control && !input.shift && !input.alt && !input.meta;
    if (closeTabCombo && key === 'w' && bundle.currentWorkspaceId) {
      event.preventDefault();
      if (isPopoutBundle(bundle)) {
        // In a popout the chord closes the popout, which returns its window
        // to the desktop (the close handshake), rather than closing the
        // workspace window for everyone.
        bundle.window.close();
        return;
      }
      try { wc.send('close-active-tab'); } catch { /* noop */ }
      return;
    }
    // The workspace switcher's shortcut, which like the relays above has to
    // work with focus inside the workspace iframe. A pulled-out window has no
    // switcher.
    if (
      !isPopoutBundle(bundle) &&
      keyboardShortcuts.matchesChord(currentWorkspaceSwitcherChord(), input, process.platform)
    ) {
      event.preventDefault();
      // A held chord toggles once, not once per repeat.
      if (!input.isAutoRepeat) {
        try { wc.send('toggle-workspace-switcher'); } catch { /* noop */ }
      }
      return;
    }
    // When the app menu is installed, it owns cmd+Q / cmd+N.
    if (appMenuInstalled) return;
    if (modifier && !input.shift && !input.alt && key === 'q') {
      event.preventDefault();
      initiateFullQuit();
      return;
    }
    if (modifier && !input.shift && !input.alt && key === 'n') {
      event.preventDefault();
      openOrFocusWindow();
      return;
    }
  });
}

// A mailto:, tel: or custom-scheme link asks first, in a dialog owned by the
// window the link came from; see externalOpenPrompt.
const externalLinkPermissions = createExternalLinkPermissions(paths.getStateDir(), (message) => console.warn(message));
const openExternal = createExternalOpener({
  confirm: async ({ message, detail, rememberLabel }, wc) => {
    const win = wc && !wc.isDestroyed() ? BrowserWindow.fromWebContents(wc) : null;
    const options = {
      type: 'question',
      buttons: ['Open', 'Cancel'],
      defaultId: 0,
      cancelId: 1,
      message,
      detail,
      ...(rememberLabel !== null ? { checkboxLabel: rememberLabel } : {}),
    };
    const { response, checkboxChecked } = win
      ? await dialog.showMessageBox(win, options)
      : await dialog.showMessageBox(options);
    return { accepted: response === 0, remember: checkboxChecked };
  },
  // Linux names the handler by its desktop entry (`paseo.desktop`).
  appNameFor: (url) => app.getApplicationNameForProtocol(url).replace(/\.desktop$/, ''),
  permissions: externalLinkPermissions,
  open: (url, wc) => {
    shell.openExternal(url).catch((err) => {
      console.warn('[external-link] failed to open', url, err);
      notifyOpenFailed(url, wc);
    });
  },
});

// See ./link-routing for the rule. Each window's page reports the workspace it
// mounted over 'workspace-link-handling'.
const linkRouter = createLinkRouter({
  openExternal: (url, wc, workspaceId) => {
    setImmediate(() => {
      openExternal(url, wc, workspaceId).catch((err) => console.warn('[external-link] failed to open', url, err));
    });
  },
  forward: (wc, url) => {
    if (wc.isDestroyed()) return;
    try {
      wc.send('open-link', url);
    } catch (err) {
      console.warn('[link-routing] could not hand a link to the workspace:', err && err.message);
    }
  },
  appOrigins: () => {
    const origins = [];
    for (const base of [backendBaseUrl, mngrForwardBaseUrl]) {
      if (base) origins.push(new URL(base).origin);
    }
    return origins;
  },
  // A pasted share link's row is mounted under its `shared-` alias and
  // listed under its bare key, so it goes by both.
  workspaceAliases: (workspaceId) => [
    ...new Set([
      workspaceId,
      toHostScopedWorkspaceId(workspaceId),
      toAgentScopedWorkspaceId(workspaceId),
      workspaceRowKeyOfRouteId(workspaceId),
    ]),
  ],
  isSharedFlowUrl: (url) => isSharedWorkspaceUrl(url) || isAccountsOriginUrl(url),
  isSharedWorkspaceUrl,
  isSharedWorkspaceShown: (webContents) => {
    const bundle = bundleOfWebContentsId(webContents.id);
    return bundle !== null && isSharedRowWorkspaceId(bundle.currentWorkspaceId);
  },
});

const CLIENT_PERMISSION_DECISION_TIMEOUT_MS = 1500;
const CLIENT_PERMISSION_CACHE_TTL_MS = 5000;
const CLIENT_PERMISSION_PROMPT_TIMEOUT_MS = 10 * 60 * 1000;

// The workspace's stored client-permission decision, from the backend over
// loopback with the session cookie; null (deny, uncached) on any failure.
function fetchClientPermissionDecision(workspaceId, permission) {
  return new Promise((resolve) => {
    const fail = (why) => {
      console.warn(`[client-permissions] denying ${permission} for ${workspaceId}: ${why}`);
      resolve(null);
    };
    if (!backendBaseUrl) {
      fail('no backend yet');
      return;
    }
    const query = new URLSearchParams({ workspace: workspaceId, permission });
    let done = false;
    let req;
    const finish = (value, why) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (value === null) {
        try { req.abort(); } catch { /* noop */ }
        fail(why);
      } else {
        resolve(value);
      }
    };
    const timer = setTimeout(() => finish(null, `no decision within ${CLIENT_PERMISSION_DECISION_TIMEOUT_MS}ms`), CLIENT_PERMISSION_DECISION_TIMEOUT_MS);
    try {
      req = net.request({
        url: `${backendBaseUrl}/ui/api/client-permissions/decision?${query}`,
        method: 'GET',
        useSessionCookies: true,
      });
    } catch (err) {
      finish(null, `the decision request could not be made: ${err && err.message}`);
      return;
    }
    req.on('response', (response) => {
      let body = '';
      response.on('data', (chunk) => { body += chunk.toString(); });
      response.on('end', () => {
        if (response.statusCode !== 200) {
          finish(null, `the decision route answered ${response.statusCode}`);
          return;
        }
        const decision = parseDecisionBody(body);
        if (decision === null) finish(null, 'the decision route answered a malformed body');
        else finish(decision);
      });
      response.on('error', (err) => finish(null, `the decision response failed: ${err && err.message}`));
    });
    req.on('error', (err) => finish(null, `the decision request failed: ${err && err.message}`));
    req.end();
  });
}

// See ./client-permission-policy for the decision order. The backend sends
// main no change signal, so a decision changed in the Permissions tab reaches
// the gate when its cache entry expires (or at once when a prompt's
// remembered answer wrote it).
const clientPermissionGate = createClientPermissionGate({
  mountOf: (wc) => linkRouter.mountOf(wc),
  mountShowing: (workspaceId) => linkRouter.mountShowing(workspaceId),
  fetchDecision: fetchClientPermissionDecision,
  sharedWorkspaces: (wc) => {
    if (!wc) return sharedWorkspaces;
    const bundle = bundleOfWebContentsId(wc.id);
    return (bundle !== null && sharedWorkspacesByAccount.get(bundle.listedAccountId)) || [];
  },
  sendPrompt: (wc, prompt) => {
    if (!wc || wc.isDestroyed()) return false;
    try {
      wc.send('client-permission-prompt', prompt);
      return true;
    } catch (err) {
      console.warn('[client-permissions] could not send the prompt:', err && err.message);
      return false;
    }
  },
  showToast: (wc, toast) => {
    if (!wc || wc.isDestroyed()) return;
    try {
      wc.send('show-toast', toast);
    } catch (err) {
      console.warn('[client-permissions] could not show the denial toast:', err && err.message);
    }
  },
  newPromptId: () => crypto.randomUUID(),
  warn: (message) => console.warn(message),
  cacheTtlMs: CLIENT_PERMISSION_CACHE_TTL_MS,
  promptTimeoutMs: CLIENT_PERMISSION_PROMPT_TIMEOUT_MS,
});

// The address is copied either way; the explanation is an in-app toast in
// the window the click happened in (never a system notification: nothing
// left the app, and the reader is right there).
async function notifyOpenFailed(url, wc) {
  const fallback = linkFallbackFor(url);
  try {
    await clipboard.writeText(fallback.clipboardText);
  } catch (err) {
    // The toast says the address was copied, so it is not shown when it wasn't.
    console.warn('[external-link] could not copy the address to the clipboard:', err && err.message);
    return;
  }
  if (!wc || wc.isDestroyed()) return;
  try {
    wc.send('show-toast', { title: fallback.title, body: fallback.body });
  } catch (err) {
    console.warn('[external-link] could not show the fallback toast:', err && err.message);
  }
}

function wireBundleShowLogic(bundle) {
  const { window: win } = bundle;
  const surface = () => {
    if (win.isDestroyed() || win.isVisible()) return;
    if (bundle.showInactiveOnFirstShow) win.showInactive();
    else win.show();
  };
  win.webContents.once('did-finish-load', surface);
  win.once('ready-to-show', surface);
  setTimeout(surface, 3000);
}

function openNewWindow(url, { showInactive = false } = {}) {
  const absolute = toAbsoluteUrl(url);
  // A popout route (a session restore's, at launch or on a dock reopen) opens
  // a popout window, not a main window on that page; the popout is reopened.
  const popoutRoute = parsePopoutRoute(absolute);
  if (popoutRoute) {
    const popoutUrl = popoutUrlFor(popoutRoute.workspaceId, popoutRoute.windowId, { isReopened: true });
    const bundle = createBundle({
      kind: 'popout',
      popout: popoutRoute,
      accountId: workspaceAccountIdOf(popoutRoute.workspaceId) || focusedAccountId(),
    });
    if (showInactive) bundle.showInactiveOnFirstShow = true;
    bundle.isLoadingState = false;
    if (popoutUrl) loadWhenPartitionReady(bundle, popoutUrl);
    return bundle;
  }
  const bundle = createBundle({ accountId: accountIdForNewWindow(absolute) });
  if (showInactive) bundle.showInactiveOnFirstShow = true;
  bundle.isLoadingState = false;
  const workspaceId = parseWorkspaceId(absolute);
  const target = workspaceId ? wrapperUrlForWorkspace(workspaceId) : absolute;
  if (target) loadWhenPartitionReady(bundle, target);
  return bundle;
}

// Open a window on the shell.html takeover screen: the recorded error, whose
// Retry button runs the failed start again, when one is current; else the loading
// screen the startup sequence broadcasts into. This is what makes a windowless
// app recoverable -- an app whose backend failed or died has no page to load
// and no window to focus, so without this it could never open a window again.
function openTakeoverWindow({ loadingHash } = {}) {
  const bundle = createBundle({ accountId: focusedAccountId() });
  const takeover = lastErrorTakeover;
  bundle.isErrorState = !!takeover;
  bundle.isLoadingState = !takeover;
  const wc = bundle.window.webContents;
  const hash = takeover ? 'error' : loadingHash;
  bundle.loadingDocumentLoaded = wc
    .loadFile(path.join(__dirname, 'shell.html'), hash ? { hash } : undefined)
    .catch(() => {});
  wc.once('did-finish-load', () => {
    if (wc.isDestroyed()) return;
    if (takeover) wc.send('error-details', takeover);
  });
  if (!takeover) sendLatestLoadingStatusOnLoad(wc);
  return bundle;
}

// Open a window and land the app's first-window route on it: the launch that
// computed it lost its window (closed mid-startup), the route has not been
// computed yet, or the app is being reopened with no window open. The route is
// recomputed here rather than replayed from a snapshot taken at startup, so a
// session restored an hour later reflects the workspaces that exist NOW.
function openStartupRoutedWindow() {
  // The backend is already serving, so there is no wait to report: `#route`
  // keeps the loader down while the route is computed.
  const bundle = openTakeoverWindow({ loadingHash: 'route' });
  // Sized from the saved session up front, as the launch's window is, so it
  // does not surface at the default bounds and jump once the route lands.
  const isSizedFromSavedSession = sizeFromSavedSession(bundle);
  // The launch is already computing that route and lands it on the most recent
  // window, which is this one. Computing a second here would apply two routes
  // to it -- duplicating every window of a multi-window session restore -- off
  // an app-status read before the session cookie is set, which answers
  // "signed out".
  if (isStartupRoutingBeingComputed) return bundle;
  Promise.all([computeStartupRouting(), bundle.loadingDocumentLoaded])
    .then(([routing]) => {
      // Closed while we were asking: leave the route pending so the next
      // window the user opens still gets it.
      if (bundle.window.isDestroyed()) return;
      // Likewise for the states this request was decided against but that
      // arrived while we asked. Both have already taken this window over --
      // the error screen after a crash, the quitting screen after a committed
      // quit -- and landing the route now would navigate it off that, for a
      // crash onto the dead port the error screen exists to replace.
      if (lastErrorTakeover || isShuttingDown || isQuitSequenceRunning) return;
      applyStartupRouting(bundle, routing, { boundsAlreadyApplied: isSizedFromSavedSession });
      // A deeplink that arrived while this window sat on the loading screen was
      // held for a window ready to take it, and this is the only loading state
      // the backend start does not itself flush.
      flushPendingDeeplink();
    })
    .catch((err) => {
      console.warn('[startup] could not compute the first-window route:', err);
    });
  return bundle;
}

// Every "give me a window" request (dock activate, Cmd+N, File > New Window,
// the dock menu, a second launch, a deeplink with nothing open) lands here, and
// always resolves to a window unless a quit has committed. See
// decideNewWindowTarget for what each state (and ``isReopen``) produces.
function openOrFocusWindow({ isReopen = false } = {}) {
  const target = decideNewWindowTarget({
    hasBackendUrl: !!backendBaseUrl,
    hasErrorTakeover: !!lastErrorTakeover,
    // Main windows only: a popout shows one pulled-out window and cannot
    // take the route (or the home page) this request wants a window for.
    hasLiveWindow: getMostRecentWindow() != null,
    isStartupRoutingPending,
    isShuttingDown,
    isQuitSequenceRunning,
    isReopen,
  });
  if (target === 'none') return null;
  if (target === 'focus-existing') {
    const existing = getMostRecentWindow();
    focusBundle(existing);
    return existing;
  }
  if (target === 'home') return openNewWindow(backendBaseUrl + newWindowHomePath());
  if (target === 'startup-route') return openStartupRoutedWindow();
  return openTakeoverWindow();
}

// The error currently taking every window over, replayed into any window
// opened afterwards. Cleared once a backend start succeeds, or when a Retry
// runs a failed setup again.
//
// It is deliberately load-bearing beyond the error screen. After a crash
// backendBaseUrl is knowingly left naming the DEAD port -- windows record their
// content URL relative to it and toPersistedContentUrl needs that URL absolute
// to recognize a workspace, so nulling it would persist every open window as
// plain home and lose the workspace it was on -- and this flag is what stops
// the app routing there anyway. So the pair reads: backendBaseUrl = "the port
// the backend last served on"; lastErrorTakeover = "and it is not serving".
// The consumers that must read it are the ones that can fire with no live
// backend behind them -- a window request (decideNewWindowTarget) and a
// deeplink (handleDeeplink); every other navigation to backendBaseUrl runs off
// a live backend's events, or off a start that just succeeded and cleared this.
let lastErrorTakeover = null;

function showErrorInAllWindows(takeover) {
  lastErrorTakeover = takeover;
  for (const bundle of bundles) {
    if (bundle.window.isDestroyed()) continue;
    bundle.isErrorState = true;
    const wc = bundle.window.webContents;
    if (wc.isDestroyed()) continue;
    const url = wc.getURL();
    if (!url.startsWith('file://')) {
      wc.loadFile(path.join(__dirname, 'shell.html'), { hash: 'error' });
      wc.once('did-finish-load', () => {
        if (!wc.isDestroyed()) {
          wc.send('error-details', takeover);
        }
      });
    } else {
      wc.send('error-details', takeover);
    }
  }
}

function prepareAllWindowsForRetry() {
  for (const bundle of bundles) {
    if (bundle.window.isDestroyed()) continue;
    bundle.isLoadingState = true;
    const wc = bundle.window.webContents;
    if (!wc.isDestroyed()) {
      wc.loadFile(path.join(__dirname, 'shell.html'));
      sendLatestLoadingStatusOnLoad(wc);
    }
  }
}

function reloadAllWindowsAfterRetry() {
  for (const bundle of bundles) {
    if (bundle.window.isDestroyed()) continue;
    bundle.isErrorState = false;
    bundle.isLoadingState = false;
    // A window is landing on real content, so the first-window route no longer
    // describes anything. Inside the loop because with no live window nothing
    // lands and the route is still owed.
    isStartupRoutingPending = false;
    // A popout comes back reopened: its window may have been brought back
    // while the backend was down.
    const target = isPopoutBundle(bundle)
      ? popoutUrlFor(bundle.popout.workspaceId, bundle.popout.windowId, { isReopened: true })
      : bundle.preErrorUrl || (backendBaseUrl ? backendBaseUrl + '/' : null);
    if (target) navigateBundle(bundle, target);
  }
}

let latestQuittingStatus = 'Quitting…';

function showQuittingInAllWindows() {
  latestQuittingStatus = 'Quitting…';
  for (const bundle of bundles) {
    if (bundle.window.isDestroyed()) continue;
    bundle.isQuittingState = true;
    const wc = bundle.window.webContents;
    if (wc.isDestroyed()) continue;
    wc.loadFile(path.join(__dirname, 'shell.html'), { hash: 'quitting' });
    wc.once('did-finish-load', () => {
      if (!wc.isDestroyed()) wc.send('status-update', latestQuittingStatus);
    });
  }
}

function updateQuittingStatus(message) {
  latestQuittingStatus = message;
  for (const bundle of bundles) {
    if (bundle.window.isDestroyed() || !bundle.isQuittingState) continue;
    if (!bundle.window.webContents.isDestroyed()) {
      bundle.window.webContents.send('status-update', message);
    }
  }
}

function restoreFromQuittingInAllWindows() {
  for (const bundle of bundles) {
    if (bundle.window.isDestroyed()) continue;
    bundle.isQuittingState = false;
    // A popout comes back reopened: its window may have been brought back
    // while the quit page was up.
    const target = isPopoutBundle(bundle)
      ? popoutUrlFor(bundle.popout.workspaceId, bundle.popout.windowId, { isReopened: true })
      : bundle.preErrorUrl || bundle.currentContentUrl || (backendBaseUrl ? backendBaseUrl + '/' : null);
    if (target) navigateBundle(bundle, target);
  }
}

function readLastLogLines(lineCount) {
  try {
    const logPath = path.join(paths.getLogDir(), 'minds.log');
    if (!fs.existsSync(logPath)) return '';
    const content = fs.readFileSync(logPath, 'utf-8');
    const lines = content.split('\n');
    return lines.slice(-lineCount).join('\n');
  } catch {
    return '';
  }
}

// On-disk shape is ``{ windows: [{ url, x, y, width, height, displayId },
// ...] }``. A workspace window persists as the port-independent
// ``/goto/<host-id>/`` path and is restored through the SPA's
// /workspace/<id> route; every other screen persists as its account's hub
// (``/account/<account-id>/``), or as home ("/") when the window's account was
// never learned, which the SPA sends to the most recently used account.

function loadSessionState() {
  try {
    const p = getSessionStatePath();
    if (!fs.existsSync(p)) return { windows: [] };
    const raw = fs.readFileSync(p, 'utf-8');
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return {
        windows: parsed.filter((e) => typeof e === 'object' && typeof e.url === 'string'),
      };
    }
    if (parsed && typeof parsed === 'object') {
      const windows = Array.isArray(parsed.windows)
        ? parsed.windows.filter((e) => typeof e === 'object' && typeof e.url === 'string')
        : [];
      return { windows };
    }
    return { windows: [] };
  } catch {
    return { windows: [] };
  }
}

function toRelativeBackendUrl(url) {
  if (!url) return null;
  try {
    const parsed = new URL(url, backendBaseUrl || 'http://localhost');
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
    return parsed.pathname + parsed.search + parsed.hash;
  } catch {
    return null;
  }
}

function parseRecoveryPageAgentId(url) {
  if (!url) return null;
  try {
    const match = new URL(url, backendBaseUrl || 'http://localhost').pathname
      .match(/^\/agents\/((?:agent|host)-[a-f0-9]+)\/recovery(?:\/|$)/i);
    return match ? match[1] : null;
  } catch {
    return null;
  }
}

function toPersistedContentUrl(url, accountId = null) {
  if (!url) return null;
  const absolute = toAbsoluteUrl(url);
  const popoutRoute = parsePopoutRoute(absolute);
  if (popoutRoute) {
    const hostScoped = toHostScopedWorkspaceId(popoutRoute.workspaceId);
    return popoutRoutePath(hostScoped, popoutRoute.windowId, { isReopened: false });
  }
  const workspaceId = parseWorkspaceId(absolute) || parseRecoveryPageAgentId(absolute);
  if (workspaceId) return `/goto/${encodeURIComponent(toHostScopedWorkspaceId(workspaceId))}/`;
  return toRelativeBackendUrl(absolute) ? accountHomePath(accountId) : null;
}

// The workspace a persisted entry belongs to, whichever shape it took: a
// workspace window (/goto/, the recovery page, a legacy /goto agent id) or a
// popout (/popout/<workspace>/<window>). Null for a plain page.
function persistedEntryWorkspaceId(absolute) {
  const popoutRoute = parsePopoutRoute(absolute);
  if (popoutRoute) return popoutRoute.workspaceId;
  return parseWorkspaceId(absolute) || parseRecoveryPageAgentId(absolute) || parseLegacyGotoAgentId(absolute);
}

function parseLegacyGotoAgentId(url) {
  if (!url) return null;
  try {
    const match = new URL(url, backendBaseUrl || 'http://localhost').pathname
      .match(/^\/goto\/(agent-[a-f0-9]+)(?:\/|$)/i);
    return match ? match[1] : null;
  } catch {
    return null;
  }
}

function toRestoredContentUrl(entry) {
  const absolute = toAbsoluteUrl(entry.url);
  // A popout restores as itself: openNewWindow turns the route into a popout.
  if (parsePopoutRoute(absolute)) return absolute;
  const workspaceId = persistedEntryWorkspaceId(absolute);
  if (workspaceId) {
    const wrapperUrl = wrapperUrlForWorkspace(workspaceId);
    if (wrapperUrl) return wrapperUrl;
  }
  return absolute;
}

// A settled popout is leaving the session: its window is back on the desktop
// (or never left it, or is gone), so restoring the popout would pull the
// window out again.
function isLeavingSession(bundle) {
  return isPopoutBundle(bundle) && bundle.popout.isReattachSettled;
}

function writeSessionState(windows) {
  const p = getSessionStatePath();
  fs.mkdirSync(path.dirname(p), { recursive: true });
  fs.writeFileSync(p, JSON.stringify({ windows }, null, 2));
}

function saveSessionState() {
  try {
    const windows = [];
    for (const b of mruWindows) {
      if (b.window.isDestroyed() || isLeavingSession(b)) continue;
      const url = b.preErrorUrl || b.currentContentUrl;
      const persisted = toPersistedContentUrl(url, b.accountId);
      if (!persisted) continue;
      const bounds = b.window.getBounds();
      const display = screen.getDisplayMatching(bounds);
      windows.push({
        url: persisted,
        x: bounds.x,
        y: bounds.y,
        width: bounds.width,
        height: bounds.height,
        displayId: display ? display.id : null,
      });
    }
    const persistedWindowCount = loadSessionState().windows.length;
    if (!shouldWriteSessionState({ computedWindowCount: windows.length, persistedWindowCount })) {
      console.log(`[session] Skipping empty save; ${persistedWindowCount} window(s) already persisted (teardown race guard)`);
      return;
    }
    writeSessionState(windows);
  } catch (err) {
    console.log('[session] Failed to save state:', err.message);
  }
}

// Drop a settled popout's entry from the saved session. Its close runs this
// instead of a snapshot: with the popout the last window a snapshot is empty
// and the empty-clobber guard would keep the file, entry and all.
function forgetPopoutSessionEntry(bundle) {
  try {
    const state = loadSessionState();
    const windows = state.windows.filter((entry) => {
      const route = popoutEntryRoute(entry);
      if (!route || route.windowId !== bundle.popout.windowId) return true;
      return !sameWorkspaceId(route.workspaceId, bundle.popout.workspaceId);
    });
    if (windows.length === state.windows.length) return;
    writeSessionState(windows);
  } catch (err) {
    console.log('[session] Failed to drop a popout from the saved state:', err.message);
  }
}

const SESSION_SAVE_DEBOUNCE_MS = 1000;
const debouncedSessionSaver = createDebouncedSaver({ save: saveSessionState, delayMs: SESSION_SAVE_DEBOUNCE_MS });

function scheduleSessionSave() {
  if (isShuttingDown) return;
  debouncedSessionSaver.schedule();
}

function filterRestorableUrls(state, knownAgentIdsSet) {
  const results = [];
  for (const entry of state) {
    const absolute = toAbsoluteUrl(entry.url);
    const workspaceId = persistedEntryWorkspaceId(absolute);
    if (workspaceId && (!knownAgentIdsSet || !knownAgentIdsSet.has(workspaceId))) {
      continue; // workspace no longer exists (or none are known)
    }
    results.push(entry);
  }
  // One main window per workspace, even from a session saved before the rule.
  const mainWindowWorkspaceIdOf = (entry) =>
    (isPopoutEntry(entry) ? null : persistedEntryWorkspaceId(toAbsoluteUrl(entry.url)));
  return dedupeRestoreEntries(results, mainWindowWorkspaceIdOf, sameWorkspaceId);
}

// The popout route a persisted entry names, or null for a main window's. Its
// url is backend-relative and is read against a placeholder origin rather than
// through toAbsoluteUrl, which leaves it relative until the backend is up --
// and the launch window is sized from the saved session before that.
function popoutEntryRoute(entry) {
  const url = entry.url.startsWith('/') ? 'http://localhost' + entry.url : entry.url;
  return parsePopoutRoute(url);
}

function isPopoutEntry(entry) {
  return popoutEntryRoute(entry) !== null;
}

// The saved entry the launch window lands on: the first main-window one.
function launchWindowEntry(entries) {
  return splitRestoreEntries(entries, isPopoutEntry).first;
}

// Size a window about to take the startup route to the saved session's entry
// it will land on, before it surfaces. Returns whether there was an entry to
// size from, which is applyStartupRouting's ``boundsAlreadyApplied``.
function sizeFromSavedSession(bundle) {
  const first = launchWindowEntry(loadSessionState().windows);
  if (!first) return false;
  restoreWindowBounds(bundle, first);
  return true;
}

function restoreWindowBounds(bundle, entry) {
  if (!bundle || bundle.window.isDestroyed()) return;
  if (typeof entry.x !== 'number' || typeof entry.y !== 'number') return;
  const width = typeof entry.width === 'number' ? entry.width : 1200;
  const height = typeof entry.height === 'number' ? entry.height : 800;
  const savedBounds = { x: entry.x, y: entry.y, width, height };

  const displays = screen.getAllDisplays();
  let targetDisplay = null;
  if (entry.displayId) {
    targetDisplay = displays.find((d) => d.id === entry.displayId);
  }
  if (!targetDisplay) {
    targetDisplay = screen.getDisplayMatching(savedBounds);
    const db = targetDisplay.bounds;
    const isVisible = savedBounds.x < db.x + db.width && savedBounds.x + savedBounds.width > db.x &&
                      savedBounds.y < db.y + db.height && savedBounds.y + savedBounds.height > db.y;
    if (!isVisible) {
      const primary = screen.getPrimaryDisplay();
      savedBounds.x = primary.bounds.x + 50;
      savedBounds.y = primary.bounds.y + 50;
    }
  }

  bundle.window.setBounds(savedBounds);
}

// Each window's SPA owns its own /ui/ws channel and relays the events main
// still acts on. Every window on an account relays that account's frames and
// every window relays the install-wide ones, so handlers must be idempotent;
// genuinely once-only reactions dedupe via recentShellEventKeys.

function isDuplicateShellEvent(key) {
  const now = Date.now();
  for (const [k, ts] of recentShellEventKeys) {
    if (now - ts > SHELL_EVENT_DEDUPE_WINDOW_MS) recentShellEventKeys.delete(k);
  }
  if (recentShellEventKeys.has(key)) return true;
  recentShellEventKeys.set(key, now);
  return false;
}

function handleShellEvent(evt, senderBundle) {
  if (!evt || typeof evt.type !== 'string') return;
  if (evt.type === 'workspaces' && Array.isArray(evt.workspaces)) {
    const accountId = evt.account_id ? String(evt.account_id) : DEVICE_ACCOUNT_ID;
    const { rowsByAccount, vanishedIds } = withAccountRows(
      workspaceRowsByAccount,
      accountId,
      evt.workspaces.map(workspaceRowFromFrameEntry),
    );
    workspaceRowsByAccount = rowsByAccount;
    // The shared rows' domains feed the frame policy of every partition
    // (specs/shared-with-me, S11); each account's frame replaces its own set.
    sharedDomainsByAccount.set(accountId, sharedDomainsOfRows(evt.workspaces));
    recomputeSharedDomains();
    sharedRowKeysByAccount.set(accountId, sharedRowKeysOfRows(evt.workspaces));
    recomputeSharedRowKeys();
    sharedWorkspacesByAccount.set(accountId, sharedWorkspacesOfRows(evt.workspaces));
    recomputeSharedWorkspaces();
    // The frame is the projection for the sender's own account, so it names
    // the account outright where the committed URL could not (a workspace
    // window restored before any list had arrived).
    senderBundle.accountId = accountId;
    senderBundle.listedAccountId = accountId;
    updateWorkspaceAliasMaps(evt.workspaces);
    if (Array.isArray(evt.destroying_agent_ids)) {
      for (const aid of evt.destroying_agent_ids) {
        everSeenDestroying.add(String(aid));
      }
    }
    // Detach windows whose workspace was genuinely destroyed (seen destroying
    // at a prior tick); transient discovery hiccups are left to the page's
    // recovery flow.
    for (const oldId of vanishedIds) {
      if (!everSeenDestroying.has(oldId)) continue;
      detachWindowsForWorkspace(oldId);
    }
    updateAllOsTitles();
  } else if (evt.type === 'health') {
    if (evt.agent_id) {
      const status = evt.status ? String(evt.status).toLowerCase() : '';
      if (!status || status === 'healthy') {
        systemInterfaceStatusByAgent.delete(String(evt.agent_id));
      } else {
        systemInterfaceStatusByAgent.set(String(evt.agent_id), status);
      }
    }
  } else if (evt.type === 'workspace_stopped') {
    // The page navigates its own window home; main closes any EXTRA windows
    // still open to the stopped workspace. Skip while mid-recovery.
    if (evt.agent_id && systemInterfaceStatusByAgent.get(String(evt.agent_id)) !== 'recovering') {
      detachWindowsForWorkspace(String(evt.agent_id));
    }
  } else if (evt.type === 'notifications_count') {
    // Unresolved-notification count for the macOS dock / Linux launcher (a
    // no-op on Windows; the in-app bell suffices there). Idempotent, so the
    // every-window relay of the same broadcast needs no dedupe.
    const count = Math.max(0, Math.floor(Number(evt.count)) || 0);
    app.setBadgeCount(count);
  } else if (evt.type === 'open_help') {
    // An in-workspace /assist agent asked to open the report-a-bug modal with
    // its diagnosis. Surface it in ONE window: the one showing that workspace,
    // else the most recent. Deduped because every window relays it.
    const description = typeof evt.description === 'string' ? evt.description : '';
    const wsId = evt.workspace_agent_id ? String(evt.workspace_agent_id) : '';
    if (isDuplicateShellEvent('open_help:' + wsId + ':' + description)) return;
    const target = (wsId && mostRecentBundleForWorkspace(wsId)) || getMostRecentWindow();
    if (target && !target.window.isDestroyed() && !target.window.webContents.isDestroyed()) {
      target.window.webContents.send('open-overlay', { kind: 'help', workspace: wsId, description });
    }
  }
}

// The frame types main acts on; anything else is dropped before dispatch.
// discovery_health is deliberately absent: a dead consumer is surfaced by the
// SPA's own band now, so main has nothing to do with it. focus_window is
// likewise absent: the request popup only opens on an explicit click, so
// nothing asks main to raise a window on its behalf.
const KNOWN_SHELL_EVENT_TYPES = new Set([
  'workspaces',
  'health',
  'workspace_stopped',
  'open_help',
  'notifications_count',
]);

// Only the SPA page itself may drive window management: the sender must be a
// window main created AND the sending frame's origin must be the app server
// main launched. The workspace iframe and its nested service frames share the
// webContents but host untrusted content; before the collapse this state
// arrived on a main-owned stream, and the origin check restores that trust
// property. Returns the sender's bundle when trusted, else null.
function trustedShellEventSenderBundle(event) {
  const bundle = getBundleFromEvent(event);
  if (!bundle || !backendBaseUrl) return null;
  const frame = event.senderFrame;
  if (!frame) return null;
  try {
    return new URL(frame.url).origin === new URL(backendBaseUrl).origin ? bundle : null;
  } catch {
    return null;
  }
}

// The workspace shell's client id, one per shell hostname whichever window,
// popout or partition shows it (shell-client-ids.js), asked synchronously by
// the preload of the shell's frame.
const shellClientIds = createShellClientIds(paths.getStateDir(), {
  mintClientId: () => crypto.randomUUID(),
  warn: (message) => console.warn(message),
});

function shellClientIdForSender(event, reportedId) {
  const isTrustedPage = (page) => trustedShellEventSenderBundle({ sender: event.sender, senderFrame: page }) !== null;
  const hostname = askingShellHostname(event.senderFrame, event.sender.mainFrame, isTrustedPage);
  return hostname === null ? null : shellClientIds.clientIdFor(hostname, reportedId);
}

ipcMain.on('shell-client-id', (event, reportedId) => {
  // The asking frame is blocked until a value is returned, so every path sets one.
  let clientId = null;
  try {
    clientId = shellClientIdForSender(event, reportedId);
  } catch (err) {
    console.warn('[shell-client-id] could not answer a frame:', err);
  } finally {
    event.returnValue = clientId;
  }
});

// CLEANUP: remove with legacy-shell-client-ids.js (see its header).
// Read once, before the first route lands any workspace frame.
const LEGACY_SHELL_CLIENT_ID_IMPORT_TIMEOUT_MS = 15000;
let legacyShellClientIdImport = null;

function importLegacyShellClientIds() {
  if (legacyShellClientIdImport === null) {
    legacyShellClientIdImport = runLegacyShellClientIdImportOnce().catch((err) => {
      console.warn('[shell-client-id] could not import the default session\'s client ids, and will not try again:', err);
    });
  }
  return legacyShellClientIdImport;
}

async function runLegacyShellClientIdImportOnce() {
  // Here rather than at load: main.js loads in a second launch too, before it
  // finds the single-instance lock taken, and the running app's copy is open.
  const stateDir = paths.getStateDir();
  const result = await runLegacyShellClientIdImport({
    store: shellClientIds,
    stateDir,
    serviceMapPath: path.join(paths.getMngrHostDir(), 'plugin', 'forward', 'service_map.json'),
    forwardPort: currentForwardPort(),
    readLegacyShellClientIds: (origins) => readLegacyShellClientIds({ stateDir, origins, timeoutMs: LEGACY_SHELL_CLIENT_ID_IMPORT_TIMEOUT_MS }),
  });
  if (result === null) return;
  const { importedIdsByHostname, originCount } = result;
  console.log(`[shell-client-id] imported ${importedIdsByHostname.size} shell client ids from the default session (${originCount} candidate origins)`);
}

ipcMain.on('shell-event', (event, evt) => {
  try {
    const senderBundle = trustedShellEventSenderBundle(event);
    if (!senderBundle) {
      console.warn('[shell-event] dropped an event from an untrusted sender frame');
      return;
    }
    if (!evt || typeof evt.type !== 'string' || !KNOWN_SHELL_EVENT_TYPES.has(evt.type)) {
      console.warn('[shell-event] dropped a malformed or unknown event');
      return;
    }
    handleShellEvent(evt, senderBundle);
  } catch (err) {
    console.warn('[shell-event] handler failed:', err);
  }
});

// The window's page mounted a workspace frame (or unmounted it), and whether
// that workspace announced it opens links and custom-scheme links:
// `{ workspaceId, opensLinks, opensCustomSchemeLinks }`, or null for none.
// Only the trusted SPA page may say so.
ipcMain.on('workspace-link-handling', (event, report) => {
  if (!trustedShellEventSenderBundle(event)) {
    console.warn('[link-routing] dropped a mount report from an untrusted sender frame');
    return;
  }
  if (!linkRouter.recordMount(event.sender, report)) {
    console.warn('[link-routing] dropped a malformed mount report');
    return;
  }
  clientPermissionGate.mountChanged(event.sender);
});

// The window's page answered a client-permission prompt (see
// clientPermissionGate): `{ promptId, decision, isRemembered }`. Only the
// trusted SPA page may answer, and only the window that was asked.
ipcMain.on('client-permission-answer', (event, answer) => {
  if (!trustedShellEventSenderBundle(event)) {
    console.warn('[client-permissions] dropped a prompt answer from an untrusted sender frame');
    return;
  }
  clientPermissionGate.answer(answer, event.sender);
});

// A workspace asked for an external link no app of its own takes to open
// outside the app (minds:open-external, relayed by the window's page). Only
// the trusted SPA page may ask, and only for an external or custom-scheme URL.
ipcMain.on('open-external-link', (event, url) => {
  if (!trustedShellEventSenderBundle(event)) {
    console.warn('[link-routing] dropped an external link from an untrusted sender frame');
    return;
  }
  if (typeof url !== 'string' || !(isExternalUrl(url) || isCustomSchemeUrl(url))) {
    console.warn('[link-routing] dropped an external link that is not one:', url);
    return;
  }
  openExternal(url, event.sender, linkRouter.workspaceOf(event.sender)).catch((err) =>
    console.warn('[external-link] failed to open', url, err),
  );
});

const WORKSPACE_HTTP_TIMEOUT_MS = 10000;
const WORKSPACE_COMMAND_TIMEOUT_MS = 150000;

function getRunningWorkspaces() {
  return new Promise((resolve) => {
    if (!backendBaseUrl) {
      console.warn('[workspace-shutdown] no backend URL; cannot list running workspaces');
      resolve({ ok: false, running: [] });
      return;
    }
    let req;
    try {
      req = net.request({ url: backendBaseUrl + '/api/v1/desktop/running-workspaces', method: 'GET', useSessionCookies: true });
    } catch (e) {
      console.warn('[workspace-shutdown] failed to construct running-workspaces request:', e);
      resolve({ ok: false, running: [] });
      return;
    }
    let body = '';
    let settled = false;
    let statusOk = false;
    const settle = (value) => { if (!settled) { settled = true; resolve(value); } };
    const timer = setTimeout(() => {
      console.warn(`[workspace-shutdown] running-workspaces request timed out after ${WORKSPACE_HTTP_TIMEOUT_MS}ms`);
      try { req.abort(); } catch { /* noop */ }
      settle({ ok: false, running: [] });
    }, WORKSPACE_HTTP_TIMEOUT_MS);
    req.on('response', (response) => {
      statusOk = response.statusCode < 400;
      if (!statusOk) console.warn(`[workspace-shutdown] running-workspaces returned HTTP ${response.statusCode}`);
      response.on('data', (chunk) => { body += chunk.toString(); });
      response.on('end', () => {
        clearTimeout(timer);
        if (!statusOk) { settle({ ok: false, running: [] }); return; }
        try {
          const parsed = JSON.parse(body);
          settle({ ok: true, running: Array.isArray(parsed.running) ? parsed.running : [] });
        } catch (e) {
          console.warn('[workspace-shutdown] failed to parse running-workspaces response:', e);
          settle({ ok: false, running: [] });
        }
      });
      response.on('error', (err) => { console.warn('[workspace-shutdown] running-workspaces response error:', err); clearTimeout(timer); settle({ ok: false, running: [] }); });
    });
    req.on('error', (err) => { console.warn('[workspace-shutdown] running-workspaces request failed:', err); clearTimeout(timer); settle({ ok: false, running: [] }); });
    req.end();
  });
}

function postStopWorkspaceHosts(agentIds) {
  return new Promise((resolve) => {
    if (!backendBaseUrl || !agentIds || agentIds.length === 0) {
      console.warn('[workspace-shutdown] no backend URL or no agent ids; cannot bulk-stop workspaces');
      resolve({ ok: false, stillRunning: [] });
      return;
    }
    const query = agentIds.map((id) => 'agent_id=' + encodeURIComponent(id)).join('&');
    let req;
    try {
      req = net.request({ url: `${backendBaseUrl}/api/v1/desktop/stop-hosts?${query}`, method: 'POST', useSessionCookies: true });
    } catch (e) {
      console.warn('[workspace-shutdown] failed to construct bulk-stop request:', e);
      resolve({ ok: false, stillRunning: [] });
      return;
    }
    let body = '';
    let settled = false;
    let statusOk = false;
    const settle = (value) => { if (!settled) { settled = true; resolve(value); } };
    const timer = setTimeout(() => {
      console.warn(`[workspace-shutdown] bulk-stop request timed out after ${WORKSPACE_COMMAND_TIMEOUT_MS}ms`);
      try { req.abort(); } catch { /* noop */ }
      settle({ ok: false, stillRunning: [] });
    }, WORKSPACE_COMMAND_TIMEOUT_MS);
    req.on('response', (response) => {
      statusOk = response.statusCode < 400;
      if (!statusOk) console.warn(`[workspace-shutdown] bulk-stop returned HTTP ${response.statusCode}`);
      response.on('data', (chunk) => { body += chunk.toString(); });
      response.on('end', () => {
        clearTimeout(timer);
        if (!statusOk) { settle({ ok: false, stillRunning: [] }); return; }
        try {
          const parsed = JSON.parse(body);
          settle({ ok: true, stillRunning: Array.isArray(parsed.still_running) ? parsed.still_running : [] });
        } catch (e) {
          console.warn('[workspace-shutdown] failed to parse bulk-stop response:', e);
          settle({ ok: false, stillRunning: [] });
        }
      });
      response.on('error', (err) => { console.warn('[workspace-shutdown] bulk-stop response error:', err); clearTimeout(timer); settle({ ok: false, stillRunning: [] }); });
    });
    req.on('error', (err) => { console.warn('[workspace-shutdown] bulk-stop request failed:', err); clearTimeout(timer); settle({ ok: false, stillRunning: [] }); });
    req.end();
  });
}

function postStopStateContainer() {
  return new Promise((resolve) => {
    if (!backendBaseUrl) {
      console.warn('[workspace-shutdown] no backend URL; cannot stop state container');
      resolve();
      return;
    }
    let req;
    try {
      req = net.request({ url: backendBaseUrl + '/api/v1/desktop/state-container/stop', method: 'POST', useSessionCookies: true });
    } catch (e) {
      console.warn('[workspace-shutdown] failed to construct stop-state-container request:', e);
      resolve();
      return;
    }
    let settled = false;
    const settle = () => { if (!settled) { settled = true; resolve(); } };
    const timer = setTimeout(() => {
      console.warn(`[workspace-shutdown] stop-state-container request timed out after ${WORKSPACE_COMMAND_TIMEOUT_MS}ms`);
      try { req.abort(); } catch { /* noop */ }
      settle();
    }, WORKSPACE_COMMAND_TIMEOUT_MS);
    req.on('response', (response) => {
      if (response.statusCode >= 400) console.warn(`[workspace-shutdown] stop-state-container returned HTTP ${response.statusCode}`);
      response.on('data', () => {});
      response.on('end', () => { clearTimeout(timer); settle(); });
      response.on('error', (err) => { console.warn('[workspace-shutdown] stop-state-container response error:', err); clearTimeout(timer); settle(); });
    });
    req.on('error', (err) => { console.warn('[workspace-shutdown] stop-state-container request failed:', err); clearTimeout(timer); settle(); });
    req.end();
  });
}

/**
 * A quit-time question, owned by the window it is about.
 *
 * Owned, the dialog stays above that window whatever brings the window
 * forward meanwhile (another launch of the app, a notification click);
 * unowned, one such raise hides it, and a quit that is waiting on it looks
 * like a hang. The window is brought forward first: an owned dialog is
 * attached to its window (a sheet on macOS), so one attached to a minimized
 * or hidden window would be just as invisible. With no window left there is
 * nothing to own it.
 */
function showQuitPrompt(options) {
  // Any window can own it, a popout included: with the last main window
  // closed the popouts are what is on screen.
  const bundle = getMostRecentWindow({ includePopouts: true });
  if (!bundle) return dialog.showMessageBox(options);
  focusBundle(bundle);
  return dialog.showMessageBox(bundle.window, options);
}

async function stopAllWorkspacesThenDecide(running) {
  let remaining = running;
  while (true) {
    updateQuittingStatus(remaining.length === 1 ? 'Stopping 1 workspace…' : `Stopping ${remaining.length} workspaces…`);
    const stopIds = remaining.map((workspace) => workspace.id);
    console.log('[workspace-shutdown] posting bulk stop for', JSON.stringify(stopIds));
    const { ok, stillRunning } = await postStopWorkspaceHosts(stopIds);
    console.log(`[workspace-shutdown] bulk stop result: ok=${ok} stillRunning=${JSON.stringify(stillRunning)}`);
    if (ok && stillRunning.length === 0) {
      await postStopStateContainer();
      return true;
    }
    const blocked = stillRunning.length > 0 ? stillRunning : remaining;
    const names = blocked.map((workspace) => workspace.name).join(', ');
    const buttons = ['Cancel quit', 'Quit anyway', 'Retry'];
    console.log('[workspace-shutdown] prompt: could not stop', JSON.stringify(blocked.map((workspace) => workspace.id)));
    const { response } = await showQuitPrompt({
      type: 'warning',
      buttons,
      defaultId: 2,
      cancelId: 0,
      message: blocked.length === 1 ? 'A workspace could not be stopped' : 'Some workspaces could not be stopped',
      detail: `${names}\n\nRetry stopping them, quit anyway (they keep running and using resources), or cancel and stay open.`,
    });
    console.log(`[workspace-shutdown] prompt: user chose ${buttons[response]} (response=${response})`);
    if (response === 0) return false;
    if (response === 1) return true;
    remaining = blocked;
  }
}

async function promptWorkspaceShutdown() {
  if (!getBackendProcess() || !backendBaseUrl) return { proceed: true, stop: false, running: [] };
  const { ok, running } = await getRunningWorkspaces();
  if (!ok) {
    const buttons = ['Cancel', 'Quit anyway'];
    console.log('[workspace-shutdown] prompt: could not check for running workspaces');
    const { response } = await showQuitPrompt({
      type: 'warning',
      buttons,
      defaultId: 1,
      cancelId: 0,
      message: 'Could not check for running workspaces',
      detail: 'Any workspaces still running on this computer would keep using its resources. '
        + 'Quit anyway (they may keep running in the background), or cancel and stay open.',
    });
    console.log(`[workspace-shutdown] prompt: user chose ${buttons[response]} (response=${response})`);
    if (response === 0) return { proceed: false, stop: false, running: [] };
    return { proceed: true, stop: false, running: [] };
  }
  console.log('[workspace-shutdown] prompt: running workspaces =', JSON.stringify(running));
  if (running.length === 0) return { proceed: true, stop: false, running: [] };
  const names = running.map((workspace) => workspace.name).join(', ');
  // No "leave running" choice: the app's latchkey forward (the gateway the
  // workspaces' agents reach their credentials through) stops with the app,
  // so a workspace left running would keep using the computer's resources
  // while its agents can no longer work.
  const { response } = await showQuitPrompt({
    type: 'warning',
    buttons: ['Cancel', 'Quit and stop workspaces'],
    defaultId: 1,
    cancelId: 0,
    message: running.length === 1
      ? 'Quitting will stop the workspace running on this computer'
      : `Quitting will stop the ${running.length} workspaces running on this computer`,
    detail: `${names}\n\nStopping them pauses their agents and makes their services inaccessible `
      + 'until you open Imbue Studio and start them again (your data is preserved).',
  });
  console.log(`[workspace-shutdown] prompt: user chose ${['Cancel', 'Quit and stop workspaces'][response]} (response=${response})`);
  if (response === 0) return { proceed: false, stop: false, running: [] };
  return { proceed: true, stop: true, running };
}

function fetchAppStatus(timeoutMs = 25000) {
  // One GET to /ui/api/app-status to learn auth status, the restore inputs
  // (is_onboarding_complete, workspace_count, restorable ids), and whether
  // the error-reporting consent screen still needs answering. See the startup
  // sequence for how the result routes the cold-start landing screen.
  return new Promise((resolve) => {
    if (!backendBaseUrl) {
      resolve(null);
      return;
    }
    let done = false;
    let req;
    const finish = (value) => {
      if (done) return;
      done = true;
      if (req) {
        try { req.abort(); } catch { /* noop */ }
      }
      resolve(value);
    };
    const timer = setTimeout(() => finish(null), timeoutMs);
    try {
      req = net.request({
        url: backendBaseUrl + '/ui/api/app-status',
        method: 'GET',
        useSessionCookies: true,
      });
    } catch {
      clearTimeout(timer);
      resolve(null);
      return;
    }
    let body = '';
    req.on('response', (response) => {
      if (response.statusCode !== 200) {
        response.on('data', () => {});
        response.on('end', () => { clearTimeout(timer); finish(null); });
        response.on('error', () => { clearTimeout(timer); finish(null); });
        return;
      }
      response.on('data', (chunk) => { body += chunk.toString(); });
      response.on('end', () => {
        clearTimeout(timer);
        try {
          const parsed = JSON.parse(body);
          finish({
            authenticated: !!parsed.is_authenticated,
            // Absent on a backend that predates the flag: such a backend has
            // no start flow to route to either.
            isOnboardingComplete: parsed.is_onboarding_complete !== false,
            workspaceCount: typeof parsed.workspace_count === 'number' ? parsed.workspace_count : 0,
            restorableWorkspaceIds: Array.isArray(parsed.restorable_workspace_ids)
              ? parsed.restorable_workspace_ids.map(String)
              : [],
            needsErrorReportingConsent: !!parsed.needs_error_reporting_consent,
          });
        } catch {
          finish(null);
        }
      });
      response.on('error', () => { clearTimeout(timer); finish(null); });
    });
    req.on('error', () => { clearTimeout(timer); finish(null); });
    req.end();
  });
}

// The schemes the running bundle's own Info.plist declares: what a macOS dev
// run may register (see protocolClientRegistrations).
function runningBundleUrlSchemes() {
  if (process.platform !== 'darwin' || !process.defaultApp) return new Set();
  const infoPlistPath = path.join(path.dirname(process.execPath), '..', 'Info.plist');
  try {
    return declaredUrlSchemes(fs.readFileSync(infoPlistPath, 'utf-8'));
  } catch (err) {
    console.warn(`[deeplink] could not read ${infoPlistPath}, so registering no url schemes: ${err.message}`);
    return new Set();
  }
}

for (const registration of protocolClientRegistrations({
  isDefaultApp: Boolean(process.defaultApp),
  platform: process.platform,
  execPath: process.execPath,
  appPath: process.argv.length >= 2 ? path.resolve(process.argv[1]) : null,
  bundleSchemes: runningBundleUrlSchemes(),
})) {
  app.setAsDefaultProtocolClient(...registration);
}

app.on('open-url', (event, url) => {
  event.preventDefault();
  handleDeeplink(url);
});

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', (_event, argv) => {
    const url = extractDeeplinkUrlFromArgv(argv || []);
    const action = decideSecondInstanceAction({
      hasDeeplinkUrl: url !== null,
      isBackgroundLaunch: isBackgroundLaunch(argv || []),
    });
    if (action === 'deeplink') {
      handleDeeplink(url);
      return;
    }
    if (action === 'ignore') {
      // An agent ran the recorded background launch while the app was already
      // up: it wanted the API, which it has, and must not get a window popped
      // over the user's work.
      console.log('[lifecycle] second launch with --background while running; nothing to do');
      return;
    }
    // Launching the app again brings the app forward, so focus the window it
    // has -- even mid-quit, where openOrFocusWindow() would do nothing. With
    // none open there is nothing to focus, so reopen the app rather than
    // dropping the launch.
    const mru = getMostRecentWindow({ includePopouts: true });
    if (mru) focusBundle(mru);
    else openOrFocusWindow({ isReopen: true });
  });
  const coldStartDeeplinkUrl = extractDeeplinkUrlFromArgv(process.argv);
  if (coldStartDeeplinkUrl) handleDeeplink(coldStartDeeplinkUrl);
  app.whenReady().then(onReady);
}

/**
 * Register the running AppImage with the desktop: a menu entry, its icon, and
 * the deeplink scheme handlers, none of which an AppImage gets from an
 * installer. Runs on every packaged Linux launch that has `APPIMAGE` set (the
 * AppImage runtime's name for the file being run), so the entry follows the
 * file after an in-place update renames it. Best effort throughout: a failure
 * leaves the app without a menu entry, which is the state it started in.
 */
function registerAppImageDesktopEntry() {
  if (process.platform !== 'linux' || !app.isPackaged) return;
  const appImagePath = process.env.APPIMAGE;
  if (!appImagePath) return;
  const { applicationsDir, desktopEntryPath, iconPath } = desktopEntryPaths({
    homeDir: app.getPath('home'),
    xdgDataHome: process.env.XDG_DATA_HOME,
  });
  try {
    fs.mkdirSync(applicationsDir, { recursive: true });
    fs.mkdirSync(path.dirname(iconPath), { recursive: true });
    const iconSourcePath = path.join(__dirname, 'assets', 'icon-linux.png');
    const icon = nativeImage.createFromPath(iconSourcePath);
    // createFromPath answers an unreadable file with an empty image rather
    // than an error, which would otherwise be written out as an empty PNG.
    if (icon.isEmpty()) throw new Error(`could not read the icon at ${iconSourcePath}`);
    fs.writeFileSync(iconPath, icon.resize({ width: ICON_PIXEL_SIZE, height: ICON_PIXEL_SIZE }).toPNG());
    fs.writeFileSync(
      desktopEntryPath,
      renderDesktopEntry({ appImagePath, productName: app.name, displayName: PRODUCT_DISPLAY_NAME }),
    );
    console.log(`[desktop-entry] wrote ${desktopEntryPath} for ${appImagePath}`);
  } catch (err) {
    console.warn(`[desktop-entry] could not write the AppImage desktop entry: ${err.message}`);
    return;
  }
  // The database refresh is what makes the menu entry appear without a
  // re-login; the mime default is what routes deeplinks here. Either tool
  // may be absent on a minimal desktop, which is not worth an error.
  for (const [command, args] of [
    ['update-desktop-database', [applicationsDir]],
    ['xdg-mime', ['default', DESKTOP_ENTRY_FILENAME, ...SCHEME_MIME_TYPES]],
  ]) {
    execFile(command, args, (err) => {
      if (err) console.warn(`[desktop-entry] ${command} failed: ${err.message}`);
    });
  }
}

// This launch's version against the previous one's, recorded once at ready
// (before this session writes any state of its own, which `hasRunBefore` reads).
let launchVersionChange = { previousVersion: null, isFirstLaunchAfterUpdate: false };

async function onReady() {
  // Before the first window, so the trace has the page's load in it.
  if (profilePath !== null) await startChromiumTracing();
  launchVersionChange = launchVersion.recordLaunchVersion(paths.getStateDir(), app.getVersion(), {
    hasRunBefore: fs.existsSync(getSessionStatePath()),
  });
  // Route the links every WebContents the app ever creates opens, by the rule
  // in ./link-routing, and keep its WebRTC from signalling a local address.
  app.on('web-contents-created', (_event, contents) => {
    linkRouter.install(contents);
    contents.setWebRTCIPHandlingPolicy('default_public_interface_only');
    contents.on('destroyed', () => clientPermissionGate.forgetWebContents(contents));
  });
  registerAppImageDesktopEntry();
  installApplicationMenu();
  installPermissionHandlers();
  installDockMenu();
  installDevDockIcon();
  installTray();
  if (isBackgroundStart) {
    console.log('[lifecycle] background start: running the backend and the tray with no window');
    // Hidden before any window could exist, so an agent-started app never
    // flashes a dock icon the user did not ask for.
    syncDockIcon();
  }
  powerMonitor.on('suspend', () => crashAnnotations.recordMainEvent('power-suspend'));
  powerMonitor.on('resume', () => {
    crashAnnotations.recordMainEvent('power-resume');
    repaintAllWindowsAfterWake('resume');
  });
  powerMonitor.on('unlock-screen', () => {
    crashAnnotations.recordMainEvent('power-unlock-screen');
    repaintAllWindowsAfterWake('unlock-screen');
    relayScreenLockToAllWindows(false);
  });
  // Relayed so each window's client_state carries it: the backend's banner
  // gate stops trusting focus, and watched chats, while the screen is locked.
  powerMonitor.on('lock-screen', () => {
    crashAnnotations.recordMainEvent('power-lock-screen');
    relayScreenLockToAllWindows(true);
  });

  // A background start opens no window: the startup sequence runs without
  // one, the session cookie is still set, and the first-window route is
  // held for whichever window is asked for first (see startBackendWithRetry).
  initialBundle = isBackgroundStart ? null : createBundle({ accountId: savedLaunchAccountId() });
  if (initialBundle !== null) sizeFromSavedSession(initialBundle);
  // Replayed after the startup window is decided, so it opens one only when
  // there is none (a background start).
  if (isActivateDeferredUntilReady) {
    isActivateDeferredUntilReady = false;
    handleActivate();
  }
  updater.init({
    onStatus: (status) => {
      crashAnnotations.recordMainEvent(`updater-${status.type}`);
      broadcastUpdateStatus(status);
    },
  });
  annotateMemory();
  setInterval(annotateMemory, MEMORY_ANNOTATION_INTERVAL_MS);
  // CLEANUP: remove alongside electron/legacy-name-cleanup.js once the Imbue
  // Studio build has been on stable long enough for installs to have launched
  // once (specs/imbue-studio-rename/05_cleanup.md).
  // A dev run shares the machine with an installed app, whose directories these
  // would be. Deferred so the delete cannot hold up the first window.
  if (app.isPackaged) {
    setImmediate(removeLegacyNameDirs);
  }
  await runStartupSequence(initialBundle);
}

// Refresh the crashpad memory annotation (see electron/crash-annotations.js).
// macOS's memory-pressure level is not exposed to Electron apps, so the
// system's free memory stands in for it. Runs on a timer, so it must never
// throw: a failure is logged and the previous reading stays in place.
function annotateMemory() {
  try {
    crashAnnotations.recordMemory(app.getAppMetrics(), process.getSystemMemoryInfo());
  } catch (err) {
    console.warn(`[crash-annotations] could not read memory metrics: ${err.message || err}`);
  }
}

function broadcastUpdateStatus(status) {
  for (const bundle of bundles) {
    if (!bundle.window.isDestroyed() && !bundle.window.webContents.isDestroyed()) {
      bundle.window.webContents.send('update-status', status);
    }
  }
}

/**
 * The menu bar's "Check for Updates...".
 *
 * Opens the panel and runs a check, rather than answering in dialogs of its
 * own: the panel already reports the result, the version each channel serves,
 * and when the check ran. Two surfaces answering the same question is how they
 * drift apart.
 */
async function triggerUpdateCheck() {
  const target = getMostRecentWindow();
  if (target) {
    focusBundle(target);
    navigateBundle(target, '/settings?section=updates');
  }
  await updater.check();
}

function installApplicationMenu() {
  if (!isMac || process.env.MINDS_HIDE_MENU === '1') {
    Menu.setApplicationMenu(null);
    appMenuInstalled = false;
    return;
  }
  appMenuInstalled = true;
  const template = [
    {
      label: PRODUCT_DISPLAY_NAME,
      submenu: [
        { role: 'about' },
        { type: 'separator' },
        { label: 'Check for Updates...', click: triggerUpdateCheck },
        { type: 'separator' },
        { role: 'services' },
        { type: 'separator' },
        { role: 'hide' },
        { role: 'hideOthers' },
        { role: 'unhide' },
        { type: 'separator' },
        { role: 'quit' },
      ],
    },
    {
      label: 'File',
      submenu: [
        {
          label: 'New Window',
          accelerator: 'CmdOrCtrl+N',
          click: () => openOrFocusWindow(),
        },
        { type: 'separator' },
        {
          // Deliberately NO Cmd+W accelerator: inside a workspace the desktop
          // closes its focused window with it (via the embed contract).
          label: 'Close Window',
          click: () => {
            const target = getMostRecentWindow({ includePopouts: true });
            if (target && !target.window.isDestroyed()) target.window.close();
          },
        },
      ],
    },
    { role: 'editMenu' },
    {
      label: 'View',
      submenu: [
        {
          label: 'Toggle Developer Tools',
          accelerator: 'Alt+Cmd+I',
          click: () => {
            const bundle = getMostRecentWindow({ includePopouts: true });
            if (!bundle || bundle.window.isDestroyed()) return;
            if (!bundle.window.webContents.isDestroyed()) {
              bundle.window.webContents.toggleDevTools();
            }
          },
        },
        { type: 'separator' },
        { role: 'resetZoom' },
        { role: 'zoomIn' },
        { role: 'zoomOut' },
        { type: 'separator' },
        { role: 'togglefullscreen' },
      ],
    },
    { role: 'windowMenu' },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function installDockMenu() {
  if (!isMac || !app.dock) return;
  app.dock.setMenu(Menu.buildFromTemplate([
    {
      label: 'New Window',
      click: () => openOrFocusWindow(),
    },
  ]));
}

function installDevDockIcon() {
  if (app.isPackaged || !isMac || !app.dock) return;
  const devIcon = nativeImage.createFromPath(path.join(__dirname, 'assets', 'icon-dev.png'));
  if (!devIcon.isEmpty()) app.dock.setIcon(devIcon);
}

// Whether this tier shows as the product or as a development variant: every
// tier but production gets the dev icon and its name in the tray, so a
// production app and a dev app side by side read as two things.
function isProductionTier() {
  try {
    return paths.getTier() === 'production';
  } catch (err) {
    console.warn('[tray] could not resolve the tier:', err.message);
    return true;
  }
}

// The macOS dock icon follows the windows (see shouldShowDockIcon): shown when
// a window is about to open or is open, hidden once none is. Hiding leaves the
// app running behind the tray; showing again before a window opens is what
// makes that window a regular, focusable one. Re-applied after each show, since
// a dock icon set on a hidden dock entry does not survive the round trip.
function syncDockIcon({ isWindowAboutToOpen = false } = {}) {
  if (!isMac || !app.dock) return;
  const hasLiveWindow = isWindowAboutToOpen || getMostRecentWindow({ includePopouts: true }) != null;
  const shouldShow = shouldShowDockIcon({ isMac, hasLiveWindow });
  if (shouldShow === app.dock.isVisible()) return;
  if (shouldShow) {
    app.dock.show().then(() => installDevDockIcon()).catch((err) => {
      console.warn('[lifecycle] could not show the dock icon:', err.message);
    });
  } else {
    app.dock.hide();
  }
}

// Held for the app's lifetime: a Tray with no reference is collected, and its
// icon disappears.
let tray = null;

// The tray icon the platform draws legibly, the product icon on production
// and a development variant on every other tier. On macOS a single-color
// template image, which the menu bar tints to match its appearance like every
// other menu bar item (its @2x sibling loads alongside it, so it is not
// resized). Elsewhere a small bitmap of the color icon, since a Linux panel has
// no template tinting.
function trayIconImage() {
  const isProduction = isProductionTier();
  const fileName = isMac
    ? (isProduction ? 'trayTemplate.png' : 'trayDevTemplate.png')
    : (isProduction ? 'icon-linux.png' : 'icon-dev.png');
  const image = nativeImage.createFromPath(path.join(__dirname, 'assets', fileName));
  if (image.isEmpty()) throw new Error(`could not read the tray icon at ${fileName}`);
  if (isMac) {
    image.setTemplateImage(true);
    return image;
  }
  // The launcher icons are 1024px; a panel wants about 22.
  return image.resize({ width: 22, height: 22 });
}

function trayTooltip() {
  return isProductionTier() ? PRODUCT_DISPLAY_NAME : `${PRODUCT_DISPLAY_NAME} (${paths.getTier()})`;
}

// The tray is the app's one persistent presence on every platform: it is where
// a user with no window open reopens one and where Quit lives. Best effort: a
// Linux desktop without an appindicator cannot show it, and the app runs on
// behind the single-instance lock (a relaunch of the shortcut activates it)
// with Ctrl+Q and the settings page's Quit still available from any window.
function installTray() {
  try {
    tray = new Tray(trayIconImage());
  } catch (err) {
    console.warn(`[tray] could not create the tray icon; the app runs without one: ${err.message}`);
    tray = null;
    return;
  }
  const versionLabel = isProductionTier()
    ? `${PRODUCT_DISPLAY_NAME} ${app.getVersion()}`
    : `${PRODUCT_DISPLAY_NAME} ${app.getVersion()} (${paths.getTier()})`;
  tray.setToolTip(trayTooltip());
  tray.setContextMenu(Menu.buildFromTemplate([
    {
      label: `Open ${PRODUCT_DISPLAY_NAME}`,
      click: () => openOrFocusWindow({ isReopen: true }),
    },
    { label: versionLabel, enabled: false },
    { type: 'separator' },
    {
      label: 'Quit',
      click: () => runQuitSequence(),
    },
  ]));
  // Off macOS a click opens the app where the desktop delivers it as an
  // activation (KDE on a single click, GNOME's AppIndicator extension only on
  // a double click, a single one opening the menu); macOS opens the menu on
  // any click.
  if (!isMac) {
    tray.on('click', () => openOrFocusWindow({ isReopen: true }));
  }
}

// ``bundle`` is null on a background start, which has no window to show the
// loading document in; everything after the document is window-independent.
async function runStartupSequence(bundle) {
  if (bundle !== null) {
    console.log('[startup] Loading shell.html...');
    bundle.isLoadingState = true;
    // Every launch plays it: the app has to start either way, and the film is
    // what the wait looks like. What a later launch skips is the lockup's travel
    // to the titlebar, which only means anything when the start flow is about to
    // hold the mark there -- see the park flag on startup-ready.
    bundle.introFinished = new Promise((resolve) => {
      bundle.resolveIntroFinished = resolve;
    });
    const loaded = bundle.window.webContents.loadFile(path.join(__dirname, 'shell.html'), { hash: 'intro' });
    bundle.loadingDocumentLoaded = loaded.catch(() => {});
    try {
      await loaded;
      console.log('[startup] shell.html loaded');
    } catch (err) {
      // Closing the window mid-load rejects the load. This sequence owns the
      // backend start and the session cookie, so it runs on without a window.
      console.warn('[startup] shell.html load did not finish:', err.message);
    }
  }

  await setUpEnvironmentThenStartBackend();
}

async function setUpEnvironmentThenStartBackend() {
  const envSetupStartedAt = Date.now();
  try {
    await runEnvSetup(
      (status) => broadcastStatusToLoadingWindows(status),
      (line) => broadcastStartupLogLine(line),
    );
    console.log(`[startup] env-setup finished in ${((Date.now() - envSetupStartedAt) / 1000).toFixed(1)}s`);
  } catch (err) {
    console.error('[startup] env-setup failed:', err.message);
    showErrorInAllWindows(setupFailureTakeover(err));
    return;
  }

  await startBackendWithRetry();
}

function sendToLoadingWindows(channel, payload) {
  for (const b of bundles) {
    if (b.window.isDestroyed()) continue;
    if (!b.isLoadingState) continue;
    if (!b.window.webContents.isDestroyed()) {
      b.window.webContents.send(channel, payload);
    }
  }
}

let latestLoadingStatus = null;

function broadcastStatusToLoadingWindows(status) {
  latestLoadingStatus = status;
  sendToLoadingWindows('status-update', status);
}

// An IPC send reaches only a document already listening, so a loading document
// that finishes loading after the latest status went out is sent it then.
function sendLatestLoadingStatusOnLoad(wc) {
  wc.once('did-finish-load', () => {
    if (!wc.isDestroyed() && latestLoadingStatus) wc.send('status-update', latestLoadingStatus);
  });
}

// One line of startup console output for the loading document's "Show
// details" log. Lines carrying a credential (a one-time login code, the
// forward tokens) never reach the page.
function broadcastStartupLogLine(line) {
  if (isSecretStartupLogLine(line)) return;
  sendToLoadingWindows('status-log-line', line);
}

// Where the app's first window -- or a reopen with no window open -- should
// land, from the backend's app-status and the saved session. Deliberately
// independent of having a window to put it in, and cheap enough to re-run:
// openStartupRoutedWindow calls it again when the route is claimed later, so a
// session restored well after launch reflects the workspaces that exist then
// rather than a snapshot from startup.
async function computeStartupRouting() {
  await importLegacyShellClientIds();
  const savedState = loadSessionState();
  const appStatus = await fetchAppStatus();
  const authenticated = appStatus && appStatus.authenticated;
  const isOnboardingComplete = !!(appStatus && appStatus.isOnboardingComplete);

  const restorableWorkspaceIds = (authenticated && appStatus.restorableWorkspaceIds) || [];
  const knownAgentIdsSet = restorableWorkspaceIds.length > 0
    ? new Set(restorableWorkspaceIds.map(String))
    : null;
  const restorable = authenticated
    ? filterRestorableUrls(savedState.windows, knownAgentIdsSet)
    : [];

  const workspaceCount = appStatus ? appStatus.workspaceCount : 0;
  const needsConsent = !!(appStatus && appStatus.needsErrorReportingConsent);
  const route = decideStartupRoute({
    authenticated,
    isOnboardingComplete,
    workspaceCount,
    restorableCount: restorable.length,
    needsConsent,
  });
  console.log(
    `[startup] route=${route} authenticated=${authenticated} isOnboardingComplete=${isOnboardingComplete} workspaceCount=${workspaceCount} restorableCount=${restorable.length} needsConsent=${needsConsent}`,
  );
  return { route, restorable, savedState };
}

// Land ``bundle`` on a computed startup route, opening the extra windows a
// multi-window session restore needs. ``boundsAlreadyApplied`` is set for a
// window already sized from the saved state's first entry, so its bounds are
// only re-applied when the route picked a different entry.
function applyStartupRouting(bundle, { route, restorable, savedState }, { boundsAlreadyApplied = false } = {}) {
  // The window is leaving the takeover for real content. Clearing the error
  // flag matters when this window IS the takeover a Retry restarted the backend
  // from (a first start that only succeeded on the retry lands here rather than
  // in reloadAllWindowsAfterRetry): while it is set, navigation bookkeeping,
  // session persistence, deeplink delivery and load-failure recovery are all
  // suppressed for the window.
  bundle.isErrorState = false;
  bundle.isLoadingState = false;
  // This IS the first-window route landing, so nothing is owed any more.
  isStartupRoutingPending = false;
  const wc = bundle.window.webContents;
  if (route === 'start') {
    wc.loadURL(backendBaseUrl + '/start').catch(() => {});
    return;
  }
  if (route === 'consent') {
    wc.loadURL(backendBaseUrl + '/consent').catch(() => {});
    return;
  }
  if (route === 'create') {
    wc.loadURL(backendBaseUrl + '/').catch(() => {});
    return;
  }
  // The launch window is a main window: it lands on the first main-window
  // entry, and every popout entry opens as a popout of its own below.
  const { first, rest } = splitRestoreEntries(restorable, isPopoutEntry);
  if (first) {
    if (!boundsAlreadyApplied || !isSameSavedWindow(first, launchWindowEntry(savedState.windows))) {
      restoreWindowBounds(bundle, first);
    }
    wc.loadURL(toRestoredContentUrl(first)).catch(() => {});
  } else {
    // Every restorable window is a popout (off macOS the app runs on with
    // only popouts open): the launch window has no saved page to return to.
    wc.loadURL(backendBaseUrl + '/').catch(() => {});
  }
  const restoredBundles = [];
  for (const entry of rest) {
    // Popouts outlive the main windows (they keep the app alive off macOS),
    // so this route can land with some of the saved popouts still open; a
    // second popout of the same window would be a duplicate.
    const popoutRoute = popoutEntryRoute(entry);
    if (popoutRoute && findPopoutBundle(popoutRoute.workspaceId, popoutRoute.windowId)) continue;
    // Likewise a main window for a workspace a window already open shows.
    const workspaceId = popoutRoute ? null : persistedEntryWorkspaceId(toAbsoluteUrl(entry.url));
    if (workspaceId && mostRecentBundleForWorkspace(workspaceId)) continue;
    const restored = openNewWindow(toRestoredContentUrl(entry), { showInactive: true });
    restoreWindowBounds(restored, entry);
    restoredBundles.push(restored);
  }
  // The windows already open before the route landed keep their place behind
  // the restored ones: mruWindows is also what saveSessionState records.
  const alreadyOpen = mruWindows.filter(
    (b) => b !== bundle && !restoredBundles.includes(b) && !b.window.isDestroyed(),
  );
  mruWindows.length = 0;
  mruWindows.push(bundle, ...restoredBundles, ...alreadyOpen);
  const raiseFirst = () => {
    if (!bundle.window.isDestroyed()) bundle.window.focus();
  };
  for (const restored of restoredBundles) {
    if (restored.window.isVisible()) raiseFirst();
    else restored.window.once('show', raiseFirst);
  }
}

async function startBackendWithRetry() {
  broadcastStatusToLoadingWindows(`Starting ${PRODUCT_DISPLAY_NAME}...`);

  try {
    const { port, sessionPreauthCookie } = await startBackend(
      (status) => broadcastStatusToLoadingWindows(status),
      (event) => (event.event === 'notification_read' ? handleNotificationRead(event) : handleNotification(event)),
      (event) => handleAuthEvent(event),
      (event) => handleMngrForwardStarted(event),
      (line) => broadcastStartupLogLine(line),
      { profilePath },
    );

    // `localhost` (not `127.0.0.1`) so the auth cookie, issued with
    // `Domain=localhost`, is valid here.
    backendBaseUrl = `http://localhost:${port}`;

    console.log('[startup] Backend ready at', backendBaseUrl);
    // The backend is serving again, so any recorded failure is stale: a window
    // opened from here on gets the app, not a replay of the old error screen.
    lastErrorTakeover = null;

    const isFirstStart = !hasCompletedInitialStart;
    hasCompletedInitialStart = true;

    // Attached before the routing waits below (the session cookie, the app
    // status probe, and on a first launch the loading document's intro), so a
    // backend that dies during any of them is reported rather than missed.
    const proc = getBackendProcess();
    if (proc) {
      proc.on('exit', (code) => {
        // The direct child is `uv run`, which traps SIGTERM (forwarding it on)
        // and reports the backend's death as a plain exit status: a graceful
        // stop is 0, a backend killed out from under us is uv's nonzero 128+n.
        // So shutdown()'s SIGTERM on a quit or a retry arrives as 0, and the
        // one thing that arrives as null -- a real signal death -- is its
        // SIGKILL escalation, SIGKILL being the signal uv cannot trap. Not
        // airtight (any SIGKILL of uv reads the same), but treating that as a
        // crash would pop the error screen over an escalated teardown.
        if (code === 0 || code === null) return;
        console.error(
          `[backend] exited unexpectedly with code ${code} (${bundles.size} window(s) open)`,
        );
        // Deliberately NOT gated on there being a window. Recording the
        // takeover is what makes the crash recoverable: with none open it is
        // replayed into the next window the user opens, so they get the error
        // screen and its Retry instead of a fresh window loaded at the dead
        // port -- whose own Reload button only re-loads that same dead port.
        showErrorInAllWindows(crashTakeover(code, readLastLogLines(50)));
      });
    }

    if (isFirstStart) {
      // The first-window route is now owed. Marked BEFORE the awaits below so a
      // window requested while they run waits on the loading screen instead of
      // landing on home and being yanked off it a moment later.
      isStartupRoutingPending = true;
      isStartupRoutingBeingComputed = true;
      let routing;
      try {
        // Unconditional, and deliberately NOT inside the window guard below:
        // every window this backend run serves presents this cookie, so
        // skipping it because the startup window was closed strands the app
        // on /login for the rest of the run.
        await presetBackendSessionCookie(sessionPreauthCookie);
        routing = await computeStartupRouting();
      } finally {
        isStartupRoutingBeingComputed = false;
      }
      // Not necessarily the window startup began in: the user may have closed
      // that one and re-opened another (which is sitting on the loading
      // takeover waiting for exactly this).
      const isInitialAlive = initialBundle && !initialBundle.window.isDestroyed();
      const target = isInitialAlive ? initialBundle : getMostRecentWindow();
      if (target) {
        // A window opened while this ran may still be loading shell.html, and
        // the cue below is an IPC send: it reaches nothing until that document
        // has a listener.
        await target.loadingDocumentLoaded;
        // The loading document is holding on a settled mark with the loader
        // under it. This is its cue to leave, and whether to park on the way:
        // the lockup travels up to the titlebar only when the start flow is
        // about to hold it there, and otherwise the page simply reports itself
        // finished and waits to be painted over. Either way the route waits for
        // that rather than cutting the film short. A page nobody can see has no
        // film to wait out and reports itself finished at once.
        if (!target.window.isDestroyed()) {
          target.window.webContents.send('startup-ready', { park: routing.route === 'start' });
        }
        console.log(`[startup] route=${routing.route} resolved; waiting for the loading document's intro to finish`);
        await target.introFinished;
        if (lastErrorTakeover) {
          // The backend died while the route waited. The takeover owns the
          // window now; landing the route would paint the dead port over it.
          console.log('[startup] the backend failed before the route landed; leaving the error takeover up');
        } else if (!target.window.isDestroyed()) {
          applyStartupRouting(target, routing, { boundsAlreadyApplied: isInitialAlive });
        } else {
          console.log('[startup] the startup window closed before the route landed; holding the route for the next one');
        }
      } else {
        // Nothing is open at all. macOS keeps the app alive, so leave the route
        // owed rather than popping windows up unprompted a minute after the
        // user deliberately closed one: the next window they ask for is routed
        // (against a freshly computed session, not this stale one).
        console.log('[startup] no window survived startup; holding the route for the next one');
      }
    } else {
      await presetBackendSessionCookie(sessionPreauthCookie);
      if (lastErrorTakeover) {
        console.log('[startup] the backend failed before the windows reloaded; leaving the error takeover up');
      } else {
        reloadAllWindowsAfterRetry();
      }
    }

    flushPendingDeeplink();
  } catch (err) {
    showErrorInAllWindows(startFailureTakeover(err, readLastLogLines(50)));
  }
}

function handleDeeplink(rawUrl) {
  console.log(`[deeplink] received: ${String(rawUrl).slice(0, 256)}`);
  const mru = getMostRecentWindow();
  // A current error takeover counts as not-ready even with no window to read it
  // off: after a crash backendBaseUrl still names the dead port, and navigating
  // a window there is the failure this app's error screen exists to replace.
  if (
    !canApplyDeeplinks
    || !backendBaseUrl
    || lastErrorTakeover
    || (mru && (mru.isLoadingState || mru.isErrorState))
  ) {
    // Not ready to act on it yet: hold it for flushPendingDeeplink(). With no
    // window there is nothing to focus, so open one on whatever takeover
    // screen the app's state warrants instead of dropping the URL silently.
    pendingDeeplinkUrl = rawUrl;
    if (mru) focusBundle(mru);
    // A cold-start argv deeplink reaches here during module evaluation, before
    // app.whenReady() -- no BrowserWindow can be constructed yet, and none is
    // needed: onReady opens the startup window and flushPendingDeeplink()
    // applies the URL to it.
    else if (app.isReady()) openOrFocusWindow();
    return;
  }
  // A Template link always navigates to the SPA's Create from
  // Template page: it carries both legacy branches (create a new machine,
  // or add the Template to an existing one), so the old in-machine modal
  // variant is gone. An App link (the `install` host) navigates to the SPA's
  // install page the same way.
  const targetPath = deeplinkTargetPath(rawUrl);
  if (!mru) {
    // macOS hands a URL to an already-running app via application:openURLs:,
    // which need not fire 'activate', so nothing else will open a window for
    // it. A focus-only link (bare imbue-studio://, what the browser sign-in success
    // page's "Open app" uses) opens the home page: opening the app IS the
    // documented contract for it.
    //
    // An explicit deeplink outranks a first-window route still owed (the docs'
    // rule: a deeplink wins over the start flow), and settles it -- this
    // window is where the launch landed, so a later Cmd+N must not still pop
    // the restored session open.
    isStartupRoutingPending = false;
    openNewWindow(toAbsoluteUrl(targetPath || '/'));
    return;
  }
  focusBundle(mru);
  if (!targetPath) return;
  navigateBundle(mru, targetPath);
}

function flushPendingDeeplink() {
  canApplyDeeplinks = true;
  if (!pendingDeeplinkUrl) return;
  const url = pendingDeeplinkUrl;
  pendingDeeplinkUrl = null;
  handleDeeplink(url);
}

// Both native banners and the card/feed IPC enter here. Source is null for
// a native click; an in-app click can defer its local gesture to its renderer.
function openNotificationDestination(url, source = null, entry = null) {
  return routeNotificationClick(url ? toAbsoluteUrl(url) : null, source, {
    findWindow: mostRecentBundleForWorkspace,
    mostRecentWindow: getMostRecentWindow,
    showsWorkspace: (bundle) => !!heldWorkspaceIdOf(bundle),
    focus: focusBundleFromNotificationClick,
    navigate: navigateBundle,
    openWindow: (destination) => {
      if (!backendBaseUrl || lastErrorTakeover || isShuttingDown || isQuitSequenceRunning) {
        console.log('[notification] click opens no window: the backend is not serving or the app is quitting');
        return null;
      }
      const opened = openNewWindow(destination || backendBaseUrl + '/');
      focusBundleFromNotificationClick(opened);
      return opened;
    },
    openEntry: entry ? (target, { isNewWindow }) => {
      if (!isNewWindow && isOnBackendPage(target) && !target.window.webContents.isLoading()) {
        target.window.webContents.send('open-notification', entry);
        return;
      }
      // Keep the action until the page has registered its listener.
      target.pendingNotificationEntries.push(entry);
      if (!isNewWindow) navigateBundle(target, url || '/');
    } : undefined,
  });
}

// The banners the OS may still be showing, so reading a chat can take its down.
const liveBanners = createBannerRegistry();

// The backend's ``notification_read`` event: the chat's messages were read
// (someone is watching the chat), so its banners are old news.
function handleNotificationRead(event) {
  const chatAgentId = typeof event.chat_agent_id === 'string' ? event.chat_agent_id : '';
  const closedCount = liveBanners.closeChat(chatAgentId);
  if (closedCount > 0) console.log(`[notification] chat ${chatAgentId} was read: closed ${closedCount} banner(s)`);
}

function handleNotification(event) {
  const options = nativeNotificationOptionsFor(event, process.platform);
  const title = options.title;
  console.log(`[notification] received: title=${JSON.stringify(title)} subtitle=${JSON.stringify(event.subtitle || '')}`);
  if (!Notification.isSupported()) {
    // No JS-level "ask for permission" exists for Electron's native
    // Notification module -- macOS owns that decision entirely (System
    // Settings > Notifications) and never surfaces the verdict back to app
    // code. isSupported() is the one thing we CAN check: false means this
    // platform/session cannot show native notifications at all (e.g. no
    // Notification Center backend available), so show() would silently do
    // nothing. Log it so "notifications aren't working" is at least
    // distinguishable from "the OS declined to display it" (unobservable)
    // versus a real bug upstream of this point.
    console.warn('[notification] Notification.isSupported() is false -- the OS cannot show native notifications here; skipping .show()');
    return;
  }
  const notification = new Notification(options);
  // 'show' fires once the OS has actually presented the banner -- the one
  // signal that distinguishes "displayed" from "silently declined" (macOS
  // exposes no permission-check API to app code, so this is the closest
  // thing to a confirmation we get).
  notification.on('show', () => {
    crashAnnotations.recordMainEvent('notification-show');
    console.log(`[notification] shown by the OS: ${JSON.stringify(title)}`);
  });
  // A definitive OS-reported failure -- distinct from getting neither 'show'
  // nor 'failed' at all, which the generic hint after .show() below already
  // covers.
  notification.on('failed', () => {
    console.warn(`[notification] failed to display (OS-reported): ${JSON.stringify(title)}`);
  });
  notification.on('click', () => {
    crashAnnotations.recordMainEvent('notification-click');
    openNotificationDestination(event.url, null, event.entry);
  });
  liveBanners.remember(event.entry && event.entry.chat_agent_id, notification);
  notification.show();
  console.log(`[notification] .show() called for ${JSON.stringify(title)} -- if no banner appeared, check System Settings > Notifications for this app`);
}


// Open an OS settings URL, resolving to whether the OS took it.
function openExternalBestEffort(url) {
  return shell.openExternal(url).then(
    () => true,
    (err) => {
      console.warn('[os-settings] failed to open', url, err && err.message);
      return false;
    },
  );
}

// Linux has no cross-desktop-environment URI for this the way macOS has
// x-apple.systempreferences: -- ms-settings: (the previous fallback here) is
// a Windows-only scheme that does nothing on Linux, one of the two platforms
// this app commits to supporting (see CLAUDE.md). Try each desktop
// environment's own settings command in turn, GNOME first as the most
// common target, then KDE Plasma, resolving on the first one that actually
// launches. Spawned detached/unref'd rather than waited on to exit: these
// are GUI apps the reader may leave open for a while.
const LINUX_NOTIFICATION_SETTINGS_COMMANDS = [
  ['gnome-control-center', ['notifications']],
  ['systemsettings5', ['kcm_notifications']],
  // KDE dropped the "5" suffix from KF6-based tool binaries (see KDE's own
  // T14763), so Plasma 6 ships `systemsettings` rather than `systemsettings5`.
  // Tried after the Plasma 5 name so neither desktop's fallback regresses.
  ['systemsettings', ['kcm_notifications']],
];

function trySpawnDetached(command, args) {
  return new Promise((resolve) => {
    let settled = false;
    const settle = (ok) => {
      if (settled) return;
      settled = true;
      resolve(ok);
    };
    const child = spawn(command, args, { detached: true, stdio: 'ignore' });
    child.once('error', () => settle(false));
    child.once('spawn', () => {
      child.unref();
      settle(true);
    });
  });
}

async function openLinuxNotificationSettings() {
  for (const [command, args] of LINUX_NOTIFICATION_SETTINGS_COMMANDS) {
    if (await trySpawnDetached(command, args)) return true;
  }
  console.warn('[notification] no known Linux notification-settings command was found');
  return false;
}

// Open the OS's own notification-settings pane so the reader can flip the
// permission back on themselves after declining it -- no app can force a
// re-prompt once the OS has decided.
// Deliberately opens the general pane rather than deep-linking to this app's
// own row: on macOS, every locally-run unpackaged dev build shares one
// "com.github.Electron" identity in the OS's eyes (Electron.app's own
// Info.plist, regardless of which project's checkout is running), and a
// packaged build's real bundle id isn't available to look up here anyway.
ipcMain.handle('open-notification-settings', () => {
  if (isMac) return openExternalBestEffort('x-apple.systempreferences:com.apple.preference.notifications');
  if (process.platform === 'linux') return openLinuxNotificationSettings();
  return openExternalBestEffort('ms-settings:notifications');
});

// Open macOS's Full Disk Access list, where the user grants the app a look at
// Google Chrome's profile data for the browser-cookie import. No API or
// entitlement can ask for that permission: the user flips it by hand, and the
// grant takes effect once the app is relaunched.
ipcMain.handle('open-full-disk-access-settings', () => {
  if (!isMac) return false;
  return openExternalBestEffort('x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles');
});

// Trust the forward proxy's leaf certs for its loopback origins by the local
// CA that signed them (see forward-proxy-trust.js) in every prepared partition
// (a partition prepared later picks it up in preparePartition); every other
// origin keeps Chromium's default verification.
function trustForwardProxyCerts(caCertPath) {
  forwardProxyCaPath = caCertPath;
  for (const ses of [session.defaultSession, ...preparedSessionsByPartition.values()]) applyForwardProxyTrustTo(ses);
  console.log('[startup] Trusting the forward proxy\'s local CA for its loopback origins (HTTP/2 on)');
}

async function handleMngrForwardStarted(event) {
  const port = event.mngr_forward_port;
  const preauth = event.preauth_cookie;
  const caCertPath = event.ca_cert_path;
  if (!port || !preauth || !caCertPath) {
    console.warn('[startup] mngr_forward_started missing port, preauth_cookie or ca_cert_path:', event);
    return;
  }
  const url = `https://localhost:${port}`;
  mngrForwardBaseUrl = url;
  forwardPreauthCookie = preauth;
  if (typeof event.accounts_origin === 'string' && event.accounts_origin) accountsOrigin = event.accounts_origin;
  trustForwardProxyCerts(caCertPath);
  for (const ses of [session.defaultSession, ...preparedSessionsByPartition.values()]) {
    await applyForwardSessionCookieTo(ses);
  }
  console.log('[startup] mngr_forward_session cookie pre-set on', url);
}

function handleAuthEvent(event) {
  // auth_success needs nothing from the shell: sign-in happens on the hosted
  // browser page and the SPA's accounts channel frame carries the new identity
  // to every window, which advances whatever it was doing (the start flow's
  // account step, the accounts page) in place. A reload here would throw that
  // away.
  if (event.event === 'auth_required') {
    const mru = getMostRecentWindow();
    if (!mru) return;
    focusBundle(mru);
    if (backendBaseUrl) {
      // ``?web-login=1`` makes the SPA start the browser sign-in flow on
      // load, with the message rendered in its waiting modal.
      const authUrl = `${backendBaseUrl}/?web-login=1&web-login-message=` +
        encodeURIComponent('You need to sign in to Imbue in order to share');
      navigateBundle(mru, authUrl);
    }
  }
}

ipcMain.handle('get-display-zoom', () => currentDisplayZoomPercent());

// Settings > Display. Stores the preference, then applies it to every open
// window at once so the change is visible immediately everywhere.
ipcMain.handle('set-display-zoom', (_event, percent) => {
  const normalized = displayZoom.normalizeZoomPercent(percent);
  if (normalized === null) {
    throw new Error(`Unknown display zoom ${JSON.stringify(percent)}`);
  }
  displayZoom.writeZoomPercent(paths.getStateDir(), normalized);
  displayZoomPercent = normalized;
  applyDisplayZoomToAllWindows();
  return normalized;
});

ipcMain.handle('get-keyboard-shortcuts', () =>
  keyboardShortcuts.describeKeyboardShortcuts(currentWorkspaceSwitcherChord(), process.platform));

// Settings > Studio > Keyboard shortcuts. `value` is a chord, null for off, or
// "default". Stores the binding, then applies it at once and tells every
// window, so each one's hint follows.
ipcMain.handle('set-workspace-switcher-shortcut', (_event, value) => {
  const resolved = keyboardShortcuts.resolveWorkspaceSwitcherRequest(value, process.platform);
  if (resolved.rejection !== null) {
    throw new Error(resolved.rejection);
  }
  keyboardShortcuts.writeWorkspaceSwitcherChord(paths.getStateDir(), resolved.chord, process.platform);
  workspaceSwitcherBinding = { chord: resolved.chord };
  const shortcuts = keyboardShortcuts.describeKeyboardShortcuts(resolved.chord, process.platform);
  broadcastKeyboardShortcuts(shortcuts);
  return shortcuts;
});

// Resolves with the next chord pressed in the calling window ({ chord }), or
// { cancelled: true } when the capture ends without one: on Escape, on
// `cancel-shortcut-capture`, when the window loses focus, navigates or
// closes, and when the page asks for another.
ipcMain.handle('capture-shortcut-chord', (event) => {
  const bundle = getBundleFromEvent(event);
  if (!bundle) return { cancelled: true };
  return bundle.shortcutCapture.begin();
});

ipcMain.handle('cancel-shortcut-capture', (event) => {
  const bundle = getBundleFromEvent(event);
  if (bundle) bundle.shortcutCapture.cancel();
});

ipcMain.handle('get-launch-version-change', () => launchVersionChange);

ipcMain.handle('get-update-state', () => updater.describe());

// Returns what each channel currently serves, for the switch confirmation.
ipcMain.handle('peek-update-channels', () => updater.peekChannels());

ipcMain.handle('set-update-channel', async (_event, channel) => {
  await updater.setChannel(channel);
  return updater.describe();
});

ipcMain.handle('check-for-updates', async () => {
  await updater.check();
  return updater.describe();
});

// The install control on the update card and the Settings panel. Quits when
// the install goes through; when it does not (on a .deb, a cancelled password
// prompt) the failure travels as a payload rather than a rejection, because a
// rejected invoke reaches the renderer wrapped in Electron's "Error invoking
// remote method" text. The renderer says the sentence that fits `kind` and
// keeps the message for its details.
//
// After a successful install the quit is asked for on a later tick and can be
// cancelled at the running-workspaces prompt, leaving the app up with the
// package installed. The renderer holds its install control until this call
// settles, so it settles exactly then; when the quit goes ahead the app exits
// with the call still pending, which is the point.
ipcMain.handle('install-update', async () => {
  try {
    await updater.installNow();
  } catch (err) {
    return {
      error: String((err && err.message) || err),
      kind: err && err.code === INSTALL_NO_SIGNAL_CODE ? 'no-signal' : 'failed',
    };
  }
  await waitForQuitCancelled();
  return { error: null };
});

// Immersive mode, as the page reports it (electron/immersive-policy.js): the
// application-menu accelerators (Cmd+W, Cmd+N, F11 and the rest) stop firing
// for this window and its before-input-event relays go quiet, so every key
// reaches the fullscreen workspace frame. Fullscreen itself is the page's
// Fullscreen-API request, never a setFullScreen from here: the keyboard lock
// engages only on a Fullscreen-API fullscreen.
function setImmersiveFor(bundle, on) {
  const isOn = on === true;
  if (bundle.isImmersive === isOn) return;
  bundle.isImmersive = isOn;
  const wc = bundle.window.isDestroyed() ? null : bundle.window.webContents;
  if (wc && !wc.isDestroyed()) wc.setIgnoreMenuShortcuts(isOn);
  console.log(`[immersive] ${isOn ? 'on' : 'off'} (${bundle.kind} window)`);
}

// Sign a partition out of the accounts origin and of every share gateway it
// visited: the gateways' own session cookies carry the account the partition
// was signed in as, and would admit the next account as that one.
async function signPartitionOutOfSharedOrigins(ses) {
  try {
    await ses.clearStorageData({ origin: accountsOrigin, storages: ['cookies'] });
  } catch (err) {
    console.warn('[shared-with-me] could not sign the partition out of the accounts origin:', err);
  }
  let cookies;
  try {
    cookies = await ses.cookies.get({});
  } catch (err) {
    console.warn('[shared-with-me] could not read the partition cookies to sign it out of the shares:', err);
    return;
  }
  for (const removal of sharedCookieRemovals(cookies, sharedDomains)) {
    try {
      await ses.cookies.remove(removal.url, removal.name);
    } catch (err) {
      console.warn(`[shared-with-me] could not remove the ${removal.name} cookie of ${removal.url}:`, err);
    }
  }
}

ipcMain.on('set-immersive', (event, on) => {
  const bundle = getBundleFromEvent(event);
  if (!bundle || bundle.window.isDestroyed()) return;
  setImmersiveFor(bundle, on);
});

// Which permission requests a session grants (the default session too: no
// window uses it, but anything created outside a window must not be left
// unpoliced). Electron grants everything when no handler is installed; this
// keeps that and writes down the narrowings: fullscreen, keyboard lock and
// pointer lock go only to a page whose top-level origin is the chrome's own
// (the workspace frame's requests count, its top-level page being the
// chrome), so no Chrome lock prompt can appear inside the app; openExternal
// is refused so a page launching another app goes through the link router's
// ask-first opener; and a client permission (the microphone) is decided per
// workspace by clientPermissionGate. The session holds one handler, so all of
// them live here. The check handler answers the same way, so a page that
// asks whether it may before it requests hears one answer.
function installPermissionHandlers() {
  installPermissionHandlersOn(session.defaultSession);
  for (const ses of preparedSessionsByPartition.values()) installPermissionHandlersOn(ses);
}

ipcMain.on('bring-app-to-front', (event) => {
  const bundle = getBundleFromEvent(event);
  if (!bundle || bundle.window.isDestroyed()) return;
  // Logged either way: "the app did not come back after signing in" is
  // otherwise indistinguishable between the renderer never asking and the
  // raise being declined here.
  if (bundle.window.isFocused()) {
    console.log('[focus] bring-app-to-front: already focused, nothing to raise');
    return;
  }
  console.log('[focus] bring-app-to-front: raising the app');
  stealFocusAndFocusBundle(bundle);
});

ipcMain.handle('report-error', () => {
  try {
    const eventId = captureManualReport({
      message: lastErrorTakeover ? lastErrorTakeover.message : null,
      details: lastErrorTakeover ? lastErrorTakeover.details : null,
    });
    return { ok: Boolean(eventId), eventId: eventId || null };
  } catch (err) {
    console.error('[report-error] failed to capture manual report:', err && err.message);
    return { ok: false, eventId: null };
  }
});

// Pulled-out workspace windows (the pull-out-window spec).

// The popout's page settled its window (it reattached, or the window is no
// longer pulled out), so its OS close needs no handshake.
function settlePopout(bundle) {
  if (!isPopoutBundle(bundle)) return;
  bundle.popout.isReattachSettled = true;
  if (bundle.popout.reattachTimer !== null) {
    clearTimeout(bundle.popout.reattachTimer);
    bundle.popout.reattachTimer = null;
  }
}

// Close a popout with no reattach handshake: its window is back on the
// desktop, was never out, or has already been asked back.
function closePopoutWindow(bundle, reason) {
  if (bundle.window.isDestroyed()) return;
  stopFollowingCursor(bundle);
  settlePopout(bundle);
  console.log(`[popout] closing ${bundle.popout.windowId} of ${bundle.popout.workspaceId} (${reason})`);
  bundle.window.close();
}

// Ask a main window showing the popout's workspace to return the popout's
// window to the desktop at its kept frame. That window's shell is the desktop's one writer of
// the layout, so the return goes through it rather than the popout's own
// page whenever one is open. The popout closes once the window is reported
// back or after the wait, not only when its own page sees it back: that page
// may not have loaded yet.
function sendReattachAsk(target, bundle) {
  try {
    // Agent-scoped like the SPA's own ids: a restored popout carries the
    // host-scoped coordinate its persisted route was written with.
    target.window.webContents.send('reattach-popout-window', {
      workspaceId: toAgentScopedWorkspaceId(bundle.popout.workspaceId),
      windowId: bundle.popout.windowId,
    });
  } catch (err) {
    console.warn('[popout] could not ask the desktop window to take the window back:', err && err.message);
  }
}

// An OS close of a popout (its bar's close control included): the window
// goes back to the desktop first, through the most recent main window
// showing the workspace, else through the popout's own page (which then
// answers popout-reattached); the close goes on when that main window reports
// the window back (popout-window-returned), when the popout's page sees it
// back or answers, or after the wait. Answers whether the close must wait; a
// page that cannot be asked settles the popout instead, and the close goes on.
function requestPopoutReattach(bundle) {
  if (bundle.popout.reattachTimer !== null) return true;
  const wc = bundle.window.webContents;
  if (wc.isDestroyed() || !isOnBackendPage(bundle)) {
    settlePopout(bundle);
    return false;
  }
  const target = mostRecentBundleForWorkspace(bundle.popout.workspaceId);
  if (target) {
    sendReattachAsk(target, bundle);
  } else {
    try {
      wc.send('popout-reattach-request');
    } catch (err) {
      console.warn('[popout] could not ask the page to reattach:', err && err.message);
    }
  }
  armReattachTimeout(bundle);
  return true;
}

// A popout whose window is on its way back to the desktop closes after the
// wait if nothing confirmed the return first.
function armReattachTimeout(bundle) {
  if (bundle.popout.reattachTimer !== null) return;
  bundle.popout.reattachTimer = setTimeout(() => {
    bundle.popout.reattachTimer = null;
    closePopoutWindow(bundle, 'the return was not confirmed in time');
  }, POPOUT_REATTACH_TIMEOUT_MS);
}

// Follow the cursor with the popout until told to stop: the tear-out drag
// (the workspace shell still holds the pointer) and the popout's own bar
// drag.
function startFollowingCursor(bundle, grab) {
  stopFollowingCursor(bundle);
  bundle.popout.followGrab = grab;
  bundle.popout.followTimer = setInterval(() => {
    if (bundle.window.isDestroyed()) {
      stopFollowingCursor(bundle);
      return;
    }
    const cursor = screen.getCursorScreenPoint();
    // Read each tick: a window manager may report its frame only once the
    // window is mapped.
    const grabInWindow = windowGrab(bundle.popout.followGrab, bundle.window.getBounds(), bundle.window.getContentBounds());
    const position = followPosition(cursor, grabInWindow);
    bundle.window.setPosition(position.x, position.y);
  }, POPOUT_FOLLOW_INTERVAL_MS);
}

function stopFollowingCursor(bundle) {
  if (bundle.popout.followTimer !== null) {
    clearInterval(bundle.popout.followTimer);
    bundle.popout.followTimer = null;
  }
  bundle.popout.followGrab = null;
}

// The renderer's popout asks all come from the SPA page of a window main
// created; everything else is dropped, like shell events.
function popoutSenderBundle(event) {
  return trustedShellEventSenderBundle(event);
}

function isValidWorkspaceWindowIds(request) {
  if (!request || typeof request !== 'object') return false;
  if (typeof request.workspaceId !== 'string' || !/^(?:agent|host)-[a-f0-9]{1,64}$/i.test(request.workspaceId)) {
    return false;
  }
  return typeof request.windowId === 'string' && WINDOW_ID_PATTERN.test(request.windowId);
}

function isValidPopoutRequest(request, numberKeys) {
  if (!isValidWorkspaceWindowIds(request)) return false;
  for (const key of numberKeys) {
    if (typeof request[key] !== 'number' || !Number.isFinite(request[key])) return false;
  }
  return typeof request.title === 'string';
}

// Open the popout for ``request`` (validated) beside ``source`` (mode
// "open") or under the cursor, following it (mode "drag"). Null when the
// popout URL cannot be built yet.
function openPopout(source, request, mode) {
  // The share's shell is told it cannot pull out (embedder-capabilities); a
  // page that asks regardless is refused here as well.
  if (isSharedRowWorkspaceId(request.workspaceId)) {
    console.warn(`[popout] refusing to pull a window out of the shared workspace ${request.workspaceId}`);
    return null;
  }
  const url = popoutUrlFor(request.workspaceId, request.windowId, { isReopened: false });
  if (!url) {
    console.warn(`[popout] no popout URL for ${request.windowId} of ${request.workspaceId}; not opening`);
    return null;
  }
  const cursor = screen.getCursorScreenPoint();
  const sourceBounds = source.window.getBounds();
  const workArea = screen.getDisplayMatching(sourceBounds).workArea;
  const bounds = popoutOpenBounds({ ...request, mode }, cursor, sourceBounds, workArea);
  const bundle = createBundle({
    kind: 'popout',
    popout: { workspaceId: request.workspaceId, windowId: request.windowId, title: request.title },
    bounds,
    accountId: workspaceAccountIdOf(request.workspaceId) || source.accountId || DEVICE_ACCOUNT_ID,
  });
  bundle.isLoadingState = false;
  if (mode === 'drag') {
    // The workspace shell still holds the pointer for the tear-out drag;
    // surfacing the popout inactive keeps it that way, and the release ends
    // the follow and focuses the popout.
    bundle.showInactiveOnFirstShow = true;
    startFollowingCursor(bundle, { grabX: request.grabX, grabY: request.grabY });
    // Shown at once rather than at ready-to-show: the window is under the
    // cursor now, and a blank card that follows the hand beats one that
    // appears a beat later wherever the hand has got to.
    bundle.window.showInactive();
  }
  loadWhenPartitionReady(bundle, url);
  console.log(`[popout] opened ${request.windowId} of ${request.workspaceId} (${mode})`);
  return bundle;
}

// The shell measures a window and the grab point in its own CSS pixels, under
// the display zoom its page renders at; the popout's bounds and its follow
// offset are screen pixels, so the request is scaled by that zoom.
function scaledToSourceZoom(source, request) {
  const zoom = source.window.webContents.getZoomFactor();
  const scaled = { ...request };
  for (const key of ['width', 'height', 'grabX', 'grabY']) {
    if (Number.isFinite(request[key])) scaled[key] = request[key] * zoom;
  }
  return scaled;
}

ipcMain.on('open-popout-window', (event, rawRequest) => {
  const source = popoutSenderBundle(event);
  if (!source || !isValidPopoutRequest(rawRequest, ['width', 'height'])) {
    console.warn('[popout] dropped an open ask from an untrusted sender frame or with a malformed request');
    return;
  }
  const request = scaledToSourceZoom(source, rawRequest);
  const existing = findPopoutBundle(request.workspaceId, request.windowId);
  if (existing && existing.popout.reattachTimer === null && !existing.popout.isReattachSettled) {
    // Already out (a "Show" from the desktop's ghost or taskbar): raise it.
    focusBundle(existing);
    return;
  }
  // One whose window is on its way back to the desktop closes regardless, so
  // raising it would lose this pop-out.
  if (existing) closePopoutWindow(existing, 'replaced by a new pop-out');
  openPopout(source, request, 'open');
});

// A workspace title-bar drag, watched from here (the pull-out-window spec,
// section 5.1). The workspace shell's pointer events stop at the chrome
// window's edge on some platforms (an absolute-axis pointer under X11, which
// Chromium routes as a pen, loses its capture there), so the shell cannot
// tell when a drag has left the window. Main can: it samples the cursor
// while the shell reports a drag in progress, opens the popout once the
// cursor is past the workspace surface by the tear-out distance, drops it
// when the cursor comes back, and ends the drag on the mouse-up the window
// still receives. The shell hears each step as a tear-out message and keeps
// its own gesture in step. What each step does to the popout is the
// tear-out watch's (./tear-out-watch).
function startDragWatch(source, request) {
  abandonDragWatch(source);
  const tearOut = createTearOutWatch(request, tearOutEffectsFor(source));
  const timer = setInterval(() => {
    if (source.window.isDestroyed()) {
      abandonDragWatch(source);
      return;
    }
    const cursor = screen.getCursorScreenPoint();
    tearOut.sample(isTornOut(cursor, surfaceBounds(source.window.getContentBounds())));
  }, POPOUT_FOLLOW_INTERVAL_MS);
  source.dragWatch = { tearOut, timer };
}

// End the watch on ``source``; answers its tear-out watch, or null when none ran.
function stopDragWatch(source) {
  const watch = source.dragWatch;
  if (!watch) return null;
  clearInterval(watch.timer);
  source.dragWatch = null;
  return watch.tearOut;
}

// End the watch on ``source`` with neither a release nor the shell's end (a
// new drag replaced it, or the window went away): a popout it opened stays.
function abandonDragWatch(source) {
  const tearOut = stopDragWatch(source);
  if (tearOut !== null) tearOut.abandon();
}

function tearOutEffectsFor(source) {
  return {
    openPopout: (request) => openPopout(source, request, 'drag'),
    findPopout: (request) => findPopoutBundle(request.workspaceId, request.windowId),
    closePopout: closePopoutWindow,
    keepPopout: keepDraggedPopout,
    sendTearOut: (request, phase) => sendTearOut(source, request, phase),
  };
}

// The popout a drag opened stays where the drag left it, focused.
function keepDraggedPopout(popout) {
  if (popout.window.isDestroyed()) return;
  stopFollowingCursor(popout);
  focusBundle(popout);
  scheduleSessionSave();
}

// The mouse-up of a watched drag arrived at the source window.
function releaseDragWatch(source) {
  const tearOut = stopDragWatch(source);
  if (tearOut !== null) tearOut.release();
}

function sendTearOut(source, request, phase) {
  if (source.window.isDestroyed()) return;
  console.log(`[popout] tear-out ${phase}: ${request.windowId} of ${request.workspaceId}`);
  try {
    source.window.webContents.send('tear-out', {
      workspaceId: request.workspaceId,
      windowId: request.windowId,
      phase,
    });
  } catch (err) {
    console.warn('[popout] could not report the tear-out to the page:', err && err.message);
  }
}

// Whether a title-bar drag can pull a window out in this session, by the
// display backend Electron chose at startup and recorded on its command line.
// A drag that cannot is an ordinary move inside the desktop, and the window
// menu's "Open in its own window" is how a window gets out.
let isDragTearOutRefusalLogged = false;
function isDragTearOutAvailable() {
  const ozonePlatform = app.commandLine.getSwitchValue('ozone-platform');
  if (canWatchDragForTearOut(ozonePlatform)) return true;
  if (!isDragTearOutRefusalLogged) {
    isDragTearOutRefusalLogged = true;
    console.log(`[popout] not watching title-bar drags for a tear-out: the ${ozonePlatform} session gives no cursor position`);
  }
  return false;
}

ipcMain.on('begin-workspace-window-drag', (event, rawRequest) => {
  const source = popoutSenderBundle(event);
  if (!source || !isValidPopoutRequest(rawRequest, ['width', 'height', 'grabX', 'grabY'])) {
    console.warn('[popout] dropped a drag-begin ask from an untrusted sender frame or with a malformed request');
    return;
  }
  if (!isDragTearOutAvailable()) return;
  const request = scaledToSourceZoom(source, rawRequest);
  const watch = source.dragWatch;
  if (
    watch &&
    watch.tearOut.request.windowId === request.windowId &&
    watch.tearOut.request.workspaceId === request.workspaceId
  ) {
    // The dragged window changed size (a snapped window un-snapped): the
    // popout still to open takes the new size and grab.
    watch.tearOut.updateRequest(request);
    return;
  }
  startDragWatch(source, request);
});

ipcMain.on('end-workspace-window-drag', (event, payload) => {
  const source = popoutSenderBundle(event);
  if (!source || !isValidWorkspaceWindowIds(payload)) return;
  const watch = source.dragWatch;
  if (!watch || watch.tearOut.request.windowId !== payload.windowId) return;
  const isDetached = payload.isDetached === true;
  const isCancelled = typeof payload.isCancelled === 'boolean' ? payload.isCancelled : null;
  console.log(
    `[popout] the shell ended its drag of ${payload.windowId} (detached: ${isDetached}, cancelled: ${isCancelled})`,
  );
  // The shell's own release reached it first (a pointer that does leave the
  // window), possibly before the tear-out it was sent did.
  stopDragWatch(source).end(isDetached, isCancelled);
});

ipcMain.on('begin-popout-drag', (event, grab) => {
  const bundle = popoutSenderBundle(event);
  if (!bundle || !isPopoutBundle(bundle) || !grab) return;
  const grabX = Number(grab.grabX);
  const grabY = Number(grab.grabY);
  if (!Number.isFinite(grabX) || !Number.isFinite(grabY)) return;
  startFollowingCursor(bundle, { grabX, grabY });
});

ipcMain.on('end-popout-bar-drag', (event) => {
  const bundle = popoutSenderBundle(event);
  if (!bundle || !isPopoutBundle(bundle)) return;
  stopFollowingCursor(bundle);
  scheduleSessionSave();
});

ipcMain.on('close-popout', (event) => {
  const bundle = popoutSenderBundle(event);
  if (!bundle || !isPopoutBundle(bundle)) return;
  // The page says the window is no longer pulled out (closed for everyone,
  // or brought back from the desktop): nothing to reattach.
  closePopoutWindow(bundle, 'its page no longer shows the window as out');
});

// A main window's shell took back the window main asked it to (a popout's
// close): the popout waiting on that return goes now.
ipcMain.on('popout-window-returned', (event, payload) => {
  const source = popoutSenderBundle(event);
  if (!source || isPopoutBundle(source) || !isValidWorkspaceWindowIds(payload)) return;
  const popout = findPopoutBundle(payload.workspaceId, payload.windowId);
  if (popout === null || popout.popout.reattachTimer === null) return;
  closePopoutWindow(popout, 'the desktop took the window back');
});

ipcMain.on('popout-reattached', (event) => {
  const bundle = popoutSenderBundle(event);
  if (!bundle || !isPopoutBundle(bundle)) return;
  closePopoutWindow(bundle, 'its page returned the window');
});

ipcMain.on('set-popout-title', (event, title) => {
  const bundle = popoutSenderBundle(event);
  if (!bundle || !isPopoutBundle(bundle) || typeof title !== 'string') return;
  bundle.popout.title = title.slice(0, POPOUT_TITLE_MAX_LENGTH);
  updateOsTitle(bundle);
});

function isWorkspaceIdArgument(workspaceId) {
  return typeof workspaceId === 'string' && SPA_WORKSPACE_ID_RE.test(workspaceId);
}

// "Open in new window": the workspace's own main window when it has one.
ipcMain.on('open-workspace-in-new-window', (_event, agentId) => {
  if (!isWorkspaceIdArgument(agentId)) return;
  const existing = mostRecentBundleForWorkspace(agentId);
  if (decideWorkspaceWindowTarget({ existing, source: null, mayNavigateSource: false }) === 'focus-existing') {
    focusBundle(existing);
    return;
  }
  const url = wrapperUrlForWorkspace(agentId);
  if (url) openNewWindow(url);
});

// A main window asks before it navigates onto a workspace another main window
// may already show. When one does, that window is raised (and handed the
// route when it names more than the bare workspace) and the asker stays put;
// otherwise the asker is recorded as the workspace's window at once, so a
// second window asking before this one commits is sent here too.
ipcMain.handle('claim-workspace-window', (event, workspaceId, route) => {
  const source = getBundleFromEvent(event);
  if (!source || isPopoutBundle(source) || !isWorkspaceIdArgument(workspaceId)) return { opened_elsewhere: false };
  const existing = mostRecentBundleForWorkspace(workspaceId);
  if (decideWorkspaceWindowTarget({ existing, source, mayNavigateSource: true }) === 'focus-existing') {
    focusBundle(existing);
    if (typeof route === 'string' && route.startsWith('/workspace/') && !isBareWorkspaceRoute(route)) {
      navigateBundle(existing, route);
    }
    return { opened_elsewhere: true };
  }
  source.currentWorkspaceId = toHostScopedWorkspaceId(workspaceId);
  return { opened_elsewhere: false };
});

ipcMain.handle('open-notification-in-existing-window', (event, route, entry) => {
  const source = getBundleFromEvent(event);
  if (!source || !isInAppNotificationRoute(route)) return false;
  return openNotificationDestination(route, source, entry);
});

ipcMain.on('notification-listener-ready', (event) => {
  const target = getBundleFromEvent(event);
  if (!target || !isOnBackendPage(target)) return;
  for (const entry of target.pendingNotificationEntries.splice(0)) {
    target.window.webContents.send('open-notification', entry);
  }
});

// Reload after the window showed the crash strip: back to the failed URL if a
// load failure got us here, else the page the window was on.
ipcMain.on('reload-chrome', (event) => {
  const bundle = getBundleFromEvent(event);
  if (!bundle || bundle.window.isDestroyed() || bundle.window.webContents.isDestroyed()) return;
  bundle.isChromeCrashed = false;
  const failedUrl = bundle.chromeLoadFailedUrl;
  bundle.chromeLoadFailedUrl = null;
  bundle.chromeLoadRetryCount = 0;
  bundle.chromeLoadRetryPendingUrl = null;
  if (failedUrl) {
    bundle.window.webContents.loadURL(failedUrl).catch(() => {});
    return;
  }
  // A popout reloads as itself: its workspace id alone would name the
  // workspace wrapper, which is a main window's page.
  let target;
  if (isPopoutBundle(bundle)) {
    target = popoutUrlFor(bundle.popout.workspaceId, bundle.popout.windowId, { isReopened: true });
  } else if (bundle.currentWorkspaceId) {
    target = wrapperUrlForWorkspace(bundle.currentWorkspaceId);
  } else {
    target = toAbsoluteUrl(bundle.currentContentUrl || '/');
  }
  if (target) bundle.window.webContents.loadURL(target).catch(() => {});
  else if (backendBaseUrl) bundle.window.webContents.loadURL(backendBaseUrl + '/').catch(() => {});
});

ipcMain.on('intro-finished', (event) => {
  const senderBundle = getBundleFromEvent(event);
  console.log(`[startup] the loading document reported its intro finished${senderBundle ? '' : ' (from no known window)'}`);
  if (senderBundle) senderBundle.resolveIntroFinished();
});

// The takeover's Retry, and "Restart Imbue Studio" from a live app (which has
// no takeover, so it restarts the backend alone).
ipcMain.on('retry', async (event) => {
  const startsFrom = retryStartsFrom(lastErrorTakeover);
  const senderBundle = getBundleFromEvent(event);
  if (senderBundle) focusBundle(senderBundle);
  await shutdown();
  prepareAllWindowsForRetry();
  if (startsFrom === RETRY_START.ENV_SETUP) {
    // Setup can run for minutes. A failed setup means no backend ever served,
    // so with the record dropped a window asked for meanwhile gets the loading
    // screen, not a stale error whose Retry would start a second setup.
    lastErrorTakeover = null;
    await setUpEnvironmentThenStartBackend();
  } else {
    await startBackendWithRetry();
  }
});

ipcMain.handle('open-log-file', async () => {
  const logPath = path.join(paths.getLogDir(), logFileNameFor(lastErrorTakeover));
  const failure = await shell.openPath(logPath);
  if (failure) {
    console.error(`[log] could not open ${logPath}: ${failure}`);
    return { ok: false, path: logPath };
  }
  return { ok: true, path: logPath };
});

// Electron opens a dialog given no defaultPath in Downloads rather than where
// the OS last left it, so the picker carries the last location itself.
let lastFilePickerDir = null;

ipcMain.handle('show-file-picker', async (event, options) => {
  const bundle = getBundleFromEvent(event);
  const opts = options || {};
  const property = opts.mode === 'directory' ? 'openDirectory' : 'openFile';
  const dialogOptions = { properties: [property] };
  if (typeof opts.defaultPath === 'string' && opts.defaultPath.length > 0) {
    dialogOptions.defaultPath = opts.defaultPath;
  } else if (lastFilePickerDir) {
    dialogOptions.defaultPath = lastFilePickerDir;
  }
  const result = bundle && bundle.window && !bundle.window.isDestroyed()
    ? await dialog.showOpenDialog(bundle.window, dialogOptions)
    : await dialog.showOpenDialog(dialogOptions);
  if (result.canceled || !Array.isArray(result.filePaths) || result.filePaths.length === 0) {
    return null;
  }
  lastFilePickerDir = path.dirname(result.filePaths[0]);
  return result.filePaths[0];
});

ipcMain.on('window-minimize', (event) => {
  const bundle = getBundleFromEvent(event);
  if (bundle && !bundle.window.isDestroyed()) bundle.window.minimize();
});

ipcMain.on('window-maximize', (event) => {
  const bundle = getBundleFromEvent(event);
  if (!bundle || bundle.window.isDestroyed()) return;
  const win = bundle.window;
  if (win.isMaximized() || bundle._maximizedByUs) {
    win.unmaximize();
    if (bundle._boundsBeforeMaximize) {
      win.setBounds(bundle._boundsBeforeMaximize);
      bundle._boundsBeforeMaximize = null;
    }
    bundle._maximizedByUs = false;
  } else {
    bundle._boundsBeforeMaximize = win.getBounds();
    win.maximize();
  }
});

ipcMain.on('window-close', (event) => {
  const bundle = getBundleFromEvent(event);
  if (bundle && !bundle.window.isDestroyed()) bundle.window.close();
});

// The page's own Quit (the settings page): the same explicit quit the tray and
// Cmd+Q / Ctrl+Q run, prompt included, for a desktop with no tray to offer it.
ipcMain.on('quit-app', () => {
  runQuitSequence();
});

// The page's Reopen (macOS only): the same quit, prompt included, then the app
// starts again, which is when a Full Disk Access grant applies. Not on Linux,
// where app.relaunch's helper would hand the new process no_new_privs (see
// linux-relaunch.js).
ipcMain.on('relaunch-app', () => {
  if (!isMac) return;
  runQuitSequence({ isRelaunch: true });
});

function initiateFullQuit() {
  app.quit();
}

let isQuitSequenceRunning = false;
let isHeadlessQuit = false;
// The first SIGTERM/SIGINT this run received (null until one arrives), so a
// later GPU-process death can be ordered against it.
let firstTerminationSignal = null;
// GPU-process deaths seen this run; Chromium aborts the browser once enough of
// them exhaust its fallback modes.
let gpuProcessDeathCount = 0;
// Callers waiting to hear that a quit sequence ended with the app staying up.
let quitCancelledWaiters = [];

/** Resolves the next time a quit sequence is cancelled by the user. */
function waitForQuitCancelled() {
  return new Promise((resolve) => {
    quitCancelledWaiters.push(resolve);
  });
}

function notifyQuitCancelled() {
  const waiters = quitCancelledWaiters;
  quitCancelledWaiters = [];
  for (const resolve of waiters) resolve();
}

// Chromium's own trace under the opt-in profiling mode: one recording for the
// whole run, kept through closed windows and backend restarts alike.
let isChromiumTraceRecording = false;

async function startChromiumTracing() {
  try {
    await contentTracing.startRecording(chromiumTracingOptions());
  } catch (err) {
    console.warn(`[profiling] could not start Chromium's trace recording: ${err.message || err}`);
    return;
  }
  isChromiumTraceRecording = true;
  console.log(`[profiling] on: recording Chromium's trace; the trace file is ${profilePath}`);
}

// Posts Chromium's trace document to the backend's ingestion endpoint; resolves
// once the backend has taken it and rejects on any other answer.
function postChromiumTrace(document, signal) {
  return new Promise((resolve, reject) => {
    if (!backendBaseUrl) {
      reject(new Error('no backend URL'));
      return;
    }
    let req;
    try {
      req = net.request({ url: `${backendBaseUrl}/ui/api/profile/chromium`, method: 'POST', useSessionCookies: true });
    } catch (err) {
      reject(err);
      return;
    }
    req.setHeader('Content-Type', 'application/json');
    signal.addEventListener('abort', () => {
      try { req.abort(); } catch { /* noop */ }
      reject(new Error('aborted'));
    });
    req.on('response', (response) => {
      response.on('data', () => {});
      response.on('end', () => {
        if (response.statusCode >= 200 && response.statusCode < 300) resolve();
        else reject(new Error(`HTTP ${response.statusCode}`));
      });
      response.on('error', reject);
    });
    req.on('error', reject);
    req.end(document);
  });
}

async function flushChromiumTraceAtQuit() {
  if (!isChromiumTraceRecording) return;
  isChromiumTraceRecording = false;
  await flushChromiumTrace({
    stopRecording: () => contentTracing.stopRecording(),
    readFile: (filePath) => fs.promises.readFile(filePath),
    postTrace: postChromiumTrace,
    writeSidecar: (filePath, document) => fs.promises.writeFile(filePath, document),
    deleteFile: (filePath) => fs.promises.unlink(filePath),
    log: (line) => console.log(line),
    sidecarPath: sidecarPathFor(profilePath),
  });
}

async function runQuitSequence({ isRelaunch = false } = {}) {
  if (isShuttingDown || isQuitSequenceRunning) return;
  isQuitSequenceRunning = true;

  let plan = { proceed: true, stop: false, running: [] };
  try {
    if (!isHeadlessQuit) {
      plan = await promptWorkspaceShutdown();
      if (!plan.proceed) {
        isQuitSequenceRunning = false;
        notifyQuitCancelled();
        return;
      }
    }
  } catch (err) {
    console.warn('[lifecycle] workspace shutdown prompt failed, quitting anyway:', err);
    plan = { proceed: true, stop: false, running: [] };
  }

  isShuttingDown = true;
  debouncedSessionSaver.cancel();
  if (!isHeadlessQuit) showQuittingInAllWindows();
  if (bundles.size > 0) saveSessionState();

  if (plan.stop && plan.running.length > 0) {
    let shouldProceed = true;
    try {
      shouldProceed = await stopAllWorkspacesThenDecide(plan.running);
    } catch (err) {
      console.warn('[lifecycle] stopping workspaces failed, quitting anyway:', err);
    }
    if (!shouldProceed) {
      isShuttingDown = false;
      restoreFromQuittingInAllWindows();
      isQuitSequenceRunning = false;
      notifyQuitCancelled();
      return;
    }
  }

  updateQuittingStatus('Closing…');
  // Before the backend is stopped: it is what writes the trace file.
  await flushChromiumTraceAtQuit();
  await shutdown();
  if (bundles.size > 0) saveSessionState();
  // The console capture writes through an async stream, so records logged in the
  // last moments before quitting sit in its buffer. Flushing here is what puts
  // the run-up to a shutdown in the file a later bug report reads.
  await closeConsoleCapture();
  // Only once the quit can no longer be cancelled: a relaunch scheduled before
  // a cancelled prompt would fire on some later, unrelated quit.
  if (isRelaunch) app.relaunch();
  app.quit();
}

// Registered once ready: Electron installs its own SIGTERM/SIGINT handling
// during startup, which replaces a handler registered before it and quits
// through the running-workspaces prompt.
app.whenReady().then(() => {
  for (const signal of ['SIGTERM', 'SIGINT']) {
    process.on(signal, () => {
      if (firstTerminationSignal === null) firstTerminationSignal = signal;
      // The electron CLI shim forwards each signal it receives, so a process-group
      // signal arrives twice; a second app.quit() would cut the running quit short.
      if (isShuttingDown || isQuitSequenceRunning) {
        console.log(`[lifecycle] ${signal} received, quit already in progress (uptime=${process.uptime().toFixed(1)}s)`);
        return;
      }
      console.log(`[lifecycle] ${signal} received, requesting quit (uptime=${process.uptime().toFixed(1)}s)`);
      isHeadlessQuit = true;
      app.quit();
    });
  }
});

// See gpu-diagnostics.js for why every GPU-process death is logged.
app.on('child-process-gone', (_event, details) => {
  if (details.type !== 'GPU') return;
  gpuProcessDeathCount += 1;
  let featureStatus = null;
  try {
    featureStatus = app.getGPUFeatureStatus();
  } catch (err) {
    console.error(`[gpu] could not read the GPU feature status: ${err.message || err}`);
  }
  // Every app process's working set (main, renderers, GPU, utilities), in KB.
  let appMemoryKb = null;
  try {
    appMemoryKb = app.getAppMetrics().reduce((total, metric) => total + metric.memory.workingSetSize, 0);
  } catch (err) {
    console.error(`[gpu] could not read the app's process metrics: ${err.message || err}`);
  }
  console.error(formatGpuProcessGone({
    reason: details.reason,
    exitCode: details.exitCode,
    gpuDeathCount: gpuProcessDeathCount,
    isShuttingDown,
    terminationSignal: firstTerminationSignal,
    uptimeSeconds: process.uptime(),
    featureStatus,
    freeMemoryBytes: os.freemem(),
    appMemoryBytes: appMemoryKb === null ? null : appMemoryKb * 1024,
  }));
});

app.on('window-all-closed', () => {
  console.log('[lifecycle] window-all-closed fired, isShuttingDown=' + isShuttingDown);
  // The app stays alive with no windows on every platform, behind its tray
  // icon; the user re-opens a window from the tray, the dock (see 'activate'
  // below) or a relaunch, and quits explicitly. The listener itself is what
  // keeps it alive: with none registered, Electron quits here.
});

// macOS: activating the app (clicking the dock icon) with no open windows
// re-opens one on whatever the app's state warrants -- the session that was
// open when the last window closed, the loading screen, or the error takeover.
// With a window already open the OS just brings it forward, so we act only
// when none remain. A popout is such a window: the OS raises it too, and a
// main window is a Cmd+N away.
//
// An activate before 'ready' (a dock click during launch) is deferred to
// onReady: opening a window needs session.fromPartition(), which throws until
// the app is ready.
app.on('activate', () => {
  if (!app.isReady()) {
    console.log('[activate] before ready: deferred until the startup window is decided');
    isActivateDeferredUntilReady = true;
    return;
  }
  handleActivate();
});

function handleActivate() {
  const hasLiveWindow = getMostRecentWindow({ includePopouts: true }) != null;
  const opensWindow = shouldOpenWindowOnActivate({
    isShuttingDown,
    isQuitSequenceRunning,
    hasLiveWindow,
  });
  // See activation-diagnostics.js for why the handler is bracketed.
  console.log(formatActivateStart({ hasLiveWindow, isShuttingDown, isQuitSequenceRunning, opensWindow }));
  if (opensWindow) openOrFocusWindow({ isReopen: true });
  console.log(formatActivateEnd({ openedWindow: opensWindow }));
}

app.on('before-quit', (event) => {
  crashAnnotations.recordMainEvent('app-before-quit');
  console.log('[lifecycle] before-quit fired, isShuttingDown=' + isShuttingDown + ', hasBackend=' + !!getBackendProcess());
  if (isShuttingDown) return;
  event.preventDefault();
  runQuitSequence();
});
