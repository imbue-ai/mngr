# Security Boundaries Audit: Imbue Studio Electron App

Audit date: 2026-04-23

> **Partially superseded (2026-07, service-per-origin redesign).** This audit
> predates the move to host-keyed per-origin routing: workspace content now
> lives on `[<service>.]host-<hex>.localhost:<port>` origins, with every
> registered service on its own origin and one domain-scoped session cookie
> per workspace, instead of the system interface multiplexing services under
> `/service/<name>/...` with cookie `Path` rewriting and Service-Worker
> scoping described below. Intra-workspace service isolation is therefore
> enforced by the browser's origin isolation, not path scoping. The
> between-agent conclusions (origin isolation between workspaces, session
> cookie stripping before proxying, the separate Electron content session
> partition) still describe the current design.

## Architecture summary

The Imbue Studio desktop app uses a layered proxy architecture:

1. **Electron shell** (`electron/main.js`): Creates `BaseWindow` with multiple `WebContentsView` instances (chromeView, contentView, modalView -- the modalView hosts both the sidebar page and the inbox page). Manages window lifecycle and IPC.

2. **Desktop client** (FastAPI, `desktop_client/app.py`): Runs on `localhost:PORT`. Handles auth, agent discovery, and proxies `<agent-id>.localhost:PORT` subdomain requests to per-agent system interfaces.

3. **System interface** (`system-interface` CLI, source at `default-workspace-template/system/apps/system_interface/`): One per agent. Multiplexes agent services under `/service/<name>/...` paths. Handles cookie path rewriting, Service Worker registration, and HTML rewriting.

4. **Agent services**: Individual HTTP servers (web UI, terminal, API, etc.) running inside each agent's container.

## Question 1: Can an agent read cookies set by another agent?

**Via JavaScript: NO.** Each agent runs on its own subdomain (`agent-A.localhost:PORT` vs `agent-B.localhost:PORT`). These are different origins, so the browser's same-origin policy prevents JavaScript on one agent's pages from accessing another agent's cookies, DOM, or storage.

**Via the agent's backend code: Previously YES, now FIXED.** This was the main finding of this audit.

The desktop client sets a `minds_session` cookie on each agent's subdomain via the auth bridge (`/goto/{agent_id}/` -> `/_subdomain_auth`). The cookie is signed with `itsdangerous.URLSafeTimedSerializer` using a single signing key, and the payload is always the string `"authenticated"` (see `cookie_manager.py:13`). Every agent's subdomain gets an independently-minted cookie, but they are all functionally identical -- any one of them would be valid on any other agent's subdomain if it could be obtained.

Previously, the desktop client proxy (`_forward_workspace_http`) forwarded all request headers except `host` to the system interface, including the `minds_session` cookie. A malicious system interface could have extracted the cookie and reused it against other agents.

**Fix applied:** The proxy now strips the `minds_session` cookie from the `Cookie` header before forwarding to the system interface (see `app.py`, `_forward_workspace_http`). Auth is fully handled by the desktop client's middleware before the request reaches the proxy, so the system interface does not need to see the session cookie. Additionally, the Electron content views now use a separate session partition (`persist:workspace-content`), isolating the content cookie jar from the chrome and modal views.

## Question 2: Can an agent access localStorage created by another agent?

**NO.** localStorage is origin-scoped. `agent-A.localhost:PORT` and `agent-B.localhost:PORT` are different origins, so they have completely separate localStorage, sessionStorage, and IndexedDB storage.

Note: Content views now use a separate Electron session partition (`persist:workspace-content`), while the chrome and modal views (the modal hosts the sidebar and inbox pages) use the default session. Even without this partition, web storage would still be scoped by origin per Chromium's standard behavior. The partition adds defense-in-depth by fully separating the content cookie jar from chrome-level cookies.

## Question 3: Can agents access cookies/localStorage used by the outer Imbue Studio app?

**Cookies: NO.** The desktop client's session cookie is set on the bare `localhost:PORT` origin as a host-only cookie (no `Domain` attribute). The code explicitly documents why `Domain=localhost` is not used:

```python
# app.py:256-261
# Set a host-only session cookie on the bare origin. We do NOT try to
# share the cookie across `<agent-id>.localhost` subdomains via
# ``Domain=localhost`` -- both curl and Chromium treat ``localhost`` as
# a public suffix and refuse to send such cookies to subdomains. Each
# subdomain gets its own cookie set on first visit, minted via the
# ``/goto/{agent_id}/`` auth-bridge redirect below.
```

