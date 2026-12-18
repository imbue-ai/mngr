# The Imbue Studio embed contract

Version: 25 (tracks `CONTRACT_VERSION` in
`apps/minds/imbue/minds/desktop_client/static/embed_contract.js`)

The Imbue Studio chrome (the "embedder") displays workspace content in a
cross-origin `<iframe>`, both in the Electron app and in plain-browser mode.
This document is the complete, auditable definition of the messaging boundary
between them. The runtime implementation is the `embed_contract.js` module,
which is the ONLY place either side may touch `postMessage` or register
`message` listeners -- ratchet tests in this repo and in
default-workspace-template enforce that confinement, so this file plus that
module are the entire surface to review.

The chrome's front end bundles the module, importing that file from where it
lives (`apps/minds/frontend/src/embedContract.ts`), so the chrome needs nothing
served to it to speak the contract. The backend still serves the same file at
`/_static/embed_contract.js`. The workspace UI (system_interface) bundles it
too, fetched at build time from the mngr commit the template pins into
`system/vendor/mngr-assets/apps/minds/imbue/minds/desktop_client/static/embed_contract.js`,
so both sides always ship from one source of truth (skew is possible between
releases; see Compatibility).

## Security model

Three invariants carry the whole design:

1. **The fronting proxy owns embedding policy.** `mngr_forward` (locally;
   the share stack later) appends `Content-Security-Policy: frame-ancestors`
   to every proxied workspace response: `'self'` + the workspace's own
   origin family + the origins passed via `--embedder-origin`. Because the
   browser refuses to render a workspace frame for any other embedder,
   *being framed at all proves the embedder was allowed* -- the workspace
   needs no allowlist of its own.
2. **Structural source checks.** The workspace honours only messages with
   `event.source === window.parent`; the embedder honours only messages with
   `event.source === contentFrame.contentWindow`. Nested third-party frames
   inside workspace apps can hold window references but cannot forge either
   identity.
3. **Embedder-side origin check.** The embedder additionally verifies
   `event.origin` belongs to the workspace-origin family it navigated the
   iframe to (it knows the family: it set `iframe.src`).

A workspace shared with the signed-in account (`specs/shared-with-me/spec.md`,
S11) bends the first and third invariants, and only inside the desktop app:
its gateway's `frame-ancestors` admits the workspace's own family and the
hosted chrome, so the Electron shell strips that one directive from the
responses of a listed share's hosts in its own session partitions, where it is
the trusted embedder of its own windows; and the embedder's expected origin
for such a frame is the share's domain (a label under it) rather than the
local forward family. The structural source check is untouched.

Given (1), outbound messages use `targetOrigin: '*'` -- a disallowed
embedder can never load the frame, so there is no one else to leak to.

Payloads that carry ids are validated against conservative server-issued
shapes on receive (and re-validated by anything that builds a URL from them);
see the `*_PATTERN` constants in the module.

## Message inventory (v25)

### workspace -> embedder

