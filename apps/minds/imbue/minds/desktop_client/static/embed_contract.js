// The Imbue Studio embed contract: the ONLY sanctioned postMessage channel between
// the trusted Imbue Studio chrome (the embedder) and untrusted workspace content
// (the embedded cross-origin iframe).
//
// This module is the single source of truth for that boundary, on both sides:
// the chrome's front end bundles it from here (frontend/src/embedContract.ts),
// and the workspace UI (system_interface, in default-workspace-template)
// bundles the same file, fetched at build time from the mngr commit the
// template pins.
// Raw `postMessage` / `addEventListener('message')` usage outside this module
// is forbidden by ratchet tests in both repos, so the whole message surface
// stays greppable and auditable here. The prose contract lives in
// `apps/minds/docs/embed-contract.md` -- update both together.
//
// Security model (the three invariants; see the doc for the full argument):
//   1. The fronting proxy enforces `frame-ancestors` on every workspace
//      response, so a disallowed embedder can never load a workspace frame
//      at all. "Being framed" therefore proves the embedder was allowed,
//      and no origin allowlist is needed inside the workspace.
//   2. Structural source checks: the workspace only honours messages whose
//      `event.source` is its own `window.parent`; the embedder only honours
//      messages whose `event.source` is its own content iframe's window.
//      A nested third-party iframe can obtain window references but can
//      never forge either identity.
//   3. The embedder additionally checks `event.origin` against the
//      workspace-origin family it navigated the iframe to.
//
// Compatibility policy (tolerant): no version field on the wire. Unknown
// message types are ignored, and so are unknown payload fields. A shipped
// type's existing fields never change meaning -- evolve the contract by adding
// types, or by adding optional fields to an existing type. CONTRACT_VERSION
// below tracks doc revisions only.

export const CONTRACT_VERSION = "26";