The bare-origin `minds_session` cookie is never sent to `agent-X.localhost` subdomains. Agents cannot read it.

**localStorage: NO.** The desktop client's chrome UI pages load from `localhost:PORT` (e.g., `/_chrome`, `/_chrome/sidebar`). Agent content loads from `agent-X.localhost:PORT`. Different origins = separate localStorage.

**Electron IPC: NO.** The preload script (which exposes `window.minds` IPC bridge) is only loaded in chromeView and modalView. The contentView (where agent pages render) is created without a preload script (it uses a content-relay preload that exposes no `window.minds`), so agent pages cannot access Electron IPC.

## Detailed isolation mechanisms

### Cookie scoping

| Layer | Mechanism | Status |
|-------|-----------|--------|
| Between agents (browser-side) | Origin isolation: different subdomains | Secure |
| Between agents (backend-side) | Session cookie stripped by proxy before forwarding | Secure (fixed) |
| Between services within an agent | Cookie `Path` rewriting (`/service/<name>/`) | Secure |
| Between agents and desktop client | Host-only cookies, no `Domain=localhost` | Secure |
| Service Worker cookies | Scoped to `/service/<name>/` path | Secure |

### Web storage scoping

| Storage type | Scoping mechanism | Status |
|-------------|-------------------|--------|
| localStorage | Origin isolation | Secure |
| sessionStorage | Origin isolation | Secure |
| IndexedDB | Origin isolation | Secure |
| Service Worker cache | Service Worker scope (`/service/<name>/`) | Secure |

### Electron-level isolation

| Component | Current state | Risk |
|-----------|--------------|------|
| WebContentsView session | Content views use `persist:workspace-content` partition; chrome and modal use default session | Secure -- cookie jars separated between content and chrome |
| Content Security Policy | Not explicitly set by desktop client | Low -- agents control their own CSP |
| contextIsolation | Enabled on all views | Secure |
| nodeIntegration | Disabled on all views | Secure |
| Preload script | Only on chrome and modal views, NOT on contentView | Secure |

## Options considered for fixing the session cookie fungibility

### Option A: Strip the auth cookie in the proxy -- IMPLEMENTED

The desktop client proxy (`_forward_workspace_http`) strips the `minds_session` cookie from the `Cookie` header before forwarding to the system interface. Auth is fully handled by the desktop client's middleware before the request reaches the proxy -- the system interface does not need to see or validate the session cookie.

Implementation: In `_forward_workspace_http`, the `Cookie` header is parsed, the `minds_session` cookie is removed, and the remaining cookies are forwarded. Non-session cookies (e.g. service-specific cookies) are preserved.