| Type | Payload | Meaning |
|---|---|---|
| `minds:open-request-modal` | `{ requestId }` | Open the shell's permission-request modal focused on this request. |
| `minds:open-help` | `{ agentId?, errorDetails? }` | Open the get-help / report-a-bug modal, optionally scoped to a workspace. `errorDetails` is the failure a "Report a bug" was pressed on: the sentence the user saw, then everything under it, at most `MAX_HELP_ERROR_DETAILS_LENGTH` (16384) characters (a longer or non-string value drops the message). The desktop app shows it under "Details attached to this report", files it with the report as its error details, and opens the form on the report rather than agent help; agent help is offered while the workspace is responding, as the titlebar's bug button offers it. Sent only to an embedder that said `opensHelp: true` with `minds:embedder-capabilities`. |
| `minds:open-ai-keys-page` | `{ hostId? }` | Open the AI-key mint modal for this workspace. The embedder replies with `minds:open-ai-keys-ack`. |
| `minds:bring-app-to-front` | `{}` | OAuth finished in the external browser; raise the app window (Electron) / no-op (plain browser). |
| `minds:open-share-settings` | `{ serviceName?, coachMark? }` | Open the shell's share panel for this workspace: Settings floated over the workspace, at Workspace & apps > Sharing, on that service's page, or on the whole workspace's when `serviceName` is absent. A present name must match `SERVICE_NAME_PATTERN`. `coachMark` asks the chrome to point a bubble at one control of the Sharing page: the one value is `mobile-access`, the control that emails a link for a phone. Any other value is ignored, and Sharing opens with no bubble. Sent with a `coachMark` only to an embedder whose `embedder-capabilities` carries `showsCoachMarks: true`. Ignored in a workspace someone else shared with the account, which a guest cannot share on. Fire-and-forget (no ack). |
| `minds:workspace-ready` | `{ opensLinks?, opensCustomSchemeLinks?, reportsChatOnScreen?, reportsProviderChooserOnScreen? }` | This document's endpoint is listening; the embedder may send what it held for it. Sent once per page load, after the workspace registers its handlers. `opensLinks: true` promises the page handles `minds:open-link`, external links included; `false` or absent means it does not. `opensCustomSchemeLinks: true` promises it takes custom-scheme links (`slack:`, `vscode:`) in `minds:open-link` too. `reportsChatOnScreen: true` promises `minds:chat-on-screen`. `reportsProviderChooserOnScreen: true` promises `minds:provider-chooser-on-screen`, and that `minds:focus-chat` without a `chatId` shows the chat root window. A value that is not a boolean rejects the message. |
| `minds:chat-on-screen` | `{ chatId }` | This chat's transcript is drawn in a window the user can see. Sent once per chat page load, from the chat page itself; the chat root and the shell forward it up unchanged like every other `minds:` message. The chrome's cover over a new workspace lowers itself once the workspace's first chat says this, or the provider chooser is on screen; over a workspace created with an app it says the workspace is ready and waits for **Continue** instead. |
| `minds:provider-chooser-on-screen` | `{}` | The AI-provider chooser is drawn in a window the user can see. Sent once per chat root page load, by the page that draws the chooser. The chrome's cover over a new workspace answers this as it answers `minds:chat-on-screen`, without waiting for the first chat: whichever chat ends up behind the chooser, the user's next step is to pick a provider. |
| `minds:first-run-provider-step` | `{ isPending }` | Whether the first run's provider page covers the workspace. `true` when the page goes up: the chrome keeps its own frame (title bar and window ground) in the first run's cream while it is, rather than the workspace's color. `false` when the owner has connected a provider or skipped: a chrome whose `minds:embedder-capabilities` carried `washesFirstRunExit: true` grows the workspace's color from the window's center until it covers the window, which takes `FIRST_RUN_EXIT_COVER_MS` (560 ms), and lifts it shortly after; the workspace keeps its page up that long and then takes it down, under the color. Sent to any other chrome too, which ignores it, and the workspace then takes the page down at once. |
| `minds:provider-sign-in` | `{ url, flowId }` | A provider sign-in is waiting on the user in a browser. The embedder listens for the sign-in's loopback callback, relays it into the workspace's flow `flowId`, and opens `url`. It replies with `minds:provider-sign-in-ack`. |
| `minds:provider-sign-in-end` | `{ flowId }` | The sign-in `flowId` has ended (signed in, failed, or abandoned); the embedder stops listening on its port. Fire-and-forget (no ack). |
| `minds:pop-out-window` | `{ windowId, title, width, height }` | Open this window in a desktop window of its own beside the Imbue Studio window (the pull-out-window spec). `width` and `height` are the window's rendered size in CSS px. Sent again for a window already out to show its popout. |
| `minds:window-drag-started` | `{ windowId, title, width, height, grabX, grabY }` | A drag of the window's title bar began (or the dragged window changed size mid-drag); `grabX`, `grabY` are where inside the window the pointer holds it. The embedder watches the cursor from here and reports each step with `minds:tear-out`, since the shell's own pointer events stop at the Imbue Studio window's edge on some platforms. |
| `minds:window-drag-ended` | `{ windowId, isDetached, isCancelled? }` | The shell's own drag gesture ended: `isDetached` is true when the shell detached the window (its release arrived while torn out); `isCancelled` is true for a cancel (Escape), which drops any popout being dragged, and false for a release, after which a popout that is out stays and the embedder sends `minds:tear-out` `released`. The shell takes the embedder's last `minds:tear-out` word on the drag even when it lands after its own release. A shell that omits `isCancelled` is taken at its `isDetached`. |
| `minds:open-external` | `{ url }` | Open this external link outside the workspace: a web link in the user's default browser, a `mailto:`, `tel:` or custom-scheme link in the app the system has for it once the user confirms it in a dialog (or has chosen to always allow that kind of link from the workspace). `url` is an absolute `http:`, `https:`, `mailto:`, `tel:` or custom-scheme URL of at most `MAX_OPEN_LINK_URL_LENGTH` (8192) characters; a custom scheme is any the browser does not load itself (not `file:`, `data:`, `blob:`, `about:`, `javascript:`, `ws:` and the like). The workspace sends it for an external link no app of its own is registered for, and only to an embedder that said `opensExternalLinks: true` (and, for a custom-scheme link, `opensCustomSchemeLinks: true`) or for an external link that embedder handed over with `minds:open-link`. |
| `minds:open-local-files` | `{}` | Open the shell's Settings over the workspace, at Workspace & apps > Permissions, on the Local files section, where the user shares files and folders from this computer with the workspace and turns syncing on. Sent only to an embedder whose `embedder-capabilities` carries `opensLocalFiles: true`. |
| `minds:open-workspace-settings` | `{ group? }` | Open the shell's Settings over the workspace, at Workspace & apps, on that page of the workspace's own settings (`general`, `backup`, `updates`, `suggestions`), or on General when `group` is absent or names a page this chrome does not have. A present `group` must match `WORKSPACE_SETTINGS_GROUP_PATTERN` (`^[a-z-]{1,32}$`). Sent only to an embedder whose `embedder-capabilities` carries `opensWorkspaceSettings: true`. Fire-and-forget (no ack). |
| `minds:detached-windows` | `{ windows: [{ windowId, title }] }` | The pulled-out windows of the sending shell's active desktop, with their titles (at most 128). Sent when the shell announces ready and whenever the set or a title changes; a popout closes itself when its own window is absent, so a solo shell sends a report without its own window only once the return is saved. |
| `minds:highlight-chrome` | `{ anchor }` | Ring one of the chrome's own controls while the workspace's tour talks about it: `anchor` is one of `workspace-switcher`, `permissions`, `settings`, `share`, `help`, or `null` to clear the ring. `workspace-switcher` rings the titlebar's workspace button, `permissions` and `settings` both ring the Settings gear (a workspace's permissions and settings live in Settings), `share` rings the titlebar's Share button, and `help` rings Report a bug. Fire-and-forget (no ack); the tour's words never depend on the ring, so a chrome that ignores it reads the same. |
| `minds:locate-chrome-anchor` | `{ anchor }` | Say where one of the chrome's own controls is drawn: `anchor` is one of the anchors `minds:highlight-chrome` takes, and names the same control. The embedder answers with `minds:chrome-anchor-box`. The workspace's tour asks while a card is up, so that a card about the control points at it wherever the chrome draws it. Sent only to an embedder whose `embedder-capabilities` carries `locatesChromeAnchors: true`; with any other, the workspace guesses the control's place. |
| `minds:immersive-request` | `{ windowId, on }` | Enter (`on: true`) or leave (`on: false`) immersive mode for this window: the chrome takes the workspace frame Fullscreen-API fullscreen, locks the keyboard so every key reaches the frame (Escape included; holding Escape is Chromium's own way out), and silences its own accelerators and key relays while it lasts (`specs/screen-studio-integration/spec.md`). Sent only to a chrome whose `minds:embedder-capabilities` carried `immersive: true`, and synchronously from the user's click when entering, so the chrome receives it inside the gesture's transient activation. The chrome answers with `minds:immersive-changed`. |
| `minds:request-microphone` | `{}` | A page of the workspace asked for the microphone, and its frame refused it (the page's permissions policy does not allow `microphone`). A page sends it where the embedder said `grantsMicrophoneOnRequest: true`, and from a frame the embedder frames directly, which hears no capabilities; an embedder that gave the frame the microphone drops it. The embedder decides the workspace's microphone: with no answer kept for the workspace it asks the user in its own prompt, naming the workspace; an Allow, asked or kept, loads the workspace's frame again with the microphone given, so the page that asked is replaced by one that has it; a kept Don't allow turns the page down with a notice of where to change the answer, which is not stacked while one is still showing. On a refusal nothing more happens, and a later request may ask again. Fire-and-forget (no ack). |
| `minds:titlebar-wanted` | `{ isWanted }` | Whether the workspace wants the chrome's title bar on screen. A workspace's phone layout sends `false` while a window fills the screen, and `true` on its home screen; it sends where it stands when it is first drawn, and again whenever that changes. A chrome drawing its own phone layout gives the bar's room to the workspace frame while `false` stands, and puts the bar back on `true`; a chrome on a wider window ignores the message. A frame the chrome navigates or reloads starts with the bar wanted, and so does one the chrome covers with its own notice that nothing answers at the workspace's address (stopped, starting), which it loads anew once something does; a page the workspace loads itself says where it stands when it is first drawn, as any page does, and until it does the chrome keeps what the page before it said. A value that is not a boolean rejects the message. |

### embedder -> workspace

| Type | Payload | Meaning |
|---|---|---|
| `minds:close-active-tab` | `{}` | The close-tab shortcut fired while this workspace was displayed; close the focused window. |
| `minds:open-ai-keys-ack` | `{}` | An Imbue Studio chrome is present and has opened (or will open) the mint modal. With no chrome (direct share visit) no ack arrives and the workspace shows its fallback text. |
| `minds:permission-resolutions` | `{ resolutions }` | Permission-request verdicts, `{ requestId, resolution }` each. Sent as the workspace's recent-verdicts snapshot when its frame (re)loads, and with one entry the moment the user resolves a request. |
| `minds:provider-sign-in-ack` | `{ relay, reason? }` | Answer to `minds:provider-sign-in`: `relay` is true when the embedder is listening for the callback and opened the page, false when it cannot relay. `reason` says why not: `port_taken` (something already answers on the callback port), `no_forward_channel`, or `no_browser`. With no chrome no ack arrives; the workspace treats that as false and offers its manual flow. |
| `minds:focus-chat` | `{ chatId? }` | The user opened a chat's notification; show that chat. Which window it lands in is the workspace's choice. Without `chatId`, show the chat root window: a released chrome that enters a new workspace while its welcome chat is still being seeded sends that as the workspace announces itself, so the provider chooser can come up before the welcome chat exists, and only to a workspace whose `minds:workspace-ready` carried `reportsProviderChooserOnScreen: true`. The current chrome sends none as it enters a new workspace: the workspace opens its own first chat and puts it on screen itself. Sent only after the workspace announces `minds:workspace-ready`; fire-and-forget from there (no ack). |
| `minds:embedder-capabilities` | `{ canPopOut, opensExternalLinks?, opensCustomSchemeLinks?, opensLocalFiles?, immersive?, washesFirstRunExit?, opensWorkspaceSettings?, showsCoachMarks?, declinesProviderRelay?, locatesChromeAnchors?, opensHelp?, grantsMicrophoneOnRequest?, drawsContextMenus? }` | What this chrome can do, sent right after `minds:workspace-ready`. `opensExternalLinks: true` says it takes `minds:open-external`, and `opensCustomSchemeLinks: true` that it takes custom-scheme links there too; `false` or absent means the workspace opens those links itself. `opensLocalFiles: true` says it takes `minds:open-local-files`; `false` or absent means it does not. `immersive: true` says it takes `minds:immersive-request`; `false` or absent means the workspace hides its immersive control. `washesFirstRunExit: true` says it covers the window in the workspace's color on `minds:first-run-provider-step`'s `isPending: false`; `false` or absent means the workspace takes its provider page down at once. `opensWorkspaceSettings: true` says it takes `minds:open-workspace-settings`; `false` or absent means it does not. `showsCoachMarks: true` says it draws the bubble `minds:open-share-settings`'s `coachMark` asks for; `false` or absent means it does not. `declinesProviderRelay: true` says it relays no provider sign-in, so the workspace sends it no `minds:provider-sign-in` and opens the sign-in's page itself; `false` or absent means the workspace asks for a relay of each sign-in. `locatesChromeAnchors: true` says it answers `minds:locate-chrome-anchor`; `false` or absent means the workspace guesses where the chrome's controls are. `opensHelp: true` says it opens its get-help / report-a-bug modal for `minds:open-help`; `false` or absent means the workspace offers no button that sends it. `grantsMicrophoneOnRequest: true` says the chrome held the microphone back from this frame and takes `minds:request-microphone`; `false` or absent means it does not, and a page that finds its frame without the microphone says so itself. `drawsContextMenus: true` says a native menu shows for any right-click a page leaves alone, so a page leaves it those on text being edited, a selection, a plain link and, on macOS, text ([desktop-app.md](./desktop-app.md), "Right-click menu"); both chromes send it, since the desktop app draws one and a browser draws its own around the web chrome. `false` or absent means a page draws every right-click menu itself. A workspace that never receives it (an older chrome, a plain browser) keeps its pull-out gesture off, opens external links itself, offers no way to reach the Local files settings or the workspace settings, never asks for immersive mode, offers no suggestion that needs the chrome to draw, guesses where the chrome's controls are, offers no Report a bug button, never asks for the microphone, and, under an older chrome, draws every right-click menu itself; at the top of a plain browser's tab a page leaves the browser's own menu the right-clicks `drawsContextMenus: true` would. |
| `minds:tear-out` | `{ windowId, phase }` | A step of the title-bar drag the embedder watches: `"out"` (the cursor left the Imbue Studio window by the tear-out distance and a popout follows it; the shell detaches the window, saved at once so the popout's own shell reads it, and hides it), `"in"` (the cursor came back and the popout is gone; the shell brings the window back and shows it again), or `"released"` (the button came up while out; the shell ends its gesture, the detach already saved). A word that lands after the shell's own release of the drag still stands (see `minds:window-drag-ended`). |
| `minds:reattach-window` | `{ windowId, frame? }` | Return a pulled-out window to the desktop, shown and raised: at `frame` (`{ x, y, width, height }` in fractions of the workspace surface, which is the frame's whole viewport; the receiver maps it onto its own backdrop and clamps it) when given, else at its kept frame. This desktop app sends no `frame`. |
| `minds:open-link` | `{ url }` | Open this link where the workspace opens it: for a local URL, the window of the app whose `<label>.localhost` host it is on, or of the app registered at its port when its host is `localhost`, `127.0.0.1`, or `[::1]`, else the in-workspace browser; the app's own window for one of this workspace's app addresses, its share addresses included; a refusal notice for another workspace's address; an external link in the app of the workspace registered for it, else back out with `minds:open-external`. `url` is an absolute `http:`, `https:`, `mailto:`, `tel:` or custom-scheme URL of at most `MAX_OPEN_LINK_URL_LENGTH` (8192) characters. The desktop app sends it in place of opening a popup (`target="_blank"`, `window.open`) the workspace's page asked for, or of an external page replacing one of the workspace's frames, and only to a page that announced `opensLinks: true`; a custom-scheme link, only to one that announced `opensCustomSchemeLinks: true` too. |
| `minds:chrome-anchor-box` | `{ anchor, box }` | Where the control a `minds:locate-chrome-anchor` asked about is drawn: `box` is `{ left, top, width, height }` in CSS px of the workspace frame's own viewport, so a control of the title bar above the frame has a negative `top`: four finite numbers, the size not negative; `null` when the chrome does not show that control (Share in a workspace someone else shared with the account, say). It says nothing but where the control is. |
| `minds:immersive-changed` | `{ on, keyboardLocked, error? }` | Immersive mode is now on or off. `keyboardLocked` says whether the keyboard lock was obtained (a plain browser may refuse it, or ask the user once, while fullscreen stands: immersive mode is then on without the lock). `error` is a short string (at most 256 characters) when a `minds:immersive-request` could not be honoured, most often because fullscreen was refused after the gesture's activation had expired. Sent after every change, including one the chrome made on its own: the user held Escape, the OS or the browser left fullscreen, the frame navigated to another workspace. Immersive mode is never persisted or restored. |
| `minds:workspace-color` | `{ hex }` | The workspace's color changed: `hex` is the new color as `#rrggbb`. Sent whenever the chrome learns of a new color for the mounted workspace, whichever Imbue Studio window the user picked it in, and as a snapshot right after `minds:workspace-ready`, so a page that loaded mid-change catches up. The workspace wears the hex at once and then re-reads its own `color` label, which has the last word. Fire-and-forget (no ack). |

The chrome also posts, with the same `{ type, ...fields }` envelope, a
notification's `destination`: a message whose type an app's manifest
registers (`minds:show-routine`, say) rather than one of the types above. The
module's own validators never see it -- the workspace shell's page relays
such a message from `window.parent` to the registered app by the manifest
(default-workspace-template's desktop contracts, section 5.6) -- and the chrome
sends it only after `minds:workspace-ready`, fire-and-forget like
`minds:focus-chat`. A workspace with no app registered for the type ignores it.

`minds:open-ai-keys-ack`'s semantic is "an Imbue Studio chrome is present" --
NOT "the desktop app is present". Plain-browser chrome acks too.

`minds:provider-sign-in-ack` answers whether THIS chrome can relay: the relay
binds a loopback port on the machine the chrome's backend runs on, which is
also where the browser it opens runs. A chrome that cannot bind the port acks
with `relay: false` rather than staying silent, so the workspace moves to its
manual flow at once instead of waiting out its timeout. `reason: "port_taken"`
is the one refusal a retry can clear: the provider's CLI draws its callback
port at random, so the workspace may start the sign-in again on a fresh port
before falling back. Any other reason, or none, means this chrome cannot relay.

`permission-resolutions` is a display channel, not a decision channel: it
flips the workspace's in-chat cards to their verdicts without waiting for the
agent transcript's own resolution message to make the round trip, and the
transcript's classified resolution takes over once it lands. The single-entry
send goes exclusively to the frame showing the workspace that ASKED (the
chrome knows, from the request's card, which names the workspace on the
request's host and not the agent id the request carries); the load-time
snapshot is what
makes missing it harmless: the workspace's verdict cache is page-scoped, so
whenever the chrome (re)loads a frame it pushes that workspace's newest
verdicts from the desktop client's response event log
(`/ui/api/inbox/resolutions`) -- scoped to the mounted workspace's own
requests, so verdicts never read across workspace boundaries. The workspace
never has to ask, time, or retry anything.

## Compatibility policy (tolerant)

- No version field travels on the wire.
- Receivers ignore unknown message types silently.
- A shipped type's existing fields never change meaning, and its direction
  never changes. Evolve by adding new types, or by adding optional fields to
  an existing type.
- Receivers ignore unknown payload fields on known types, so an optional field
  a receiver predates is simply not read.

This lets a newer chrome face an older workspace (and vice versa)
indefinitely: the intersection of types both sides know keeps working, and
everything else degrades to a no-op.

## Debug logging

Set `localStorage['minds-debug-embed'] = '1'` (or `window.MINDS_DEBUG_EMBED = true`,
or `MINDS_DEBUG_EMBED=1` for the Electron app) and both endpoints log every
sent / received / ignored / rejected message -- type and origin only, never
payloads -- to the console.

## Out-of-band signals (NOT part of this contract)

- The Electron main process re-validates ids with its own copies of the
  shape patterns before building URLs (never trust the renderer). Those
  constants live in `electron/main.js` and mirror this module's.
- Which popups and frame navigations become `minds:open-link` is the
  Electron main process's decision (`electron/link-routing.js`). The chrome
  page reports each window's mounted workspace and whether it announced
  `opensLinks` to main over IPC, and main hands a popup's URL back to that
  page to send. An external one is handed back only when the workspace's own
  page asked for it (its referrer, or the navigating frame's page, is on the
  workspace's origin family), since the Imbue Studio page opens external
  links of its own. `minds:open-external` travels the other way over IPC;
  main re-checks that the URL is external or custom-scheme, and asks before
  a `mailto:`, `tel:` or custom-scheme link. A custom-scheme link (`paseo:`,
  `slack:`) becomes `minds:open-link` only for a workspace that announced
  `opensCustomSchemeLinks: true`: a popup its own pages (or a noreferrer
  link, since the Imbue Studio page opens no custom-scheme link itself) asked
  for, or a launch from any frame but the window's own page, an `about:blank`
  launcher frame and a server redirect included. Otherwise main asks before
  opening it in the app it belongs to. So does any other launch of another
  app Chromium would make for a page (a server redirect to a `mailto:` or
  `tel:` link, say), since main answers every `openExternal` permission
  request by asking first. The question offers to stop asking for
  that scheme's links from the workspace that asked, for `mailto:` and `tel:`
  too.
- Workspace health and URL state flow through the Imbue Studio backend's `/ui/ws`
  WebSocket channel, not through postMessage: the shell derives titlebar state
  from its own route plus the channel, identically in Electron and browser
  mode. (`minds:workspace-ready` above is not that signal. It reports a
  different fact -- that one *document* has its endpoint listening -- which
  nothing but that document can report, the WebSocket channel included.)

## Version history

- **1** -- initial reification of the pre-existing relay message set
  (`open-request-modal`, `open-help`, `open-ai-keys-page`+ack,
  `bring-app-to-front`, `close-active-tab`). `reload-crashed-view` (an
  Electron-internal crash-page affordance) was deliberately dropped: the
  desktop app handles a crashed window natively, and neither mode observes a
  crashed workspace iframe (Electron exposes no OOPIF process-gone signal).
- **2** -- added `permission-request-resolved` (embedder -> workspace),
  restoring the instant in-chat card flip that the deleted Electron content
  relay used to carry. Same postMessage path in Electron and plain browser;
  no Electron IPC is involved.
- **3** -- added `permission-resolutions` (embedder -> workspace): the
  workspace's recent-verdicts snapshot on every frame (re)load, so a rebuilt
  page never offers Approve/Deny for an already-decided request, plus the
  live one-entry flip on resolve; see `specs/permission_state.md` in this
  repo for the failure analysis. It supersedes v2's
  `permission-request-resolved`: v3 chromes no longer send that type and v3
  workspaces no longer handle it (mixed versions degrade to the
  transcript-driven flip), and the string `minds:permission-request-resolved`
  is retired -- never reuse it with a different meaning. Also added
  `open-share-settings` (workspace -> embedder), replacing the workspace's
  instructional share popup with a deep link to the shell's share panel. A
  well-shaped name for a service the shell does not recognize falls back to
  the whole workspace (`SharePanelModel.selectTarget`'s existing behavior
  for an unknown target).
- **4** -- added `focus-chat` (embedder -> workspace): the landing half of
  an agent message's notification click. The chrome navigates to the
  message's workspace and asks it to show the chat by chat id (a chat's id is
  its first agent's id); where the workspace puts it is the workspace's own
  choice, stated in the inventory table. A workspace on an older template
  never receives the ask and the user simply lands on the workspace.
- **5** -- added `workspace-ready` (workspace -> embedder): the workspace
  announces that its endpoint is listening. The embedder holds a `focus-chat`
  ask until it arrives, rather than guessing when a freshly-mounted frame's
  page is live -- a send into a document whose listener is not up yet is lost,
  and a frame's `load` event does not mean the page has run. Both halves of
  `focus-chat` shipped in v4, so every workspace that handles it also
  announces readiness. The `permission-resolutions` snapshot still goes on
  frame load (and once more shortly after), since v3 workspaces announce
  nothing.
- **6** -- added the pull-out window set (see `specs/pull-out-window/spec.md`):
  `pop-out-window`, `window-drag-started`, `window-drag-ended`, and
  `detached-windows` (workspace -> embedder), plus `embedder-capabilities`,
  `reattach-window`, and `tear-out` (embedder -> workspace). Window ids are validated against
  `WINDOW_ID_PATTERN` (`win-<hex>`), titles against the shell's 256-character
  bound, sizes as finite positive numbers, grab offsets as finite numbers, and
  a frame as four finite numbers the receiver clamps. A shell whose vendored snapshot predates v6
  never sees `embedder-capabilities`, so its gesture stays off; a v6 shell
  facing an older chrome sends messages the chrome ignores. Every v6 chrome
  sends `reattach-window`'s frame in fractions of the workspace surface; a
  shell that reads them as fractions of its backdrop puts a dropped window
  back the taskbar's share shorter. `window-drag-ended` gained an optional
  `isCancelled` after v6 first shipped: a chrome that reads it keeps a
  popout that is out on any release and says `released`, and a shell that
  sends it takes that late word; each side facing an older other falls back
  to `isDetached`.
- **7** -- added `provider-sign-in` (workspace -> embedder) and its
  `provider-sign-in-ack` (embedder -> workspace): the workspace hands the
  chrome a provider's authorize URL, and the chrome relays the sign-in's
  loopback callback into the workspace's flow, so signing in to Claude or
  ChatGPT needs no pasted code. `provider-sign-in-end` (workspace ->
  embedder) says the sign-in is over, so the chrome frees its port. The chrome re-validates the URL (provider
  host, loopback `redirect_uri`, `state`) before it listens or opens anything.
- **8** -- added `open-link` (embedder -> workspace) and the optional
  `opensLinks` field on `workspace-ready` (the compatibility rule was
  reworded to allow optional fields). The
  desktop app denies a popup the workspace's page asked for that is not
  external, and hands its URL to the workspace instead of opening a bare
  window, when the workspace announced `opensLinks: true`. A workspace that
  announces nothing keeps getting the bare window; a v8 workspace facing an
  older chrome never receives `open-link` and its popups open as before. The
  URL must be an absolute `http:`, `https:`, `mailto:` or `tel:` URL within
  `MAX_OPEN_LINK_URL_LENGTH`. External popups (and an external page replacing
  one of the workspace's frames) the workspace's own pages asked for go to
  the workspace too, so an app of it can take them (`open:web`,
  `open:mailto`, `open:tel`); the workspace hands one no app takes back with
  the added `open-external` (workspace -> embedder), sent only to a chrome
  whose `embedder-capabilities` carries the added optional
  `opensExternalLinks: true`, or for an external link that chrome handed
  over with `open-link`. The desktop app asks before opening a
  `mailto:` or `tel:` link.
- **9** -- added `highlight-chrome` (workspace -> embedder): the workspace
  shell's tour asks the chrome to pulse a ring around one of its own controls
  (the table above says which control each anchor rings) while a card
  talks about it, and to clear the ring when the card goes. The card's words
  never depend on the ring: an older chrome ignores the type, and a plain
  browser has no chrome at all.
- **10** -- `open-link` and `open-external` may carry a custom-scheme URL
  (`slack:`, `vscode:`: any scheme the browser does not load itself), so an
  app of the workspace can take one. Added the optional
  `opensCustomSchemeLinks` field on `workspace-ready` (the workspace takes
  custom-scheme links in `open-link`) and on `embedder-capabilities` (the
  chrome takes them in `open-external`). Each side sends a custom-scheme URL
  only to a side that said so: an older chrome never hands one to the
  workspace, and a workspace facing an older chrome launches one no app of
  it takes itself, without a popup, since such a chrome shows a
  custom-scheme popup as an empty window.
- **11** -- added `open-local-files` (workspace -> embedder) and the
  optional `opensLocalFiles` field on `embedder-capabilities`. A workspace
  app (the Files app) offers "Manage connected files" only where the chrome
  said it takes `open-local-files`; the chrome opens the workspace's
  Permissions at the Local files section. A v11
  workspace facing an older chrome never hears `opensLocalFiles` and offers
  nothing; a v11 chrome facing an older workspace is never asked.
- **12** -- added `immersive-request` (workspace -> embedder) and
  `immersive-changed` (embedder -> workspace), plus the optional `immersive`
  field on `embedder-capabilities`: the workspace Screen's immersive mode
  (`specs/screen-studio-integration/spec.md`, section 5). Only the top-level
  page can take the workspace frame Fullscreen-API fullscreen with the
  keyboard locked (`navigator.keyboard.lock()` rejects from any iframe), so
  the workspace asks and the chrome does it, silencing its own accelerators
  and key relays while it lasts. Window ids are validated against
  `WINDOW_ID_PATTERN`, the flags as booleans, the error as a short string. A
  workspace facing an older chrome never sees `immersive: true` and never
  asks; an older workspace ignores `immersive-changed`.
- **13** -- `open-share-settings`'s `serviceName` became optional: absent, the
  share panel opens on the whole workspace (what the workspace shell's tray
  share button of the multiplayer spec is to send). A chrome from before v13
  drops the nameless message, so that button would do nothing there; a v13
  chrome still takes the named form from an older workspace.
- **14** -- added the optional `reason` field on `provider-sign-in-ack`
  (`port_taken`, `no_forward_channel`, `no_browser`), so a workspace can tell a
  callback port that happens to be taken, which a fresh sign-in on a fresh port
  may clear, from a chrome that cannot relay at all. A chrome from before v14
  sends no reason, and the workspace falls back as before; an older workspace
  ignores it.
- **15** -- added `chat-on-screen` (workspace -> embedder) and the optional
  `reportsChatOnScreen` field on `workspace-ready`: the creation page's wash
  stays over a new workspace until its welcome chat is really on screen, which
  only the chat's own page can tell. A chrome from before v15 ignores both. A
  workspace from before v15 announces no `reportsChatOnScreen`, so a v15 chrome
  knows the report will never come and lifts the wash once the seed has
  answered rather than waiting out its bound.
- **16** -- added `provider-chooser-on-screen` (workspace -> embedder) and the
  optional `reportsProviderChooserOnScreen` field on `workspace-ready`, and
  `focus-chat`'s `chatId` became optional (absent: show the chat root
  window). The creation page sends the nameless `focus-chat` as a new
  workspace announces itself and lifts its wash once the chooser is on screen,
  without waiting for the welcome chat's seed. A chrome from before v16
  ignores the report and keeps waiting for `chat-on-screen`. A workspace from
  before v16 announces no `reportsProviderChooserOnScreen`, so a v16 chrome
  never sends it the nameless `focus-chat` (which its validator would drop)
  and waits for its welcome chat as before.
- **17** -- added `first-run-provider-step` (workspace -> embedder), the
  shared `FIRST_RUN_EXIT_COVER_MS`, and the optional `washesFirstRunExit` field
  on `embedder-capabilities`: the chrome stays in the
  first run's cream while the provider page covers a new workspace, and grows
  the workspace's color over the window as the page comes down. A chrome from
  before v17 ignores the step report, so a v17 workspace, seeing no
  `washesFirstRunExit`, takes its page down at once. A workspace from before
  v17 never reports the step, so a v17 chrome never holds its cream.
- **18** -- added `open-workspace-settings` (workspace -> embedder) and the
  optional `opensWorkspaceSettings` field on `embedder-capabilities`: the
  chat's suggestion strips have a disable link that also opens the workspace
  settings at their Suggestions group (`specs/chat-suggestions/spec.md`,
  section 4.9). The chrome opens Settings over the workspace, at Workspace &
  apps, on the page named, or on General for none or for one it does not
  have, so a newer workspace naming a page an older chrome lacks still lands
  on the workspace's settings. The group is validated against
  `WORKSPACE_SETTINGS_GROUP_PATTERN`. Ignored for a workspace shared with the
  account, as `open-share-settings` is, and such a workspace is not told
  `opensWorkspaceSettings`. A v18 workspace facing an older chrome never
  hears the capability and its link only disables; a v18 chrome facing an
  older workspace is never asked.
- **19** -- added the optional `coachMark` field on `open-share-settings`
  and the optional `showsCoachMarks` field on `embedder-capabilities`: the
  chat's "Access Studio from your phone" suggestion opens Settings on the
  workspace's Sharing with a bubble pointing at the control that emails a
  link for a phone (`specs/chat-suggestions/spec.md`, section 4.9). The one
  mark is `mobile-access`. The mark is not validated: a chrome ignores one it
  does not know and opens Sharing with no bubble, so a newer workspace naming
  a mark an older chrome lacks still lands on Sharing. The message stays
  ignored for a workspace shared with the account, and such a workspace is
  not told `showsCoachMarks`. A v19 workspace facing an older chrome never
  hears the capability and offers none of the suggestions that need the
  chrome to draw (the phone one, and the one whose card sits under the
  chrome's permissions button, which the chrome rings on `highlight-chrome`);
  a v19 chrome facing an older workspace is never sent a mark.
- **20** -- added the optional `declinesProviderRelay` field on
  `embedder-capabilities`: a chrome with no computer behind it (Imbue Studio in
  a browser) cannot listen for a provider sign-in's callback on the user's
  computer, and says so before any sign-in. The workspace then sends it no
  `provider-sign-in`, and opens the sign-in's page in a browser tab itself, at
  the click that asks for the sign-in. A v20 workspace facing an older chrome
  never hears the capability and asks for a relay of each sign-in, as before; a
  v20 chrome facing an older workspace is asked as before and answers that it
  cannot relay.
- **21** -- added `locate-chrome-anchor` (workspace -> embedder), its
  answer `chrome-anchor-box` (embedder -> workspace), and the optional
  `locatesChromeAnchors` field on `embedder-capabilities`: the workspace's
  tour asks where the control a card talks about is drawn, so the card points
  at it where the chrome puts it, which only the chrome knows: the workspace
  switcher follows the account's name, and the bar's other controls move with
  the window's width and with what else the bar shows. The capability says
  whether asking gets an answer, so the workspace asks only a chrome that
  answers, and places a card by its own guess until the answer for its control
  is in. A v21 workspace facing an older chrome never hears the capability,
  never asks, and places its card by its own guess; a v21 chrome facing an
  older workspace is never asked.
- **22** -- added the optional `opensHelp` field on `embedder-capabilities`,
  and the optional `errorDetails` field on `open-help`.
  The chrome says `opensHelp: true` because it answers `open-help` with its
  get-help modal; the workspace shows a Report a bug button (which sends
  `open-help`) only to a chrome that said so, so an embedder that does not
  handle it (a web client whose build names nowhere to file a bug report, a
  shared visit with no chrome) shows none.
  A workspace that predates the field keeps showing whatever it showed before;
  a v22 workspace facing an older chrome, which opens help but never says so,
  shows no button. `errorDetails` attaches the failure the button was pressed
  on to the report; an older chrome ignores the field and opens the form with
  nothing attached.
- **23** -- added `workspace-color` (embedder -> workspace): the chrome tells
  the workspace its color changed, so the workspace recolors the moment the
  user picks a new color rather than on its next restart, in every Imbue
  Studio window showing it. The workspace wears the hex, which is validated
  against `WORKSPACE_COLOR_HEX_PATTERN` (`#rrggbb`), at once and then
  re-reads its own `color` label, which has the last word. An older workspace
  ignores the unknown type; a workspace facing an older chrome never hears
  it and picks the color up on its next restart.
- **24** -- added `request-microphone` (workspace -> embedder) and the
  optional `grantsMicrophoneOnRequest` field on `embedder-capabilities`. In a
  browser the browser keys a frame's microphone to the top-level page, so a
  chrome there that delegated it would let one Allow given to the chrome reach
  every workspace it frames. Imbue Studio in a browser therefore frames each
  workspace without the microphone until the user allows it for that
  workspace, says so with the capability, and asks the user when a page of the
  workspace asks for it (`specs/workspace-microphone-permission/spec.md`, D18).
  A v24 workspace facing an older chrome never hears the capability and never
  asks; a v24 chrome facing an older workspace is never asked, and that
  workspace's dictation finds its frame without the microphone.
- **25** -- added `titlebar-wanted` (workspace -> embedder): a workspace's
  phone layout says whether it wants the chrome's title bar, so a chrome on a
  phone gives the bar's room to a window that fills the screen and shows the
  bar again on the workspace's home screen. An older chrome ignores the
  unknown type and keeps its bar; a chrome facing an older workspace never
  hears it and keeps its bar too.
- **26** -- added the optional `drawsContextMenus` field on
  `embedder-capabilities`. The desktop app draws one native menu, with the
  system's items alone (spelling suggestions, Look Up, the edit items, Copy
  Link, Share), for every right-click a page leaves to it, and a browser draws
  its own around the web chrome, so both chromes announce
  `drawsContextMenus`; a workspace page told so leaves it the right-clicks on
  text being edited, on a selection, on a plain link and, on macOS, on text,
  and draws its own menu for the rest. A v26 workspace facing an older chrome
  never hears the field and draws every menu itself, which the older chrome's
  subframe filter leaves alone; a v26 chrome facing an older workspace shows
  the native menu only where a page draws none of its own.