// workspace -> embedder: open the shell's permission-request modal focused on
// one request. Payload: { requestId }.
export const OPEN_REQUEST_MODAL = "minds:open-request-modal";
// workspace -> embedder: open the shell's get-help / report-a-bug modal.
// Payload: { agentId?, errorDetails? } -- `agentId` optional, scopes the report
// to that workspace; `errorDetails` optional, the failure a "Report a bug"
// was pressed on (its sentence, then everything under it), at most
// MAX_HELP_ERROR_DETAILS_LENGTH characters, which the modal attaches to the
// report. Sent only to an embedder that said `opensHelp` with
// EMBEDDER_CAPABILITIES.
export const OPEN_HELP = "minds:open-help";
// workspace -> embedder: open the shell's AI-key mint page for this
// workspace. Payload: { hostId? }. The embedder replies with
// OPEN_AI_KEYS_ACK so the workspace can tell "an Imbue Studio chrome is present"
// (with no chrome -- e.g. a direct share visit -- no ack ever arrives and
// the workspace shows its fallback text).
export const OPEN_AI_KEYS_PAGE = "minds:open-ai-keys-page";
// workspace -> embedder: OAuth finished in the external browser; ask the
// shell to bring the app window back to the front. A no-op in plain-browser
// chrome (there is no window to raise). Payload: {}.
export const BRING_APP_TO_FRONT = "minds:bring-app-to-front";
// workspace -> embedder: open the shell's Settings on the workspace's Sharing,
// at that app's page, or at the whole workspace's when no app is named.
// Payload: { serviceName?, coachMark? }. `coachMark` names one control of
// Sharing for the chrome to point a bubble at: "mobile-access", the control
// that emails a link for a phone. Any other value is ignored and Sharing
// opens with no bubble. Sent with a `coachMark` only to an embedder that said
// `showsCoachMarks` with EMBEDDER_CAPABILITIES.
export const OPEN_SHARE_SETTINGS = "minds:open-share-settings";
// workspace -> embedder: this document's endpoint is listening, so anything
// the embedder held for it can be sent now. Payload: { opensLinks?,
// opensCustomSchemeLinks?, reportsChatOnScreen?, reportsProviderChooserOnScreen? }. Sent once per
// page load, after the workspace
// registers its handlers. Without it the embedder cannot tell a loaded frame
// from one whose page has not run its listener yet, since a send into a
// not-yet-listening document is simply lost. `opensLinks: true` promises the
// page handles OPEN_LINK, external links included; `false` or absent means it
// does not. `opensCustomSchemeLinks: true` promises it takes custom-scheme
// links (`slack:`, `vscode:`) in OPEN_LINK too. `reportsChatOnScreen: true`
// promises CHAT_ON_SCREEN. `reportsProviderChooserOnScreen: true` promises
// PROVIDER_CHOOSER_ON_SCREEN, and that FOCUS_CHAT without a chat id shows the
// chat root window.
export const WORKSPACE_READY = "minds:workspace-ready";
// Workspace -> embedder: this chat's transcript is drawn in a window the user
// can see. Payload: { chatId } (the chat's id, which is its first agent's id).
// The chrome's cover over a new workspace lowers once the welcome chat says
// this; over a workspace created with an app it says the workspace is ready
// and waits for Continue instead.
export const CHAT_ON_SCREEN = "minds:chat-on-screen";
// workspace -> embedder: the AI-provider chooser is drawn in a window the user
// can see. Payload: {}. Sent once per chat root page load. The chrome's
// cover over a new workspace answers this as it answers the welcome chat's
// CHAT_ON_SCREEN, since the user's next step is to pick a provider whichever
// chat is behind it.
export const PROVIDER_CHOOSER_ON_SCREEN = "minds:provider-chooser-on-screen";
// workspace -> embedder: whether the first run's provider page covers the
// workspace. Payload: { isPending }. `true` when the page goes up: the chrome
// keeps its own frame in the first run's cream while it is. `false` when the
// owner has connected a provider or skipped: a chrome whose
// EMBEDDER_CAPABILITIES carried `washesFirstRunExit: true` grows the
// workspace's color from the window's center until it covers the window, which
// takes FIRST_RUN_EXIT_COVER_MS, and the workspace keeps the page up that long
// before taking it down under the color. Any other chrome ignores it, and the
// workspace takes the page down at once.
export const FIRST_RUN_PROVIDER_STEP = "minds:first-run-provider-step";
// How long after FIRST_RUN_PROVIDER_STEP's `isPending: false` the chrome's
// color covers the whole window: the workspace takes its page down then.
export const FIRST_RUN_EXIT_COVER_MS = 560;
// workspace -> embedder: a provider sign-in (Claude, ChatGPT) is waiting on
// the user in a browser; relay its loopback callback into the workspace and
// open the sign-in page. Payload: { url, flowId } -- the provider's
// authorize URL, and the id of the workspace's sign-in flow the callback
// belongs to. The embedder replies with PROVIDER_SIGN_IN_ACK.
export const PROVIDER_SIGN_IN = "minds:provider-sign-in";
// workspace -> embedder: the sign-in PROVIDER_SIGN_IN asked to relay has ended
// (finished, failed, or abandoned), so the embedder can stop listening on its
// port. Payload: { flowId }. Fire-and-forget (no ack).
export const PROVIDER_SIGN_IN_END = "minds:provider-sign-in-end";
// workspace -> embedder: open one of the workspace's windows in a desktop
// window of its own, placed beside the chrome window (the pull-out-window
// spec). Payload: { windowId, title, width, height }; `width` / `height` are
// the window's rendered size in CSS px. Sent again for a window already out
// to show its popout.
export const POP_OUT_WINDOW = "minds:pop-out-window";
// workspace -> embedder: a drag of a window's title bar began (or the dragged
// window changed size mid-drag). Payload: { windowId, title, width, height,
// grabX, grabY }: the window's rendered size in CSS px and where inside it
// the pointer holds it. The embedder watches the cursor from here: once it
// leaves the chrome window by the tear-out distance the embedder opens a
// popout under it and says so with TEAR_OUT, since the shell's own pointer
// events stop at the window's edge on some platforms.
export const WINDOW_DRAG_STARTED = "minds:window-drag-started";
// workspace -> embedder: the shell's own drag gesture ended. Payload:
// { windowId, isDetached, isCancelled? }: `isDetached` is true when the shell
// detached the window (its release arrived while torn out); `isCancelled` is
// true for a cancel (Escape), which drops any popout being dragged, and false
// for a release, after which a popout that is out stays and the shell takes
// the embedder's last TEAR_OUT word even when it lands after the release. A
// shell that omits `isCancelled` is taken at its `isDetached`.
export const WINDOW_DRAG_ENDED = "minds:window-drag-ended";
// workspace -> embedder: the pulled-out windows of the sending shell's active
// desktop, with their titles. Payload: { windows: [{ windowId, title }] }.
// Sent when the shell announces ready and whenever the set or a title
// changes; a popout closes itself when its own window is absent.
export const DETACHED_WINDOWS = "minds:detached-windows";
// workspace -> embedder: open an external link outside the workspace: an
// absolute http(s) URL in the user's browser, a mailto:, tel: or custom-scheme
// URL in the app the system has for it (after the user confirms). Payload:
// { url }. The workspace sends it for a link no app of its own takes, and only
// to an embedder that said `opensExternalLinks` with EMBEDDER_CAPABILITIES
// (and, for a custom-scheme link, `opensCustomSchemeLinks`) or for an external
// link that embedder handed over with OPEN_LINK.
export const OPEN_EXTERNAL = "minds:open-external";
// workspace -> embedder: open the shell's Settings on the workspace's
// Permissions at the Local files section, where the user shares files and
// folders from this computer and turns syncing on. Payload: {}. Sent only to
// an embedder that said `opensLocalFiles` with EMBEDDER_CAPABILITIES.
export const OPEN_LOCAL_FILES = "minds:open-local-files";
// workspace -> embedder: open the shell's Settings on one page of the
// workspace's own settings. Payload: { group? }: the page's name
// (WORKSPACE_SETTINGS_GROUP_PATTERN); absent, or a name the chrome does not
// know, opens General. Sent only to an embedder that said
// `opensWorkspaceSettings` with EMBEDDER_CAPABILITIES. Fire-and-forget (no ack).
export const OPEN_WORKSPACE_SETTINGS = "minds:open-workspace-settings";
// workspace -> embedder: ring one of the chrome's own controls while the
// workspace's tour talks about it, or clear the ring. Payload: { anchor }, one
// of CHROME_ANCHORS or null to clear. Fire-and-forget; a chrome that does not
// know the anchor ignores it, and the tour's words never depend on the ring.
export const HIGHLIGHT_CHROME = "minds:highlight-chrome";
// workspace -> embedder: ask where one of the chrome's own controls is drawn,
// so that what the workspace shows about it can point at it. Payload:
// { anchor }, one of CHROME_ANCHORS. The embedder answers with
// CHROME_ANCHOR_BOX. Sent only to an embedder that said
// `locatesChromeAnchors` with EMBEDDER_CAPABILITIES; with any other, the
// workspace guesses the control's place.
export const LOCATE_CHROME_ANCHOR = "minds:locate-chrome-anchor";
// workspace -> embedder: enter (`on: true`) or leave (`on: false`) immersive
// mode for this window: the chrome takes the workspace frame Fullscreen-API
// fullscreen, locks the keyboard so every key reaches the frame, and silences
// its own accelerators and key relays (the Screen integration spec). Payload:
// { windowId, on }. Sent only to a chrome whose EMBEDDER_CAPABILITIES carried
// `immersive: true`, and from a user gesture when entering (the chrome needs
// the gesture's activation for the fullscreen request). The chrome answers
// with IMMERSIVE_CHANGED.
export const IMMERSIVE_REQUEST = "minds:immersive-request";
// workspace -> embedder: a page of the workspace asked for the microphone, and
// its frame refused it. Payload: {}. A page sends it where the chrome's
// EMBEDDER_CAPABILITIES carried `grantsMicrophoneOnRequest: true`, and from a
// frame the chrome frames directly, which hears no capabilities; a chrome that
// gave the frame the microphone drops it. The chrome decides from the answer it
// keeps for the workspace, or asks the user, and on Allow loads the workspace
// again with the microphone given. Fire-and-forget (no ack): a refusal changes
// nothing, and a later request may ask again.
export const REQUEST_MICROPHONE = "minds:request-microphone";
// workspace -> embedder: whether the workspace wants the chrome's title bar
// on screen. Payload: { isWanted }. A workspace's phone layout sends `false`
// while a window fills the screen, where the bar's room is worth more than
// the bar, and `true` on its home screen; it sends where it stands when it is
// first drawn. A chrome that draws a phone layout of its own gives the bar's
// room to the workspace frame while `false` stands; any other ignores it. A
// frame the chrome navigates or reloads starts with the bar wanted, and a
// page the workspace loads itself says where it stands as any page does.
export const TITLEBAR_WANTED = "minds:titlebar-wanted";