Pros:
- Minimal code change
- No breaking changes to system interface behavior (services' own cookies still flow through)
- Defense-in-depth: even if Electron session sharing were misconfigured, the cookie would never reach agent code

Cons:
- If any system interface feature ever needs to verify auth (currently none do), it would need an alternative mechanism

### Option B: Per-agent session cookies (not implemented)

Make each subdomain's session cookie cryptographically bound to that specific agent ID. Change the cookie payload from `"authenticated"` to something like `f"authenticated:{agent_id}"`, and verify the agent ID when checking cookies.

Pros:
- Cookies are no longer fungible -- extracting agent A's cookie doesn't help with agent B
- No changes to the proxy layer

Cons:
- More complex than Option A
- The extracted cookie would still be usable against the same agent (less concerning)
- Does not prevent the system interface from seeing the cookie at all

### Option C (variant): Content session partitioning -- IMPLEMENTED

Rather than per-agent partitions (which would require complex cookie re-synchronization), a single shared content partition (`persist:workspace-content`) is used for all content views. The chrome and modal views (the modal hosts the sidebar and inbox pages) continue to use the default Electron session. A cookie sync mechanism copies `minds_session` cookies from the content partition to the default session so that chrome-level auth checks work.

This separates the content cookie jar from the chrome cookie jar, adding defense-in-depth. Agents remain origin-isolated within the content partition via standard Chromium same-origin policy.

Pros:
- Separates content and chrome cookie jars
- Simpler than per-agent partitions -- no need to track which partition each agent uses
- Cookie sync keeps chrome views authenticated

Cons:
- Agents share a single content partition (origin isolation still applies within it)
- Adds complexity in cookie synchronization between partitions

### Option D: Combine A + C (not implemented as originally described)

The implemented approach combines Option A with a variant of Option C -- cookie stripping in the proxy plus a shared content partition (rather than per-agent partitions).

## What was implemented

**Option A (cookie stripping) and a variant of Option C (shared content partition) are both implemented.** Option A directly prevents the session cookie from reaching system interfaces. The content partition provides defense-in-depth by separating content and chrome cookie jars at the Electron level.

## Addendum (2026-08): user-controlled SSH keys change the cloud trust model

The user-controlled-keys work (`blueprint/user-controlled-keys/plan-user-controlled-keys.md`) changes who is the authority over a cloud workspace's SSH trust material. Previously, the connector's bake-time host keys and the carve's cloud-init scripts owned a slice's trust material for its whole life; the service could (and, via cidata replay, accidentally did) rewrite the owner's `authorized_keys` at any VM restart.

Now the connector is trusted **exactly once per workspace, at lease handoff** (its recorded host keys become bootstrap-origin pins). *Adoption* then flips ownership to the user: the client rotates both sshd host keys to user-generated material (pinned user-origin, which bootstrap writes can never displace) and installs an in-VM reconciler that re-asserts the owner's `authorized_keys` and host key on every boot. From there, only the user's devices can update the pinning authority: the DEK-encrypted workspace record is the sole channel between devices, importers apply synced pins as user-origin material gated on the record's revision, and a served host key matching neither the pins nor an in-flight rotation is refused rather than re-trusted -- an operator re-key of a slice is correctly rejected by every device until the user explicitly re-adopts. This paragraph holds only for an account that has a master password; see the 2026-11 addendum on the default key below.

Two deliberate caveats bound what this guarantees:

- **Pre-strip operator access remains.** No static key is authorized anywhere on a slice, but the VM root and the container trust the tier's SSH CA, so an operator or the connector holding a fresh CA-signed certificate reaches them (imbue-ai/mngr-internal#850; certificates expire within hours and signing is an audited Vault operation, but the access exists). Operators keep box-level slice-helper access to slices regardless. A running slice's contents are therefore not private from the operator; what adoption guarantees is that the *service can never silently re-establish itself as the pinning authority* over the user's connections.
- **Boxes encrypt the slice storage at rest, with operator-held keys.** Every box's storage partition is a LUKS2 volume unlocked at boot by the box's TPM, with a per-box recovery passphrase in the tier's Vault (see the "Storage encryption" section of `docs/deploy/setup/host-pool-setup.md`). That defeats a pulled or replaced NVMe, OVH rescue mode without our key, and hardware decommissioning; it changes nothing about the operator, who holds the passphrase and reads the opened mapper as box root. It is encryption at rest against the supplier and physical access, not privacy from the service.
- **Stopped-workspace artifacts are operator-decryptable.** `mngr stop` uploads the slice VM's disks encrypted to a per-stop age identity, but that identity is wrapped by the **tier KEK** -- an operator-held key -- and stored on the workspace's connector row (see `docs/deploy/reference/workspace-stop-start.md`). Stopping a workspace parks its data in operator-decryptable storage; only the restic backups are encrypted under material the user alone holds (synced inside the DEK-encrypted record, which the connector cannot open for an account that has a master password; see the 2026-11 addendum on the default key below). That data includes the third-party credentials connected to the workspace: the VM's boot disk holds its latchkey credential store and, beside it, the key that store is encrypted with (`/root/.latchkey/machine_encryption_key`, kept on disk so the workspace's latchkey gateway comes back after a reboot with none of the user's devices online; see "Remote gateway package" in `libs/mngr_latchkey/README.md`). The same holds for a workspace on a VPS in the user's own cloud account, whose disk nothing here encrypts: a snapshot or backup the provider takes of it holds both. The directory is root's on the VM and is not mounted into the workspace container, so the workspace's own agents cannot read it.

For recovering from a lost or stolen device, see [the lost-device runbook](./deploy/reference/lost-device-runbook.md).

## Addendum (2026-10): web permissions and the Screen's agent-reachable routes

The workspace Screen (`specs/screen-studio-integration/spec.md`) adds two things worth recording here.

- **Web permissions.** The desktop app installed no permission handler before, so Electron's default applied: every permission request from any page was granted. `main.js` now installs `session.defaultSession.setPermissionRequestHandler` and `setPermissionCheckHandler` (decided by the pure functions in `electron/immersive-policy.js`). The grant-everything default is kept, written down, with one narrowing: `fullscreen`, `keyboardLock` and `pointerLock` are granted only to a frame whose top-level page is the chrome's own origin (the backend-served SPA). The cross-origin workspace iframe qualifies, since its top-level page is the chrome; the loading document (`file:`) and any other top-level page do not. The workspace frame's sandbox list gains `allow-pointer-lock`. Nothing about the content partition, the preload confinement, or cookie scoping changes: the keyboard lock is a Fullscreen-API-scoped affordance of the top-level page, held while the frame is fullscreen and released with it (holding Escape).

- **Agent-reachable routes.** `GET /api/v1/agents/<agent_id>/media-endpoints` and `GET /api/v1/agents/<agent_id>/ice-servers` are reachable by an agent through the latchkey `minds-api-proxy`, per-agent like the notification routes so the gateway's per-host permission file confines each caller to its own agent ids. The first answers only what the host record already says (where the host's published ports are reachable). The second hands a TURN credential, a bearer token for a general-purpose relay, into the workspace's Screen service: it is minted for the signed-in account that owns the workspace, short-lived (one hour, refreshed at half life), tagged and metered per account by the connector, and never issued without a signed-in session (`specs/turn-relay/spec.md`, sections 3 and 6). The desktop keeps the credential in memory only; nothing is written to disk.