// embedder -> workspace: the user pressed the close-tab shortcut while this
// workspace was displayed; close the focused window. Payload: {}.
export const CLOSE_ACTIVE_TAB = "minds:close-active-tab";
// embedder -> workspace: ack for OPEN_AI_KEYS_PAGE (see above). Payload: {}.
export const OPEN_AI_KEYS_ACK = "minds:open-ai-keys-ack";
// embedder -> workspace: permission-request verdicts, each entry
// { requestId, resolution: "granted" | "denied" }. Sent two ways with one
// meaning: the mounted workspace's recent-verdicts snapshot whenever its
// frame (re)loads -- so a page rebuilt after a verdict was given while it was
// not live never offers Approve/Deny for a decided request -- and a single
// unsolicited entry the moment the user resolves a request in the shell's
// review popup, flipping the card ahead of the transcript's own notice.
export const PERMISSION_RESOLUTIONS = "minds:permission-resolutions";
// embedder -> workspace: the user opened a chat's notification; show that
// chat. Payload: { chatId? } -- the chat's id (its first agent's id). Which
// window it lands in is the workspace's choice. Without `chatId` it means show
// the chat root window, and is sent only to a workspace that announced
// `reportsProviderChooserOnScreen: true` (an older one drops it). Sent only to a workspace that
// has announced WORKSPACE_READY, which every workspace handling this type
// does; a workspace on an older template announces nothing, never receives
// the ask, and the user just lands on the workspace.
export const FOCUS_CHAT = "minds:focus-chat";
// embedder -> workspace: ack for PROVIDER_SIGN_IN. Payload: { relay, reason? }
// -- `relay` is true when the embedder is listening for the callback and
// opened the page, false when it cannot relay (the workspace falls back to its
// manual flow). `reason` says why not: "port_taken" (something already answers
// on the callback port, so a fresh sign-in on a fresh port may get through),
// "no_forward_channel", or "no_browser". With no chrome no ack arrives, which
// the workspace treats as false.
export const PROVIDER_SIGN_IN_ACK = "minds:provider-sign-in-ack";
// embedder -> workspace: what this chrome can do, sent right after
// WORKSPACE_READY. Payload: { canPopOut, opensExternalLinks?,
// opensCustomSchemeLinks?, opensLocalFiles?, immersive?, washesFirstRunExit?,
// opensWorkspaceSettings?, showsCoachMarks?, declinesProviderRelay?,
// locatesChromeAnchors?, opensHelp?, grantsMicrophoneOnRequest?,
// drawsContextMenus? }:
// `opensExternalLinks: true` says it takes OPEN_EXTERNAL,
// `opensCustomSchemeLinks: true` that it takes
// custom-scheme links there too, `opensLocalFiles: true` that it takes
// OPEN_LOCAL_FILES, `immersive: true` that it takes IMMERSIVE_REQUEST,
// `washesFirstRunExit: true` that it covers the window in the workspace's
// color on FIRST_RUN_PROVIDER_STEP's end (see FIRST_RUN_EXIT_COVER_MS),
// `opensWorkspaceSettings: true` that it takes OPEN_WORKSPACE_SETTINGS,
// `showsCoachMarks: true` that it draws the bubble OPEN_SHARE_SETTINGS's
// `coachMark` asks for, `declinesProviderRelay: true` that it relays no
// provider sign-in (a chrome with no computer behind it cannot listen for the
// callback), so the workspace sends it no PROVIDER_SIGN_IN and opens the
// sign-in's page itself, `locatesChromeAnchors: true` that it answers
// LOCATE_CHROME_ANCHOR, `opensHelp: true` that it opens its bug report for
// OPEN_HELP, `grantsMicrophoneOnRequest: true` that it held the microphone
// back from this frame and takes REQUEST_MICROPHONE, and
// `drawsContextMenus: true` that a native menu shows for a right-click a page
// leaves alone (the desktop app draws one, and a browser around the web chrome
// its own), so a page leaves it those on text being edited, a selection, a
// plain link and, on macOS, text (docs/embed-contract.md). A workspace that
// never receives it (an older chrome, a plain browser) keeps its pull-out
// gesture off, opens external links itself, offers no way to reach the Local
// files settings or the workspace settings, never asks for immersive mode,
// offers no suggestion that needs the chrome to draw, asks for a relay of each
// sign-in as before, guesses where the chrome's controls are, offers no button
// that sends OPEN_HELP, never asks for the microphone, and, under an older
// chrome, draws every right-click menu itself; at the top of a plain browser's
// tab a page leaves the browser's own menu the right-clicks
// `drawsContextMenus: true` would.
export const EMBEDDER_CAPABILITIES = "minds:embedder-capabilities";
// embedder -> workspace: return a pulled-out window to the desktop, shown and
// raised. Payload: { windowId, frame? }; `frame` ({ x, y, width, height } in
// fractions of the workspace surface, the frame's whole viewport, which the
// receiver maps onto its own backdrop and clamps) places it where a re-dock
// drag dropped it, else it lands at its kept frame.
export const REATTACH_WINDOW = "minds:reattach-window";
// embedder -> workspace: the state of a title-bar drag the embedder is
// watching (see WINDOW_DRAG_STARTED). Payload: { windowId, phase }: "out" --
// the cursor left the chrome window by the tear-out distance and a popout now
// follows it, so the shell detaches the window (saved at once, so the
// popout's own shell reads it) and hides it; "in" -- the cursor came back
// inside and the popout is gone, so the shell brings the window back and
// shows it again; "released" -- the button was released while out, so the
// shell ends its gesture, the detach already saved. A word that lands after
// the shell's own release of the drag still stands (see WINDOW_DRAG_ENDED).
export const TEAR_OUT = "minds:tear-out";
// embedder -> workspace: open a link inside the workspace. Payload: { url },
// an absolute http(s), mailto:, tel: or custom-scheme URL (the last only to a
// page that announced `opensCustomSchemeLinks: true`). The embedder caught a
// popup or a frame navigation the workspace's page asked for (a
// `target="_blank"` link, `window.open`, an external link with no target) and
// hands its URL back instead of opening it itself; the workspace routes it (a
// local URL on an app's `<label>.localhost` host, or on a bare local host name
// at the port an app registered, as that app's window, else in the
// in-workspace browser; the app's own window for one of its app addresses, its
// share addresses included; a refusal notice for another workspace's; an
// external link to the app registered for it, else back out with
// OPEN_EXTERNAL). Sent only to a page that announced WORKSPACE_READY with
// `opensLinks: true`.
export const OPEN_LINK = "minds:open-link";
// embedder -> workspace: immersive mode is now on or off. Payload:
// { on, keyboardLocked, error? }: `keyboardLocked` says whether the keyboard
// lock was obtained (a plain browser may refuse it while fullscreen stands);
// `error` is a short string when an IMMERSIVE_REQUEST could not be honoured
// (fullscreen refused, most often because the gesture's activation had
// expired). Sent after every change, including one the chrome made on its own
// (the user held Escape, the OS left fullscreen, the frame navigated).
export const IMMERSIVE_CHANGED = "minds:immersive-changed";
// embedder -> workspace: where the control a LOCATE_CHROME_ANCHOR asked about
// is drawn. Payload: { anchor, box }: `box` is { left, top, width, height } in
// CSS px of the workspace frame's own viewport, so a control of the bar above
// the frame has a negative top; null when the chrome does not show the control.
export const CHROME_ANCHOR_BOX = "minds:chrome-anchor-box";
// embedder -> workspace: the workspace's color changed. Payload: { hex }, a
// `#rrggbb` string. Sent whenever the chrome learns of a new color for the
// mounted workspace (from any Imbue Studio window), and as a snapshot right
// after WORKSPACE_READY. The workspace wears the hex at once and then re-reads
// its own `color` label, which has the last word; a workspace that never
// receives it picks the color up on its next restart.
export const WORKSPACE_COLOR = "minds:workspace-color";

// The chrome controls a workspace may ask to have ringed (HIGHLIGHT_CHROME)
// or located (LOCATE_CHROME_ANCHOR): the workspace switcher, the Settings gear
// (for both `permissions` and `settings`), Share, and the help button.
export const CHROME_ANCHORS = ['workspace-switcher', 'permissions', 'settings', 'share', 'help'];

// Upper bound on entries per message, bounding the work it can demand; the
// snapshot carries the newest verdicts and older cards fall back to the
// transcript's own resolution notices.
export const MAX_PERMISSION_RESOLUTION_ENTRIES = 64;
// Upper bound on entries in a DETACHED_WINDOWS message.
export const MAX_DETACHED_WINDOW_ENTRIES = 128;
// The shell's own bound on a window title.
export const MAX_WINDOW_TITLE_LENGTH = 256;
// Upper bound on an OPEN_LINK or OPEN_EXTERNAL URL, bounding the work it can
// demand.
export const MAX_OPEN_LINK_URL_LENGTH = 8192;
// Upper bound on an IMMERSIVE_CHANGED error string.
export const MAX_IMMERSIVE_ERROR_LENGTH = 256;
// Upper bound on an OPEN_HELP's errorDetails. A longer one drops the whole
// message, so the workspace cuts its text to fit.
export const MAX_HELP_ERROR_DETAILS_LENGTH = 16384;