## Addendum (2026-11, extended 2026-12): the microphone is decided per workspace

The grant-everything default recorded above is narrowed for the microphone (`specs/workspace-microphone-permission/spec.md`). A `media` request for audio from a workspace frame is decided per workspace from a store the install holds (`<state>/workspace_install_settings/<agent_id>.json`, never synced and never visible to the workspace): a stored decision grants or denies, and the default asks the user in Studio's own prompt, drawn by the chrome's page rather than by the workspace. A request from a frame that is not the window's mounted workspace (a popup window, the chrome's own page, a page of another share) is refused, and when the backend cannot answer the gate denies rather than grants. A workspace shared with the user, framed on its share's own address, is asked about on every request and its answers are never stored: an Allow lasts until the app quits. Video, the three lock permissions, and every other permission keep the answers recorded above, and in the desktop app the workspace frame's `allow` list still delegates `microphone *`, since the attribute is read at frame creation and cannot prompt.

In a browser, where Studio's page has no gate of its own and the browser keys a frame's microphone to Studio's origin, Studio frames every workspace without the microphone until the user allows it for that workspace, so a grant the user gave Studio reaches only the workspaces the user allowed (spec D18). A page asks Studio over the embed contract (`minds:request-microphone`), and Studio's own prompt decides; a message from the frame makes Studio read, never write, so an answer is stored only by the user's own click, in the prompt or in Settings. The web client keeps a remembered answer in the account, one plaintext `client_permissions` document per workspace at the connector (spec D19). The connector's `/sync/documents` routes admit only the account's own session, a Bearer token or the browser's session cookie, and allow any kind to it. No workspace is given such a session: the credentials a workspace holds that reach the connector (the share relay token, the backup and LLM keys) are refused by those routes, and the gateway's key that reaches the desktop never reaches the desktop's connector passthrough. A framed workspace page cannot write with the user's cookie either: the connector answers no cross-origin preflight and refuses a write whose `Origin` is not its own, and workspace content is never served under the cookie's domain. Studio's own app opened in a browser holds the microphone back the same way and remembers nothing.

On a share link opened with no Studio chrome, the browser's own prompt is the gate, and it holds: the decision is stored in the visitor's browser profile under the workspace's share origin, the page can neither write it nor answer the prompt, and since TLS terminates inside the workspace no party outside it could add a gate on that path.

## Addendum (2026-11): an account with no master password uses a key the connector derives

The optional master password (`specs/master-password/spec.md`) changes what the connector can read and write of an account's synced secrets. Until now a workspace record's encrypted part existed only under a data key (the DEK) that a master password wrapped, so the connector held nothing it could open. An account is now in one of two states. With a master password (the *protected* state) nothing changes: the DEK is random, only the password unwraps it, and the connector can neither open nor seal anything under it. With none (the *default* state, which every new account starts in) the DEK is a *default key* that the connector derives from a secret in the tier's Vault (`SYNC_DEFAULT_KEY_SECRET`) and the account's user id, and answers to the account's signed-in owner (`GET /sync/default-key`).