// Request ids are server-issued (`evt-<uuid hex>`). Only a conservative
// charset + length is accepted so a malicious page cannot smuggle path or
// query characters into URLs the receiver builds from the id.
export const REQUEST_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;
// Agent ids are server-issued (`agent-<hex>`); host ids are `host-<hex>`.
// Same conservative-shape rationale. Receivers of ids re-validate on their
// own side as well (never trust the sender).
export const AGENT_ID_PATTERN = /^(?:agent|host)-[a-f0-9]{1,64}$/i;
export const HOST_ID_PATTERN = /^host-[a-f0-9]{1,64}$/i;
// Superset (plus a length cap) of the canonical registry rule, mngr_latchkey's
// SERVICE_NAME_PATTERN; an alignment test keeps the two in step.
export const SERVICE_NAME_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;
// The name of a page of a workspace's own settings, as the chrome's Settings
// spells it (`general`, `suggestions`): lowercase words joined by hyphens. The embedder
// puts it in the route it opens, so only this shape is accepted.
export const WORKSPACE_SETTINGS_GROUP_PATTERN = /^[a-z-]{1,32}$/;
// Sign-in flow ids are chat-app-issued (uuid hex). Same conservative shape as
// request ids: the embedder builds a URL path from the id.
export const FLOW_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;
// A provider authorize URL carries a PKCE challenge and a state, so it is
// long, but not unboundedly so. Only its shape is checked here; the
// embedder's relay re-validates the host and the callback it names.
export const MAX_SIGN_IN_URL_LENGTH = 8192;
// A workspace color (WORKSPACE_COLOR): `#` and six hex digits.
export const WORKSPACE_COLOR_HEX_PATTERN = /^#[0-9a-f]{6}$/i;

function isSignInUrlShapeValid(value) {
  return typeof value === 'string' && value.length <= MAX_SIGN_IN_URL_LENGTH && value.startsWith('https://');
}

// Window ids are minted by the workspace shell (`win-<hex>`).
export const WINDOW_ID_PATTERN = /^win-[a-f0-9]{1,64}$/i;
// The phases of an embedder-watched drag (see TEAR_OUT).
export const TEAR_OUT_PHASES = ['out', 'in', 'released'];

function isWindowIdValid(value) {
  return typeof value === 'string' && WINDOW_ID_PATTERN.test(value);
}

function isFiniteNumber(value) {
  return typeof value === 'number' && Number.isFinite(value);
}