**What the default state lets the connector open and seal.** Clients seal exactly one thing under a default key: the encrypted part of an Imbue Cloud workspace's record, which holds the workspace's SSH client key, its host-key pins and its backup credentials. The connector, with its secret, can open that part, and can seal one of its own making; a copy of its database without the secret opens nothing. Opening adds little, since Imbue's operators already have root on an Imbue Cloud machine (the caveats of the 2026-08 addendum), could already read the backup credentials there, and the SSH key opens only that machine. Sealing is the real change: a desktop applies the host keys a record's part carries as user-origin pins, so the connector could hand a device host keys of its choosing. Everything else stays out of the connector's reach in both states, because no client seals it under a default key: a cloud connection's credentials, every account document's payload, and the SSH key and backup credentials of a workspace that is not on Imbue Cloud, which in the default state stay on the device that holds them. The connector holds clients to that itself, refusing such a blob from an account with no key bundle (`409 master_password_required`).

**The 2026-08 addendum holds only for an account with a master password.** Its statements that only the user's devices can update the pinning authority, and that the service can never silently re-establish itself as that authority, are false of an account in the default state, for the reason above. In the protected state they hold, and against the connector's own answers too, by three rules each client keeps (`specs/master-password/spec.md`, MP-D19 to MP-D21). A client with a master password tries no key but the account's own on a sealed blob, so a part the connector made under the default key is never read by it. A sealed blob names, inside what is encrypted, the record or document it was sealed for, so a genuine blob the connector answers on another row is unreadable there. And a client that knows an account to have a master password does not leave the protected state on the connector's word: when the connector answers that no key bundle is stored, the client keeps its key, seals nothing for the account, and waits for the account's owner to confirm the removal or to set a master password again. In the default state, where the connector can seal a part of its making, a desktop judges whether a workspace is on Imbue Cloud by its own discovery and not by the record's field, which the connector answers, so nothing of a workspace on the user's own computer is sealed or read under a default key. Its discovery includes the last complete listing it keeps of each machine, so this holds before the first discovery of a run and while a local provider cannot be reached. Setting a master password carries into the protected state, of the connector's making, at most the part of a record that the client making the set takes for an Imbue Cloud record: a set tries the default key only on such a part, so a part the connector stored under it on any other record, and a document's payload, are never sealed under the new key (MP-D22). A part of the connector's making on an Imbue Cloud record is sealed under the new key with the rest. And the web, and a desktop for a workspace it does not run, go by the record's field, so a part the connector stored on the record of a workspace that another device runs on the user's own computer, named as an Imbue Cloud record, is sealed under the new key by a set made anywhere but on that device, which then reads it under the account's key.

**What a session alone can do.** In the default state, whoever holds an account's session can fetch its default key, and with it the SSH key of each of the account's Imbue Cloud workspaces. For a workspace that has web access this is nothing new: the session already opens it on the web, terminal included, through its share address. For a workspace a desktop has adopted and that has no web access it is new: a session alone could stop, start and destroy such a workspace before, and could not reach a shell in it. An account with a master password keeps that limit, because its key needs the password as well as the session. The route checks the session against the SuperTokens core, so a revoked session is handed no key, never logs the key, and answers with `Cache-Control: no-store`. For a lost device this means that signing out all devices is what cuts an account in the default state off from its key (see [the lost-device runbook](./deploy/reference/lost-device-runbook.md)).

**Moving between the states.** Setting a master password makes a new random DEK, since the connector knew the default key, and one request replaces the key bundle and re-seals together every blob the set opens, so none of them is left under the old key by a client that stopped half way. Removing one is refused while the account holds anything a default key may not seal, which a client judges by the provider a part itself names as well as by the record's field. A removal reaches the account's other devices as the connector's answer that no key bundle is stored, which each of them has its owner confirm before it follows. A lost master password is reset by support alone, which discards what was sealed under it (see [the reset runbook](./deploy/ops/master-password-reset.md)); no client offers a reset, since it would hand the discarding to whoever held the account's session. Losing or changing the tier's secret makes every default-state part unreadable, so it is kept as the SSH certificate authority's key is kept.