function isTitleValid(value) {
  return typeof value === 'string' && value.length <= MAX_WINDOW_TITLE_LENGTH;
}

// A window's rendered size: two finite, positive numbers.
function isSizeValid(data) {
  return isFiniteNumber(data.width) && isFiniteNumber(data.height) && data.width > 0 && data.height > 0;
}

function isDetachedWindowEntryValid(entry) {
  if (!entry || typeof entry !== 'object') return false;
  return isWindowIdValid(entry.windowId) && isTitleValid(entry.title);
}

// A frame in fractions of the workspace surface; the receiver maps it onto its
// backdrop and clamps it, so only the numbers' finiteness is checked here.
function isFrameValid(value) {
  if (value === undefined) return true;
  if (!value || typeof value !== 'object') return false;
  return ['x', 'y', 'width', 'height'].every(function (key) {
    return isFiniteNumber(value[key]);
  });
}

// Schemes a browser loads, or refuses, itself; a link of any other scheme
// (`slack:`, `vscode:`) is a custom-scheme link, which another app opens.
const IN_BROWSER_SCHEMES = [
  'http:',
  'https:',
  'ws:',
  'wss:',
  'file:',
  'data:',
  'blob:',
  'about:',
  'javascript:',
  'filesystem:',
  'chrome:',
  'chrome-untrusted:',
  'chrome-extension:',
  'devtools:',
  'view-source:',
];
const LINK_SCHEMES = ['http:', 'https:', 'mailto:', 'tel:'];

// An absolute http(s), mailto:, tel: or custom-scheme URL.
function isLinkUrlValid(value) {
  if (typeof value !== 'string' || value.length > MAX_OPEN_LINK_URL_LENGTH) return false;
  let parsed;
  try {
    parsed = new URL(value);
  } catch (e) {
    return false;
  }
  return LINK_SCHEMES.indexOf(parsed.protocol) !== -1 || IN_BROWSER_SCHEMES.indexOf(parsed.protocol) === -1;
}

function isChromeAnchorValid(value) {
  return CHROME_ANCHORS.indexOf(value) !== -1;
}

// A control's box: four finite numbers, its size not negative; or null.
function isChromeAnchorBoxValid(value) {
  if (value === null) return true;
  if (!value || typeof value !== 'object') return false;
  const isEveryNumberFinite = ['left', 'top', 'width', 'height'].every(function (key) {
    return isFiniteNumber(value[key]);
  });
  return isEveryNumberFinite && value.width >= 0 && value.height >= 0;
}

function isOptionalBoolean(value) {
  return value === undefined || typeof value === 'boolean';
}

function isOptionalIdValid(value, pattern) {
  if (value === undefined || value === '') return true;
  return typeof value === 'string' && pattern.test(value);
}

// One validator per type; a message whose payload fails its validator is
// dropped before any handler runs. Types with no payload accept anything
// beyond the type field (extra fields are ignored, per the tolerant policy).
const WORKSPACE_TO_EMBEDDER_VALIDATORS = {
  [OPEN_REQUEST_MODAL]: function (data) {
    return typeof data.requestId === 'string' && REQUEST_ID_PATTERN.test(data.requestId);
  },
  [OPEN_HELP]: function (data) {
    if (!isOptionalIdValid(data.agentId, AGENT_ID_PATTERN)) return false;
    if (data.errorDetails === undefined) return true;
    return typeof data.errorDetails === 'string' && data.errorDetails.length <= MAX_HELP_ERROR_DETAILS_LENGTH;
  },
  [OPEN_AI_KEYS_PAGE]: function (data) {
    return isOptionalIdValid(data.hostId, HOST_ID_PATTERN);
  },
  [BRING_APP_TO_FRONT]: function () {
    return true;
  },
  [OPEN_SHARE_SETTINGS]: function (data) {
    // `coachMark` is not checked: a mark this chrome does not know still opens Sharing.
    return data.serviceName === undefined || (typeof data.serviceName === 'string' && SERVICE_NAME_PATTERN.test(data.serviceName));
  },
  [WORKSPACE_READY]: function (data) {
    return (
      isOptionalBoolean(data.opensLinks) &&
      isOptionalBoolean(data.opensCustomSchemeLinks) &&
      isOptionalBoolean(data.reportsChatOnScreen) &&
      isOptionalBoolean(data.reportsProviderChooserOnScreen)
    );
  },
  [CHAT_ON_SCREEN]: function (data) {
    // A chat's id is its first agent's id, so it takes the agent-id shape.
    return typeof data.chatId === 'string' && AGENT_ID_PATTERN.test(data.chatId);
  },
  [PROVIDER_CHOOSER_ON_SCREEN]: function () {
    return true;
  },
  [FIRST_RUN_PROVIDER_STEP]: function (data) {
    return typeof data.isPending === 'boolean';
  },
  [PROVIDER_SIGN_IN]: function (data) {
    return isSignInUrlShapeValid(data.url) && typeof data.flowId === 'string' && FLOW_ID_PATTERN.test(data.flowId);
  },
  [PROVIDER_SIGN_IN_END]: function (data) {
    return typeof data.flowId === 'string' && FLOW_ID_PATTERN.test(data.flowId);
  },
  [POP_OUT_WINDOW]: function (data) {
    return isWindowIdValid(data.windowId) && isTitleValid(data.title) && isSizeValid(data);
  },
  [WINDOW_DRAG_STARTED]: function (data) {
    if (!isWindowIdValid(data.windowId) || !isTitleValid(data.title) || !isSizeValid(data)) return false;
    return isFiniteNumber(data.grabX) && isFiniteNumber(data.grabY);
  },
  [WINDOW_DRAG_ENDED]: function (data) {
    if (!isWindowIdValid(data.windowId) || typeof data.isDetached !== 'boolean') return false;
    return data.isCancelled === undefined || typeof data.isCancelled === 'boolean';
  },
  [DETACHED_WINDOWS]: function (data) {
    if (!Array.isArray(data.windows)) return false;
    if (data.windows.length > MAX_DETACHED_WINDOW_ENTRIES) return false;
    return data.windows.every(isDetachedWindowEntryValid);
  },
  [OPEN_EXTERNAL]: function (data) {
    return isLinkUrlValid(data.url);
  },
  [IMMERSIVE_REQUEST]: function (data) {
    return isWindowIdValid(data.windowId) && typeof data.on === 'boolean';
  },
  [TITLEBAR_WANTED]: function (data) {
    return typeof data.isWanted === 'boolean';
  },
  [OPEN_LOCAL_FILES]: function () {
    return true;
  },
  [OPEN_WORKSPACE_SETTINGS]: function (data) {
    return data.group === undefined || (typeof data.group === 'string' && WORKSPACE_SETTINGS_GROUP_PATTERN.test(data.group));
  },
  [HIGHLIGHT_CHROME]: function (data) {
    return data.anchor === null || isChromeAnchorValid(data.anchor);
  },
  [LOCATE_CHROME_ANCHOR]: function (data) {
    return isChromeAnchorValid(data.anchor);
  },
  [REQUEST_MICROPHONE]: function () {
    return true;
  },
};

function isResolutionEntryValid(entry) {
  if (!entry || typeof entry !== 'object') return false;
  if (typeof entry.requestId !== 'string' || !REQUEST_ID_PATTERN.test(entry.requestId)) return false;
  return entry.resolution === 'granted' || entry.resolution === 'denied';
}

const EMBEDDER_TO_WORKSPACE_VALIDATORS = {
  [CLOSE_ACTIVE_TAB]: function () {
    return true;
  },
  [OPEN_AI_KEYS_ACK]: function () {
    return true;
  },
  [PERMISSION_RESOLUTIONS]: function (data) {
    if (!Array.isArray(data.resolutions)) return false;
    if (data.resolutions.length > MAX_PERMISSION_RESOLUTION_ENTRIES) return false;
    return data.resolutions.every(isResolutionEntryValid);
  },
  [FOCUS_CHAT]: function (data) {
    // A chat's id is its first agent's id, so it takes the agent-id shape; absent asks for the chat root.
    return data.chatId === undefined || (typeof data.chatId === 'string' && AGENT_ID_PATTERN.test(data.chatId));
  },
  [PROVIDER_SIGN_IN_ACK]: function (data) {
    return typeof data.relay === 'boolean' && (data.reason === undefined || typeof data.reason === 'string');
  },
  [EMBEDDER_CAPABILITIES]: function (data) {
    if (typeof data.canPopOut !== 'boolean') return false;
    return (
      isOptionalBoolean(data.opensExternalLinks) &&
      isOptionalBoolean(data.opensCustomSchemeLinks) &&
      isOptionalBoolean(data.opensLocalFiles) &&
      isOptionalBoolean(data.immersive) &&
      isOptionalBoolean(data.washesFirstRunExit) &&
      isOptionalBoolean(data.opensWorkspaceSettings) &&
      isOptionalBoolean(data.showsCoachMarks) &&
      isOptionalBoolean(data.declinesProviderRelay) &&
      isOptionalBoolean(data.locatesChromeAnchors) &&
      isOptionalBoolean(data.opensHelp) &&
      isOptionalBoolean(data.grantsMicrophoneOnRequest) &&
      isOptionalBoolean(data.drawsContextMenus)
    );
  },
  [REATTACH_WINDOW]: function (data) {
    return isWindowIdValid(data.windowId) && isFrameValid(data.frame);
  },
  [TEAR_OUT]: function (data) {
    return isWindowIdValid(data.windowId) && TEAR_OUT_PHASES.indexOf(data.phase) !== -1;
  },
  [OPEN_LINK]: function (data) {
    return isLinkUrlValid(data.url);
  },
  [IMMERSIVE_CHANGED]: function (data) {
    if (typeof data.on !== 'boolean' || typeof data.keyboardLocked !== 'boolean') return false;
    if (data.error === undefined) return true;
    return typeof data.error === 'string' && data.error.length <= MAX_IMMERSIVE_ERROR_LENGTH;
  },
  [CHROME_ANCHOR_BOX]: function (data) {
    return isChromeAnchorValid(data.anchor) && isChromeAnchorBoxValid(data.box);
  },
  [WORKSPACE_COLOR]: function (data) {
    return typeof data.hex === 'string' && WORKSPACE_COLOR_HEX_PATTERN.test(data.hex);
  },
};

function isDebugLoggingEnabled() {
  try {
    if (typeof window !== 'undefined' && window.MINDS_DEBUG_EMBED) return true;
    return typeof localStorage !== 'undefined' && localStorage.getItem('minds-debug-embed') === '1';
  } catch (e) {
    return false;
  }
}

function debugLog(side, direction, type, origin) {
  // Types and origins only -- payloads may carry ids worth keeping quiet.
  if (!isDebugLoggingEnabled()) return;
  // eslint-disable-next-line no-console
  console.debug('[embed-contract ' + side + '] ' + direction + ' ' + type + (origin ? ' (' + origin + ')' : ''));
}

function dispatchValidated(validators, handlers, data, side, origin) {
  const validator = validators[data.type];
  if (validator === undefined) {
    // Unknown (or wrong-direction) type: ignored, per the tolerant policy.
    debugLog(side, 'ignored', String(data.type), origin);
    return;
  }
  if (!validator(data)) {
    debugLog(side, 'rejected-payload', data.type, origin);
    return;
  }
  debugLog(side, 'received', data.type, origin);
  const handler = handlers[data.type];
  if (handler) handler(data);
}

/**
 * The workspace side of the contract (runs inside the embedded iframe, or
 * top-level on a direct visit -- the code is identical; with no embedder the
 * outbound messages simply have no listener).
 *
 * `handlers` maps EMBEDDER_TO_WORKSPACE types to callbacks receiving the
 * validated message object. Returns `{ send(type, payload), dispose() }`;
 * `send` posts a workspace->embedder message to `window.parent`.
 * `targetOrigin` is deliberately `'*'`: the proxy's `frame-ancestors`
 * enforcement means only an allowed embedder can be the parent at all.
 */
export function createWorkspaceEndpoint(options) {
  const handlers = (options && options.handlers) || {};
  // Bind to the window that exists at creation time so dispose() detaches
  // from the same window it attached to (unit tests swap the global between
  // creation and teardown).
  const boundWindow = window;
  function onMessage(event) {
    // Only the direct parent document may drive the workspace. A nested
    // third-party iframe can post to this window but can never satisfy
    // `event.source === window.parent`.
    if (event.source !== boundWindow.parent) return;
    const data = event.data;
    if (!data || typeof data !== 'object' || typeof data.type !== 'string') return;
    dispatchValidated(EMBEDDER_TO_WORKSPACE_VALIDATORS, handlers, data, 'workspace', event.origin);
  }
  boundWindow.addEventListener('message', onMessage);
  return {
    send: function (type, payload) {
      debugLog('workspace', 'sent', type, '');
      boundWindow.parent.postMessage(Object.assign({ type: type }, payload || {}), '*');
    },
    dispose: function () {
      boundWindow.removeEventListener('message', onMessage);
    },
  };
}

/**
 * The embedder side of the contract (runs in the trusted Imbue Studio chrome page).
 *
 * `getFrameWindow` returns the content iframe's `contentWindow` (or null
 * when no workspace is mounted); `isExpectedOrigin(origin)` confirms the
 * sender's origin belongs to the workspace-origin family the chrome
 * navigated the iframe to. `handlers` maps WORKSPACE_TO_EMBEDDER types to
 * callbacks receiving the validated message object plus the event origin.
 */
export function createEmbedderEndpoint(options) {
  const handlers = options.handlers || {};
  const getFrameWindow = options.getFrameWindow;
  const isExpectedOrigin = options.isExpectedOrigin || function () { return true; };
  const boundWindow = window;
  function onMessage(event) {
    const frameWindow = getFrameWindow();
    if (!frameWindow || event.source !== frameWindow) return;
    if (!isExpectedOrigin(event.origin)) {
      debugLog('embedder', 'rejected-origin', String(event.data && event.data.type), event.origin);
      return;
    }
    const data = event.data;
    if (!data || typeof data !== 'object' || typeof data.type !== 'string') return;
    dispatchValidated(WORKSPACE_TO_EMBEDDER_VALIDATORS, handlers, data, 'embedder', event.origin);
  }
  boundWindow.addEventListener('message', onMessage);
  return {
    send: function (type, payload) {
      const frameWindow = getFrameWindow();
      if (!frameWindow) return;
      debugLog('embedder', 'sent', type, '');
      frameWindow.postMessage(Object.assign({ type: type }, payload || {}), '*');
    },
    dispose: function () {
      boundWindow.removeEventListener('message', onMessage);
    },
  };
}
