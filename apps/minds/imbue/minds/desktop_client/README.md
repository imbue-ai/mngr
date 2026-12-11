# Architecture

The local desktop client is a Flask app that handles authentication and traffic forwarding. It is the gateway through which users access all their workspaces.

> **UI is a Mithril single-page app.** The user-facing UI is a client-rendered
> Mithril SPA under [`../../../frontend/`](../../../frontend) (its own
> Vite/TypeScript/Tailwind package, built into `static/ui/` at wheel-build
> time). Flask serves the SPA's `index.html` for every hub route and exposes a
> session-authed JSON surface at `/ui/api/*` plus one WebSocket per window at
> `/ui/ws`. The WebSocket carries all live state (workspaces, accounts,
> providers, requests, the notification feed, per-workspace health, discovery
> health, and one-shot events) from a single edge-driven publisher
> (`ui_publisher.py`) through a
> per-client-queue broadcaster (`ui_channel.py`). Every window is for one
> account (a signed-in account's user id, or `local` for the device), named in
> its `client_state` report: the publisher derives the install's state once per
> pass and sends each connection the projection for its account
> (`ui_account_scope.py`), so a window sees its account's workspaces, feed,
> requests, health, and providers section and nothing of another account's;
> install-wide frames (discovery health, the environment, one-shot events)
> reach every window. The handshake is driven
> directly with `simple_websocket` (no flask-sock, so the session check runs
> before the socket is hijacked) on top of the cheroot gateway adapter in
> `ws_gateway.py`. First paint is seeded from a bootstrap document inlined
> into the served page.
>
> All UI work belongs in the `frontend/` package. The only server-rendered
> documents left are the dependency-free static pages that must work before
> (or without) the SPA bundle: the one-time-code login flow (`ui_login.py`)
> and the friendly error pages (`static_pages.py`). `static/` holds only the
> embed contract module, the vendored Sentry browser bundle + its init, the
> service icons, and the built SPA bundle (`static/ui/`, gitignored).

Each workspace already runs its own `system_interface`, which serves the desktop at the workspace's bare origin; every other registered service owns its own origin (`<service>.agent-<hex>.localhost:PORT/`), so nothing proxies or rewrites service traffic. The desktop client's job is to route browser traffic for `[<service>.]agent-<hex>.localhost:PORT/*` to the right in-workspace backend -- it does not rewrite paths or inject anything itself.

This desktop client is a separate component from any individual workspace's web server -- the desktop client does not define what workspaces do or how they respond to messages. It only handles routing and authentication so that the URLs being served by the workspace are accessible locally.

## Authentication

Authentication is global (one session grants access to all agents). The desktop client uses `itsdangerous` for cookie signing. Three credentials are accepted, by three kinds of caller: the session cookie (the browser UI; a signed one in a plain browser, the preauth value in the desktop app), the gateway-injected bearer key on `/api/v1` (in-workspace agents, through the latchkey `minds-api-proxy`), and arrival over the same-machine Unix domain socket (agents running as the user; the listener in `api_socket.py` verifies the peer's uid before any request is read and marks the WSGI environ, which `api_transport.py` reads and every auth check accepts). The cookie flow works as follows:

Note this is the *local* session with the desktop client itself. *Imbue account* sign-up/sign-in happens on the connector's hosted accounts pages in the system browser: the SPA drives `POST /auth/api/web-login/start` (which runs `mngr imbue_cloud auth login` -- browser + loopback + PKCE code exchange) and polls `GET /auth/api/web-login/status/<flow_id>` to render the waiting/copy-link modal. There are no in-app account sign-in pages anymore; the retired `/auth/login` and `/auth/signup` URLs 302 into the SPA with `?web-login=1`, which starts the browser flow on load.

- **Signing key**: generated once on first server start, stored at `{data_directory}/signing_key`. Used to sign all auth cookies.
- **One-time codes**: a login code is generated and printed to the terminal when the server starts. Codes are stored in `{data_directory}/one_time_codes.json` and can only be used once.
- **Session cookie**: after successful authentication, the server sets a signed `minds_session` cookie. The cookie is host-only (no `Domain` attribute): browsers treat `localhost` as a public suffix and refuse to send `Domain=localhost` cookies to subdomains. Workspace subdomains instead get their own session via the forward server's `/goto/<agent-id>/` auth bridge, so a single bare-origin sign-in still covers every workspace. A cookie is accepted for 30 days from when it was signed, and every response to a request that presented a valid one carries a freshly signed one (`request_session.py`), so a session lasts while it is used at least once every 30 days. The cookie has no expiry attribute: it lives for the browser session.
- **Preauth value**: a backend the desktop app starts (`MINDS_ELECTRON=1`) mints no one-time code. It mints a preauth value instead and hands it to the app on the `login_url` event; the app sets it as the `minds_session` cookie in each of its cookie stores, and the backend accepts exactly that value for as long as the process runs. It is not signed, so it never ages and is never replaced by a renewed cookie.

## Local desktop client routes

`/login` route (takes one_time_code param):
    if you already have a valid session cookie, it redirects you to the main page ("/")
    if you don't have a session cookie, it uses JS to redirect to "/authenticate?one_time_code={one_time_code}"
        this is done to prevent preloading servers from accidentally consuming your one-time use codes

`/authenticate` route (takes one_time_code param):
    validates the one-time code against stored codes
    if valid: marks it as used and sets a signed session cookie, then redirects to "/"
    if invalid: explains to the user that they need to use the login URL printed in the terminal

`/` route is special:
    if you don't have a valid session cookie, shows a login prompt
    if you are authenticated, the SPA redirects to `/account/<account_id>/`, the home page of the
    install's most recently used account (``[recent].accounts`` in config.toml; `local`, the device,
    when none was used yet)

`/account/<account_id>/` route (requires auth) is an account's home page; `<account_id>` is a SuperTokens
user id or `local` for the device. Every window is for one account, and sees that account's state:
    while the error-reporting consent question is unanswered, shows the consent screen
    if any of the account's workspaces are known (discovered locally or synced from other devices), lists them all -- even when there is exactly one
    if none are known and the initial discovery is still running, shows a self-refreshing "Discovering workspaces" page
    once discovery completes with no workspaces, shows the agent creation form (for a signed-out account, a log-in prompt)
    The account's other hub pages are `/account/<account_id>/create`, `/create/template`,
    `/workspaces/destroyed`, and `/workspaces/shared`; the bare paths redirect to the most recently
    used account's. Overlays (`/settings`, `/inbox`, `/help`) float over the window and
    take the window's account from `?account=<account_id>`, else from the workspace they float over
    (`?workspace=<id>`). `/settings` holds Studio's settings, the
    accounts, and each workspace's settings, permissions and sharing; `/accounts`,
    `/workspace/<id>/options` and `/workspace/<id>/settings` redirect into it.

`/create` route (requires auth):
    GET: shows a form to enter a git URL for creating a new workspace, under the window's account
    GET with ?retry={create_attempt_id}: pre-fills the form from an interrupted/failed
        create attempt's pending record (the interrupted row's Retry action); opening
        the form is non-destructive -- the dead create attempt's leftover host and
        record are cleaned up only when the new create is submitted
    POST: accepts form data with git_url, starts a create attempt, redirects to /creating/{agent_id}

`/api/create-agent` route (POST, JSON API, requires auth):
    accepts JSON body with git_url, starts a create attempt, returns agent_id and status

`/api/create-agent/{agent_id}/status` route (GET, JSON API, requires auth):
    returns current create attempt status (INITIALIZING, CLONING_REPO, CHECKING_OUT_BRANCH, CREATING_WORKSPACE, WAITING_FOR_READY, DONE, FAILED) and redirect_url when done
    WAITING_FOR_READY covers the wait for the workspace's page, the read of its status that says
    whether it applied the initial data the create handed it (`workspace_initial_data.py`), the
    write of the workspace's record, and the supply of its Imbue Cloud backup storage where the
    workspace awaits it (`backup_storage_supply.py`), which a new workspace that chose Imbue Cloud
    backups does on every provider, Imbue Cloud included. A status that says FAILED, NONE or a state
    this build does not know, and one that never answers in the readiness window, end the attempt
    FAILED with the reason, under the kind SETTINGS_NOT_CONFIRMED, and a workspace too new for this
    build ends it under WORKSPACE_TOO_NEW.
    The machine `mngr create` made is still there then, so the workspace's record is written
    first, as for a create that succeeded: what the attempt leaves is a workspace like any other.
    The creating page offers Dismiss, which keeps it, and Discard
    (`POST /api/v1/workspaces/create-attempts/<id>/discard`), which destroys it as any workspace is
    destroyed, and no Retry, since the workspace holds its name. Nothing that cleans up after a
    dead attempt (a later create under the same name, the startup reconcile) touches a machine an
    attempt's record names.

`/creating/{agent_id}` route (requires auth):
    shows a progress page that polls the create operation status and streams the
    create attempt log (the log buffer is replayable, so re-entering the page mid-create
    replays the history before tailing live). The status carries a `progress` object
    (`create_progress.py`): a tree of steps -- the desktop's own (fetching the template,
    the `mngr create` call, the boot wait), mngr's phases and the provider's sub-steps
    from the `--format jsonl` progress stream nested under the call, between a step
    for the desktop's work before mngr's first report and one for its work after mngr
    reports the agent created, and the template bootstrap's events nested under the
    wait -- weighted by the durations the device has learned for each step
    (`create_progress_history.py`, seeded from `create_progress_defaults.toml`), folded
    into a percent that never moves backwards (a step with no counter reads four fifths
    of its share at its expected time and keeps creeping toward the whole while it runs
    on), a rate the page extrapolates between polls, and a coarse remaining time
    auto-redirects to the agent when the create attempt completes
    when no live create attempt is tracked but a pending-create-attempt record survives, the
    page becomes the record-backed detail view: retry + discard for an interrupted
    create attempt, persisted error + log tail + dismiss for a failed one

`/api/v1/account-shares/<account_id>/hosted` (GET, cookie or bearer auth):
    the one thing about an account's shares that only this device knows: ``account_id``, ``email`` and
    ``workspace_ids``, the workspaces this device runs for that account. The shared-workspaces page lists
    the account's shares itself, from the connector through the pass-through below, joined to the
    account's workspace records (``frontend/src/platform/connector/shares.ts``), and marks the ones named
    here as on this device. No connector round trip; 404 for an account not signed in here. Lives in its
    own ``account-shares`` namespace (like ``workspace-sharing``) rather than under ``/api/v1/accounts``
    because the gateway's ``minds-accounts-read`` permission covers the whole ``/api/v1/accounts`` subtree,
    and what an account shares is more than that permission (listing the signed-in accounts) lets an
    agent see; no agent verb maps the namespace, so agents deny-all at the gateway.

`/api/v1/account-shares/<account_id>/<host_id>` (DELETE):
    stops sharing a workspace this device runs for that account: it is unpublished (``share.env`` cleared,
    then the share deleted; the grants document stays), answering ``outcome: stopped_sharing``.
    Idempotent. A share of anything else answers 404 with the reason ``NOT_HOSTED_HERE`` and changes
    nothing: this device has nothing to clear for it, and the page removes it at the connector itself.
    404 for an account not signed in here, 503 when Imbue Cloud is not configured on this app, 502 when
    the connector cannot be read.

`/ui/api/shared-with-me/*` (POST, `ui_api_shared_with_me.py`, requires the session; `?account=<user id>` names
the window's account, 409 ``account_not_signed_in`` otherwise):
    what the backend does about the workspaces others shared with an account. The page reads the
    connector's listing, records the account's responses and keeps the account's own entries (verdicts,
    pasted links) itself, through the pass-through below
    (``frontend/src/platform/connector/sharedWithMe.ts``).
    `refresh` reads the account's listing and its entries again into the backend's own copy
    (`shared_with_me_store.py`), which the workspaces frame, `GET /api/v1/workspaces` and the
    shared-with-me gate read; the page calls it after every change it makes, and the sync pass keeps the
    copy current with no window open. 502 when the listing could not be fetched (the last one is kept).
    `handoff` (body ``link``) mints a single-use code through `mngr imbue_cloud auth browser-session-code`
    and answers ``redeem_url``, the address that signs the window's account partition in on the accounts
    origin and sends its frame on to the link; null when no code could be minted.
    `link-check` (body ``link``) asks the `/_health` of a pasted link's origin and answers ``is_share``:
    the share gateway admits a page's own request only from the accounts origin.

`/api/v1/remote-execution/<device_id>?program=<program>` (POST, bearer or local-socket auth; the session cookie is refused):
    runs the program named by the query parameter (a bare name or a ``~``-rooted or absolute path, given
    exactly once; the body carries ``args``, ``cwd`` and ``timeout_seconds``) on this computer as the user
    and streams its output as NDJSON (``stdout`` / ``stderr`` lines, ``keepalive`` lines, one final
    ``exit``). Refused with 400 ``invalid_program`` for any other program, with 403
    ``remote_execution_disabled`` while this device's switch (Settings > This computer) is off, with 404
    ``unknown_device`` for any other device id, and reachable through the gateway only for a workspace
    holding a ``remote-execution`` grant for this device (see ``docs/latchkey-permissions.md``). Every
    command is recorded under ``events/remote_execution/events.jsonl``.

`/api/v1/desktop/cloud-accounts` (POST, cookie or bearer auth):
    registers a cloud connection: body carries the backend (aws / gcp / azure / modal), an alias,
    the credentials, the region for the pinned backends, and the owner (an account's user id, or
    "local" for this device only; required: each of Settings' providers sections passes the owner whose connections it
    lists, and the create form passes the window's account). A this-device-only Modal connection
    may also name its Modal namespace (``modal_user_id``, the block's ``user_id`` and so the
    environment name) instead of deriving it from the connection id; 400 under an account owner. The connection is stored
    and its provider block materialized at once; then the route answers 202 with an operation handle
    (``operation_id`` is the connection's instance name, ``kind`` is ``connection_add``) and a worker
    validates the credentials against the cloud (``mngr <backend> prepare``, or one listing for Modal)
    and, for an account owner, pushes the document. A validation failure (``credentials_rejected``,
    502) or a failed push (``sync_failed``, 502: adding a synced connection needs the connector) rolls
    the connection back. 400 for an unknown or signed-out owner; 409 (`master_password_required`) when the
    owning account is locked here or has no master password, on this device or at the connector; 503 (the row dropped) when the signed-in account listing fails, so
    the caller retries, and 503 when the connection stores or the app's concurrency group are not wired.
    Error bodies of the add, update and delete routes (and the failure a status read reports) carry a
    ``code`` naming the failure where the status alone is ambiguous: ``master_password_required`` (409),
    ``connection_in_use`` (409), ``connection_removed_elsewhere`` (409, PUT), ``connection_too_new`` (409: a
    newer app wrote the connection, so this one cannot change or remove it), ``credentials_rejected``
    (502), ``sync_failed`` (502), ``account_listing_failed`` (503). The ``error`` of a
    ``credentials_rejected`` failure is the whole message the dialog shows: a sentence saying what to do
    for a refusal the app recognizes (AWS not accepting pasted keys, credentials lacking a permission
    the cloud names), else the validation command's own output without its warning lines, and in either
    case that nothing was saved. The command's full output is in the app's log.

    Instead of pasted keys, a connection may name a login installed on each device that uses it
    (``credential_source: "local_profile"``): an AWS profile (``aws_profile``), the tenant and
    subscription of an ``az login`` (``azure_tenant_id``, ``azure_subscription_id``), or a Modal
    profile (``modal_profile``); GCP has no such form (400). The login rides the connection's
    plaintext placement, the document carries no payload, and the provider block names the login
    instead of keys, so nothing secret is stored or synced. The same validation runs. A device
    without that login sees the connection as ``PROFILE_MISSING`` on its row in Settings, with the
    command that sets it up; discovery re-checks it every two minutes on its own.

`/api/v1/desktop/cloud-accounts/local-profiles?backend=<aws|azure|modal>` (GET):
    the logins on this machine a connection of that backend can name, read from the tools' own
    files (``~/.aws/config`` and ``~/.aws/credentials``, ``azureProfile.json``, ``~/.modal.toml``):
    ``name``, ``label``, the AWS profile's ``region``, the Azure subscription's ``tenant_id`` and
    ``subscription_id``, and an ``unusable_reason`` for a login the app cannot use (an AWS profile
    with an ``mfa_serial``).

`/api/v1/desktop/cloud-accounts/<instance>/recheck` (POST):
    re-checks a connection now by bouncing discovery: the "Check again" button of its row in Settings,
    after a login was set up, or a failed check fixed, outside the app. 404 for an unknown connection.

`/api/v1/desktop/cloud-accounts/operations/<instance>` (GET):
    the state of a registration or update: ``status`` (RUNNING, DONE, FAILED), ``is_done``, the
    ``account`` once done, and on failure the ``error``, its ``code`` and the ``status_code`` the
    synchronous route used to answer with. ``.../logs`` streams the prepare's output as server-sent
    events (``{"log": line}`` frames, replayed from the start, then ``{"done": true}``), the way the
    create operation's logs are streamed; the add-connection dialog shows them under "Show details".

`/api/v1/desktop/cloud-accounts/<instance>` (PUT):
    replaces a connection's credentials (and optionally its alias) in place, keeping its id, instance
    name, owner, backend, and pinned placement: the body carries the backend (which must be the connection's
    own, 400 otherwise) and every one of that backend's credential fields, or ``credential_source:
    "local_profile"`` with the login to name, so a connection may switch between pasted keys and a local
    login either way. The route answers 202 with
    an operation handle (``kind`` ``connection_update``) once the new row and block exist; the worker
    validates the new credentials the way the add route does and, for an account owner, pushes the
    document. On a failure the previous credentials come back and the status read reports 502, or 409
    when the connection was removed on another device meanwhile. An account-owned connection needs the account unlocked
    here with a master password (409); a this-device-only connection needs nothing. While the
    connection's registration or an update is validating, a second update or a removal of the
    connection is refused (409, ``connection_in_use``).
    An app killed mid-update restores the previous credentials on its next start; an account that signs
    out mid-update drops the row, and the update answers 409 (the connection is no longer on this device).

`/api/v1/desktop/cloud-accounts/<instance>` (DELETE):
    removes a connection; 409 while any active machine on it exists in local discovery or in
    any account's synced records, while a workspace is still being created on it, or while its
    registration or an update of its credentials is still validating.

The providers sections of Settings are fed by the `/ui/ws` channel's ``providers`` frame, scoped
to the window's account: that account's section (its Imbue Cloud instance and its connections, each
with a status; an empty signed-out section for an account that is signed out), which the Account tab
draws, and the local profile's section and the device providers (docker, lima, vultr), which Studio >
This computer draws the same in every window.

The home screen's cards and app icons (`specs/home-screen-redesign/spec.md`) read the rest of what
they draw from the `/ui/ws` channel's ``workspaces`` frame: each live owned entry carries its ``apps``
(the app-kind services of its registry, with a display name, origin label, and icon version) and the
``wallpaper_version`` of its cached wallpaper. The images behind them are served under
`/ui/api/workspaces/<agent_id>/` (`ui_api_workspace_assets.py`, requires the session):
    `apps/<name>/icon.svg` (GET) answers the app's accepted icon markup, `wallpaper` (GET) the cached
    wallpaper bytes, both immutable under the version the SPA appends as `?v=`; `wallpaper/refresh`
    (POST) reads a loaded workspace's wallpaper through the forward into `<data_dir>/wallpapers/`
    (`wallpaper_cache.py`) and answers 202 at once. A workspace shared with an account here is
    refused by the shared-with-me gate (`403 not_owned`), as every owner route is.

`/ui/api/workspaces/<agent_id>/held-settings` (GET, `ui_api_held_settings.py`, requires the session):
    What the workspace's owning account says the workspace should hold: the profile snapshot
    document, the release channel this app is on, the tier's release feed, the account's
    auto-update switch and update window, and the workspace's own auto-update answer and own
    update window as `config.toml` keeps them. The app's page writes these into the workspace
    through the workspace's own routes (the profile, the timezone and the update settings) when
    the workspace is opened and when the account's settings change; what `config.toml` keeps for
    the workspace alone goes in once, with the first update settings the workspace is given, and
    is the workspace's from then on. So is the release channel: the page gives this app's to a
    workspace that holds no update settings, sends back the one a workspace holds, and writes
    another only when the owner chooses it on the workspace's Updates page. A new workspace has
    the rest before any page opens it: the backend hands them over in the workspace's initial
    data when it creates it (`build_initial_data_for_create`). Otherwise the backend writes none
    of them into a workspace that serves those routes.

`/ui/api/accounts/<user_id>/plan-context` (GET, `ui_api_settings.py`, requires the session):
    What this computer adds to an account's plan section on the accounts page: how a backup trim for the
    account stands (`trim_status`, null when none ran) and the tier's privacy-policy page
    (`privacy_policy_url`, '' on an app with no client env config). The page reads the plan and its usage
    from the connector itself, through the account's pass-through, and words them in the front end
    (`frontend/src/platform/account/plan.ts`); the backend builds no plan view.

`/ui/api/accounts/<user_id>/identity/refresh` (POST, `ui_api_settings.py`, requires the session):
    Read a signed-in account's display name and profile picture from the connector again, through
    `mngr imbue_cloud auth refresh-identity`, which rewrites the account's session file when either
    changed. The page asks for this after it changes either at the connector
    (`frontend/src/platform/account/profile.ts`), since the session otherwise holds what they were at
    sign-in; the sync pass does the same for every account once every ten minutes. Answers
    `{display_name, profile_picture_url}` ('' for none), and a changed identity reaches every window in
    its accounts frame. 404 for an account that is not signed in, 502 with the plugin's sentence when
    the read failed.

`/ui/api/accounts/<user_id>/master-password` (`ui_api_master_password.py`, requires the session):
    One signed-in account's master password (see "The account's key and its master password" below).
    `GET` reads where it stands on this device, with no request to the connector: `{"state", "removal_blockers"}`, where `state` is `NOT_SET`, `SET`, `LOCKED` (set, and yet to be entered here) or `REMOVED_ELSEWHERE` (this device knows the account to have one, and the connector answers that it has none), and `removal_blockers` lists, for `SET`, what stands in the way of removing it, each as `{"kind", "id", "name", "is_destroyed"}` with `kind` one of `CONNECTION`, `WORKSPACE`, `DOCUMENT`.
    `POST .../set`, `.../change` and `.../unlock` take `{"password"}`, with nothing trimmed from it, and `POST .../remove` and `.../confirm-removal` take no body.
    A key is derived from the password's Unicode NFKC form, so the same password unlocks however its characters were typed.
    `.../confirm-removal` has this device follow the connector's answer that the account's master password was removed, which it never does by itself (see "The check of the key" below).
    A write that completes answers 200 with the status after it, in the shape of the read.
    One that is refused answers `{"refusal", "error", "removal_blockers"}`: `PASSWORD_TOO_SHORT` (400, a new password of fewer than 8 Unicode code points), `WRONG_PASSWORD` (403), `LOCKED`, `KEY_NOT_CURRENT`, `ALREADY_SET`, `NOT_SET`, `REMOVAL_BLOCKED` and `BLOBS_KEPT_CHANGING` (409), `DAMAGED_KEY_BUNDLE` (422), `REQUEST_FAILED` (502) and `DEFAULT_KEY_UNAVAILABLE` (503).
    `removal_blockers` is filled for `REMOVAL_BLOCKED` alone.
    A request that cannot be acted on at all answers `{"error"}`: 401 with no session, 403 over the same-machine socket, 404 for an account that is not signed in, 400 for a malformed body, 503 when sync is not configured or the signed-in accounts could not be listed.
    After a set or an unlock the backend applies what the account's records carry under the key at once (backup credentials, the keys of its cloud workspaces, its connections' provider blocks) and asks for a sync pass.
    Every write, done or refused, wakes the channel publisher: the providers frame says whether the account is locked here and whether it can own a connection, and Settings' providers sections decide from it whether adding or editing a connection asks for the master password first.
    `POST .../decline-local-backups` takes no body and answers 204: it records "Not now", the answer to the question backups raise (see "The question backups raise" below).
    It answers `{"error"}` like the others, and 503 on an app with no `config.toml` store, 500 when the file could not be written.
    These routes take the window's session cookie alone (`is_window_request_authenticated` in `ui_auth.py`) and are no part of `/api/v1`, so no agent can call them, in a workspace or on this machine.

`/ui/api/passthrough/*` (the pass-throughs, `ui_api_passthrough.py`):
    Three routes that carry a request from the app's own page to a server the page cannot call itself, and add how the request is authenticated.
    They hold no logic about what a request means, apart from the workspace route's refusal for a workspace too new for this build (below), are not described in `/api/schema`, and carry no promise of stability.
    All three accept `GET`, `POST`, `PUT`, `PATCH` and `DELETE`, read the whole request and the whole answer (no stream, no WebSocket), and run the pass-through check before anything else (`check_passthrough_request` in `ui_auth.py`):
        1. The request carries the window's session cookie or arrived over the same-machine socket, as for every `/ui` route (`SKIP_AUTH=1` stands in for this condition alone). The key the gateway gives an agent is never looked at, so an agent in a workspace cannot use a pass-through.
        2. The request carries the header `X-Imbue-Studio-Passthrough: 1`, from every caller, the socket's included. A page of another origin cannot add a header without a preflight, which the backend answers with no permission.
        3. When the request carries an `Origin`, it is the origin the app is served on: the scheme the server reports and the `Host` the request was sent to. A request with no `Origin` passes.
    What is forwarded: the method, the path and its query, the body's bytes, and the `Content-Type`, `Accept` and `traceparent` headers. No `Cookie`, no `Origin`, and not the pass-through header.
    What comes back: the status, the body's bytes, and the `Content-Type` and `Retry-After` headers (never `Set-Cookie`), with `X-Imbue-Studio-Passthrough-Upstream: 1` added.
    That header marks an answer as forwarded. An answer without it is the backend's own, so a caller can tell a `401` of the connector's (the account's session was refused) from one of the backend's (the window's own login has lapsed).
    A pass-through's own answers are the usual `{"error": ..., "code": ...}` object, unmarked, with one of these codes:
        `NOT_AUTHENTICATED` (401, the first condition failed), `REFUSED` (403, the second or third did),
        `UNKNOWN_ACCOUNT` (404), `WORKSPACE_NOT_LOCATED` (404), `SESSION_UNAVAILABLE` (409), `SESSION_REJECTED` (409), `NO_DOORWAY` (409), `NOT_CONFIGURED` (503),
        `UPSTREAM_UNREACHABLE` (502, the upstream could not be reached or its answer broke off) and `UPSTREAM_TIMEOUT` (504).
    The shared-with-me gate runs before the check and reads the query and the JSON body of a request to be forwarded, so one that names a workspace shared with an account here in either is refused with `403 not_owned` like any other. It does not read the path the request is forwarded to, which is where a recipient's own requests to the connector name a share: an answer to it, and the account's entry for it.
    A pass-through waits up to 60 seconds for its upstream and logs a warning past 15; it logs the method, the path and the status at debug level, and never a query, a body or a token.

`/ui/api/passthrough/connector/<account_id>/<path>`:
    Forwards to the connector this install is configured with, as the account `<account_id>` (the user id of an account signed in here; `UNKNOWN_ACCOUNT` otherwise, `NOT_CONFIGURED` on an app with no Imbue Cloud).
    The account's access token is read from the plugin's session store and, when it is about to expire, refreshed first through `mngr imbue_cloud auth refresh` (`connector_http.py`, shared with the TURN broker); a token that cannot be read or refreshed is `SESSION_UNAVAILABLE`, and one whose refresh Imbue Cloud refuses is `SESSION_REJECTED`.
    The request gains `Authorization: Bearer <token>` and the `X-Imbue-Client` / `User-Agent` pair that names the client's build.
    The path is appended to the connector's address and can name no other host or scheme.
    It arrives decoded and is encoded again on the way out, so an encoded slash inside one path segment does not survive.
    A redirect is followed, because the connector's host answers a slow request with one.
    A `401` of the connector's is passed back as it is and not retried.

`/ui/api/passthrough/workspace/<agent_id>/<service_name>/<path>`:
    Forwards to the service `<service_name>` of the workspace `<agent_id>` through the local forward (`workspace_service_route.py`): a request to the forward's port with `Host: <service_name>.<agent_id>.localhost`, the forward's session cookie, and the forward's own CA trusted.
    The forward stamps the owner's identity on the request; the route adds no `Authorization`.
    `404` for an `<agent_id>` that is not a workspace id or a `<service_name>` that is not a service label, `NOT_CONFIGURED` on an app with no forward, and `403 not_owned` for a workspace shared with an account here.
    A workspace that is too new for this build (`is_workspace_too_new`, which reads the workspace's status when none is kept) is sent only the read of its status, `GET system_interface/api/workspace/status`.
    Every other request to it is answered here, unmarked, with the refusal the backend's own routes give: `409 {"error": ..., "code": "NEWER_WORKSPACE", "remedy": "UPDATE_APP"}`.
    The forward's `X-Mngr-Forward-Reason` and `X-Mngr-Forward-Request-Sent` headers are passed back too, so the page can tell a workspace that is not running from one that refused.
    An answer the forward gave itself is marked as forwarded all the same: it came from beyond the backend.
    A redirect is passed back unfollowed (without its `Location`), so a workspace's service cannot send the forward's session cookie anywhere else.

`/ui/api/passthrough/machine/<agent_id>/<path>`:
    Forwards to the owner side of the doorway of the machine the workspace `<agent_id>` runs on (`libs/doorway`, `specs/web-desktop-consolidation/phase_7_the_doorway.md`).
    For a workspace whose agents run on this computer, or whose machine this computer has not provisioned yet, that is this computer's own doorway, on its owner socket, which only this user can open and which asks nothing more of a caller. This computer runs a doorway only where the `use_local_doorway` setting, or the env's default for an install that does not hold it, says so; otherwise the answer is `NO_DOORWAY`.
    This computer's doorway holds one policy for each host whose workspace is sent to it, so a request to it names the host it is about in the `X-Doorway-Host` header; a host with a machine of its own is refused there with `NOT_THIS_MACHINE`.
    For a workspace with a machine of its own, the request travels as one command on the machine, which runs `curl` against the doorway's owner socket (`imbue.mngr_latchkey.remote.doorway_owner`). The command reads the machine's generation first: a machine that runs the latchkey gateway answers `NO_DOORWAY`, and one set up by a newer Imbue Studio answers the same failure, with the update remedy, that every other route to such a machine answers.
    Only a path under `doorway/v1/` is forwarded, each of whose segments is a plain name: `REFUSED` (403) for any other, and for `doorway/v1/legacy/...`, which is for the backend's own code alone.
    `404` for an `<agent_id>` that is not a workspace id, `WORKSPACE_NOT_LOCATED` for a workspace whose host this app does not know (discovery has not placed it yet, or there is none), `NOT_CONFIGURED` on an app that can reach no machine, and `403 not_owned` for a workspace shared with an account here.
    A request to a remote machine is limited to what one remote command carries (about 100 KB), and only the status, the body and the `Content-Type` come back.
    The command may be sent again after a transport failure, so an operation of a remote doorway has to be idempotent, whatever its method.
    A remote doorway that is reached and does not answer within 55 seconds is `UPSTREAM_TIMEOUT`; a machine that cannot be reached, a doorway that is not listening, and a request too large for one command are `UPSTREAM_UNREACHABLE`, with the reason in `detail`.

`/ui/api/workspaces/<agent_id>/machine/<operation path>` (`ui_api_machine.py`, requires the session):
    The owner's operations (`specs/web-desktop-consolidation/phase_8_owner_operations.md`) for a machine that runs no doorway, answered with the shapes, codes and statuses a doorway answers them with (`libs/doorway/src/operations/types.ts`).
    `snapshot` and `catalog` (GET) are built in `latchkey/machine_state.py`; `credentials/add`, `credentials/clear`, `credentials/check`, `services/register`, `services/remove`, `policy/grant`, `policy/toggle` and `policy/revoke` (POST) are carried out in `latchkey/owner_operations.py`.
    `credentials/sign-in` and `credentials/sign-in/cancel` (POST) run and end a browser sign-in on this computer, for a machine with a doorway too (`latchkey/sign_in.py`).
    `device-grants` (GET, `ui_api_device_grants.py`) answers `{"own_permissions"}`: this computer's own grants for a workspace whose machine keeps a policy of its own (one whose doorway names `policy.route`), and null for every other workspace, whose grants are in its machine's snapshot.
    `device-grants/share-path`, `device-grants/stop-sharing-path` and `device-grants/set-own-permission` (POST) change what this computer lets a machine do. For a machine that keeps a policy of its own they write this computer's file alone and answer `{"snapshot": null, "own_permissions"}`; for any other they edit this computer's copy of the machine's policy, push it, and answer `{"snapshot", "own_permissions": null}`.
    `device-grants/route-agreement` (POST, `{"service", "is_agreed"}`) writes or removes the grants that let this computer send one service's requests out, for a machine that keeps a policy of its own; `BAD_REQUEST` for any other, whose route `policy/route` (POST) sets with those grants. `policy/route` is `BAD_REQUEST` for a machine that sets its own routes.
    `requests/<request id>` (GET) and `requests/<request id>/resolve` (POST, `ui_api_requests.py`) answer one pending request and take the verdict on one for a third-party service. A request that belongs to another host than the workspace's is `UNKNOWN_REQUEST` to both. `resolve` is `BAD_REQUEST` for a request its machine keeps, which the page resolves on the machine's doorway.
    A refusal answers `{"code", "error", "detail"}`; a machine that cannot be reached, one a newer app set up, and a workspace whose host this app does not know (`WORKSPACE_NOT_LOCATED`) answer as the machine pass-through does.
    This computer's gateway never having come up is `PERMISSION_SERVICE_NOT_RUNNING` (503), apart from a store that cannot be used (`STORE_UNAVAILABLE`): only a restart of the app fixes it.
    A change the machine's doorway makes through an operation it names is pushed by none of these routes: `OPERATION_OWNED_BY_MACHINE` (409), on which the page reads the doorway's status again and sends the operation there. A machine that keeps a policy of its own is answered the same code by `snapshot`, `credentials/add` and `clear`, `services/register` and `remove`, and `policy/grant`, `toggle` and `revoke`, because the file this computer keeps for it holds none of the machine's grants.
    See `docs/latchkey-permissions.md`.

`/ui/api/requests` (GET, `ui_api_requests.py`, requires the session):
    The pending requests of every workspace: the ones this computer's gateway keeps, and the ones a machine keeps itself that this computer may answer (`latchkey/machine_requests.py`, `latchkey/pending_requests.py`).

`/ui/api/this-computer` (GET, `ui_api_device_grants.py`, requires the session):
    This computer's device id, hostname and home directory, whether agents may be allowed to run commands here, and whether this build can keep a folder in sync.

`[<service>.]agent-<hex>.localhost:PORT/*` (workspace-origin catch-all, requires auth):
    a host-header middleware and a catch-all WebSocket route recognize
    `[<service>.]agent-<hex>.localhost(:port)` hosts and byte-forward the
    HTTP or WebSocket request to that workspace's matching backend: the
    bare origin reaches the system_interface, `<service>.` origins reach
    that registered service (resolved via the backend resolver, optionally
    through an SSH tunnel). Unknown hosts return 404; unauthenticated HTML
    navigations redirect to the bare-origin landing page so the user can
    sign in.

## The account's key and its master password

An account's synced secrets (each workspace record's encrypted part, and each account document's payload) are sealed under one data key (`specs/master-password/spec.md`).
A master password is optional, and per account.

- **No master password.**
  The connector stores no key bundle, and the account's key is its default key, which the connector derives and answers to the account's signed-in owner (`mngr imbue_cloud sync default-key`).
  The connector can open what is sealed under that key, so this device seals only the encrypted part of an Imbue Cloud record under it, whose machine Imbue's operators can read anyway.
  The secrets of every other workspace stay on this device, and a cloud connection cannot be owned by such an account.
- **A master password.**
  The connector stores a bundle: a random key wrapped under the password, with a check value of that key.
  This device seals every record's part and every connection under that key, and keeps the key in `keys/<user_id>.dek` and a copy of the bundle, the mirror, in `keys/<user_id>.bundle.json`.
  The account is locked on this device exactly when it holds the mirror and no key file.

The rule that says what is sealed is one function (`is_record_part_sealable` in `workspace_record_changes.py`), held to shared cases with the web client's.

**The check of the key** (`WorkspaceRecordStore.reconcile_key_bundle`) runs on every sync pass, before the pass pulls records, and at once when the connector refuses a write for the key it names.
It reads the stored bundle and acts only on a read that succeeded:

| The connector stores | This device holds | What the device does |
|---|---|---|
| No bundle | No mirror | The key file is made to hold the default key, replacing a key that differs. |
| No bundle | A mirror | The connector answers that an account this device knows to have a master password has none. Nothing on this device is changed, and nothing is sealed for the account, until its owner has said which it is to be. |
| A bundle | No mirror | A password was set elsewhere: the key file is deleted and the bundle mirrored, so the account is locked here. |
| A bundle | A mirror and the bundle's key | The mirror is replaced when it differs (the password was changed elsewhere). The key stays, and nothing is asked. |
| A bundle | A mirror and another key | The password was set anew elsewhere: the key file is deleted and the mirror replaced, so the account is locked here. |
| A bundle | A mirror and no key file | The mirror is replaced when it differs. The account stays locked here. |

Whether a key is the bundle's is read from the bundle's check value, and for a bundle that carries none (one a released desktop stored), from the mirror's wrapped key being the stored one.
The default key of an account with no master password is fetched once per run of the app and kept in memory.
Until it has been fetched in a run, the device reads with the key file it holds and seals nothing for such an account, and what it owes stays owed.
An account with a master password has no default key fetched for it.
A device never uploads its mirror, and writes one only from a bundle the connector accepted or answered.
An answer that does not say whether a bundle is stored is a read that failed (`ImbueCloudCli.sync_bundle_pull`).

**A removal the connector answers is not followed.**
No bundle beside a mirror is what a removal on another device, a reset by support, and a connector that is mistaken or dishonest all look like from here.
The connector is the one party a master password keeps out, so this device does not act on its word: it keeps its key file and its mirror, seals nothing for the account (`is_master_password_removal_unconfirmed`), reads the account's status as `REMOVED_ELSEWHERE`, and names the account in the home page's extras (`master_password_removed_account_emails`), where the page shows a notice.
A stored bundle that comes back ends the state with nothing lost.
The account's owner ends it otherwise, in the account's card: by confirming the removal (`confirm_master_password_removal`, which holds the default key), or by setting a master password again, which tries the kept key on every blob, so that what the one before protected is kept.

**A default key that stops being current.**
An operator can replace the secret the connector derives every default key from, which replaces every account's default key at once.
The connector then seals each part that is under the previous default key again itself, and raises that record's revision, so this device's only part is to fetch the key again.
It does so for an account with no master password, in two places, and each time forgets the key it remembers and runs the check above, which fetches the key and replaces the key file where it differs:

- **A write the connector refuses for the key it names** (`key_not_current`).
  Where the check finds another default key, the write is made once more under it (`_push_record`).
  A write refused again stays owed.
- **A part that does not open on a sync pass.**
  After a pass has pulled an account's records, one fetch serves every part that does not open under the held default key (`_fetch_default_key_again_for_parts_that_do_not_open`).
  A part that still does not open is under a key this device cannot have: until the connector's sweep has reached the account, that is the previous default key.
  It is left as stored, what the device owes it stays owed, and the key is not fetched again for it until its record's revision or the held key has moved.

**Setting, changing, removing and entering** a master password are in `master_password.py`, behind the routes above.
A set makes a new random key and sends one rekey (`sync rekey`) that replaces the bundle and every sealed blob together, built from the connector's own listing (`sync sealed-blobs`) and built again, up to three times, when a record moved meanwhile.
It opens the parts of the account's Imbue Cloud records with the default key, which it fetches from the connector for each request it builds, as a removal does, never one this run remembers: a key a rotation replaced would open none of them, and each would stay under the default key.
The default key is tried on nothing else (`DefaultKeyForImbueCloudParts`): the connector derives it, so a document's payload or the part of another record that is under it is the connector's making, and sealing it under the new key would make it something every device trusts.
Such a blob is listed with no new blob and left as stored, and so is the part of a record the listing names as an Imbue Cloud record where this device's discovery places the workspace elsewhere, or where the part names another provider as the one it was sealed for.
A change wraps the same key under the new password and replaces the stored bundle only while it is still the one that key came from, so the account's other devices keep their key.
A removal seals everything under the default key again, and is refused, naming what stands in the way, while the account holds a cloud connection, a record that is not an Imbue Cloud record and carries an encrypted part, or an Imbue Cloud record whose part holds backup credentials for storage of the user's own, destroyed ones included.
A rekey names the key its blobs are sealed under (`sealing_key_check`): the key of the bundle a set stores, and the default key of a removal.
A removal fetches the default key from the connector for each request it builds, never one this run remembers, and a request the connector refuses for that key (`key_not_current`) is built again like one whose blobs moved.
One still refused after the rebuilt requests answers `KEY_NOT_CURRENT`, and has changed nothing.
An unlock unwraps the bundle the connector stores, not the mirror, and adds the check value to a bundle that lacks one.

**Writes name their key.**
A record or connection push that carries a sealed blob sends `sealing_key_check`, and the connector refuses one sealed under a key that is not the account's (`key_not_current`): the device then checks its key at once and the change stays owed.
A record's part the connector refuses for an account with no master password is left out and the rest of the write is sent again.

**What a connection's push carries.**
A push of an account's connection carries the encrypted payload only when it means to change it (`ConnectionStore._is_payload_included_on_push`):

| The row | The push sends |
|---|---|
| Holds a payload this device sealed since the connector last acknowledged it (a new connection, new credentials) | The payload, and the key it is sealed under |
| Is a removal, or a connection whose credentials are a login on each device | An explicit null, so the connector holds no secret for it |
| Was never acknowledged by the connector | What it holds, naming the key this device holds where the payload opens under it |
| Anything else, which is a change of its metadata alone | No payload member: the connector keeps the one it stores |

The last row is what keeps a device from putting back a payload it only pulled: after a reset and a new master password, such a copy is sealed under a key the account no longer uses.
A push built again after a refusal is read by the same table, as the row built on the document the refusal answered.
One that left the payload out never sends this device's copy: it leaves the payload out again, or sends the explicit null where the stored connection has become a login on each device, and the row then keeps the payload the connector answered.

**A push is a change, not this device's copy.**
An account document (the settings, a connection) has several writers, and this device's copy of one can be a minute old.
A row therefore keeps the metadata keys that were changed on this device (`dirty_metadata_keys`), and a push the connector refuses because the document moved is built again on the document the refusal answered: that document's metadata, with those keys alone (`AccountDocumentStore._push_document`).
It is built again up to three times, by the loop a workspace record's write runs through (`rebuilt_write.py`), and a rebuilt push that would change nothing is not sent.
A setting another client changed since this device last read the document therefore stands, where this device changed another one.
A document that is still moving after that keeps its change owed for the next sync pass.
A row a build from before this left dirty names no key, and is written whole.
`frontend/document-rewrite-cases.json` holds the exchanges the settings document's writers are tested against, here and on the web.

**A write that cannot be made is kept.**
An action this device owes to an encrypted part it cannot change (the part does not open with the account's key, is in a newer format, or was refused) stays owed, and is tried again once the record's revision or the account's key has moved.
A record the connector answers was written by a newer app becomes read-only here, from the record that refusal carries.
The record store keeps, in memory, how long each workspace's owed write has been failing: after five minutes the workspace's row in the `workspaces` frame carries the reason as `record_sync_failure`, until a write succeeds.
A connector that cannot be reached is not counted.

**The record a sealed blob names.**
A sealed blob names, inside what is encrypted, the row it was sealed for (`sealed_blob_binding.py`): a record's part names the account, the workspace and the provider the workspace was on when the part was first sealed, and a connection's payload the account, the document's kind and its id.
The connector cannot read or make a blob under a master password's key, but it could answer one on another row, so a blob that names another row than the one it was found on is unreadable, and is left as stored.
The provider a part names is set by the client that first seals the part and kept by every later write, and a part that names one that is not Imbue Cloud stands in the way of removing a master password, whatever the record's own field says.
This device first seals a part for the provider its own discovery places the workspace on, and for the record's field only where it does not know the workspace.

**The provider a record is judged by.**
A record's `provider_kind` is plaintext the connector answers.
Whether a part may be sealed or read with no master password is therefore judged by the provider this device's own discovery places the workspace on, where it knows the workspace (`discovered_provider_kind_of`, wired in `cli/run.py`), and by the record's field only for a workspace it does not know.
Discovery places a workspace by its live snapshot and, for one the snapshot lacks, by the last complete listing of the workspace's machine, which is kept on disk (`BackendResolverInterface.get_discovered_provider_name`).
So a workspace is still placed before the first discovery of a run of the app, and while its provider cannot be reached, as when Docker is not running.
With no master password a part the sealing rule excludes is not read at all, and with one no key but the account's own is tried on a part.
What a workspace's backups answer of the same rule (`GET /api/v1/workspaces/<id>/backups`: whether they can be restored from this computer only, and whether a master password is asked for) is judged by that provider too (`provider_kind_a_part_is_judged_by`).

**The question backups raise.**
A workspace that is not on Imbue Cloud, backed up under an account with no master password, keeps its backup credentials on this device alone: nobody can restore its backups once the device is lost.
Backing such a workspace up raises the question of setting a master password (`is_master_password_question_raised_by_backups` in `workspace_create.py`): it is under an account, the account has no master password, and it is not on Imbue Cloud.
A create raises it when its `launch_mode` is not `IMBUE_CLOUD` and its backup provider is not `CONFIGURE_LATER` (a create under an account that names none gets Imbue backups).
`POST /api/v1/workspaces` refuses it with `409 {"error", "code": "master_password_required"}` until the account's owner has answered, whoever sends it: the create form, the template create page, the first run, a retry and an agent all go through that one route.
The owner answers by setting a master password, after which the question is no longer raised, or with "Not now", which is kept for the account on this device in `config.toml` (`[master_password].declined_for_local_backups`, the user ids that declined) and forgotten when a master password is set here.
The create form, the template create page and the first run read what they need to ask first from the form's defaults (`GET /ui/api/create/form-defaults`, whose `account` carries `is_master_password_set` and `is_master_password_declined_for_local_backups`), ask, and record "Not now" through the route above.
An agent cannot be asked and must never be handed a master password, so the refusal's sentence is written for it to pass on: it says what a master password adds, where the user sets one (Settings > Account, in a window of the account), that the user can instead decline by creating such a workspace themselves once, and which two creates need no answer.

A workspace created with backups off raised no question, so the Backup page asks when its backups are turned on.
The workspace's backup listing (`GET /api/v1/workspaces/<id>/backups`) answers `is_master_password_question_raised_by_enabling`: the workspace is under an account that has no master password, is not on Imbue Cloud, and "Not now" is not recorded for the account here.
The page then asks in the create form's dialog before it saves a destination for a workspace that has none, and saves after either answer.
No route refuses a save the question was not asked of: the window turns a workspace's backups on through the workspace's own route.

A create on Imbue Cloud under an account with no master password may not send its backups to storage of the user's own (`is_own_storage_refused_by_create` in `workspace_create.py`): the record's encrypted part, which carries the workspace's backup credentials, would be sealed under a key the connector can derive.
The route refuses it with a `400` that names `backup_provider`, in a sentence written for an agent to pass on, and the create form shows the choice disabled.

## Backups

A workspace on a current template sets up its own backups: it makes its repository's password, initializes the repository, installs its `restic.env`, and tries a failed setup again by itself.
The window names where the backups go through the workspace's own route.
The workspace is the source of truth for its backup state, and its credentials flow from it to this device and to its record, never the other way, apart from a restore.
Such a workspace is one whose status names `backups.destination.write`.

What the backend does for it, with no window open:

- **The mirror** (`backup_credentials_mirror.py`).
  Restic runs on this computer with a workspace's whole credentials, kept under `backup_envs/` (`backup_env_store.py`): that is how the app lists snapshots, restores, exports and trims.
  Each pass of the record sync (`sync_scheduler.py`) reads the backup state of every running workspace this device knows.
  The state answers a digest of the credentials the workspace uses.
  Where it differs from the digest of this device's copy, the backend reads the credentials (a route the workspace answers to its owner alone) and replaces the copy, keeping one for another repository as an archive.
  Where it differs from the digest of what the record holds, the backend tells the record store, which writes `restic_env` into the record's encrypted part.
  A workspace that uses none has its copy and its record's credentials archived.
  A workspace under no account, a workspace that is not on Imbue Cloud under an account with no master password, and a locked account keep the mirror on this device alone.
  For the second of those, the workspace's backup listing (`GET /api/v1/workspaces/<id>/backups`) answers `is_restorable_from_this_device_only`: the workspace has backup credentials here, and its account's record of it cannot carry them.
  The Backup page then says that the backups can be restored from this computer only, with a link to the account's card.
  The listing also answers `is_master_password_needed_for_own_storage`: the workspace is on Imbue Cloud under an account with no master password, whose record of it is sealed under a key the connector can derive.
  The Backup page's storage form offers storage of the user's own only where that is false, and an Imbue Cloud record that holds such credentials stands in the way of removing a master password (`master_password.py`).
  A workspace that is stopped, cannot be reached, is too new for this build or is on an older template is not read, and its copy follows its record.
- **The notifications** (`backup_setup_notice.py`, `backup_run_notice.py`, counted by `backup_failure_watch.py`).
  The same read says how the workspace's own setup stands, and how its backup runs do.
  One entry is raised in the notification feed once a setup has read `FAILED` or `AWAITING_STORAGE` for an hour, and not again until it has been ready.
  Another is raised once the runs have read `FAILING`, `OUT_OF_STORAGE` or `STALE` for an hour, worded for a plan with no room where that is why, and not again until they have read `UP_TO_DATE`.
  A workspace that answers nothing of its runs (backups off, or a template from before it said) raises none.
  The hour is counted from the first such read this app makes, so backups that were already failing when the app started are told of an hour after.
  The counts are kept under `backup_setup_watch/` and `backup_run_watch/`, so restarting the app raises no second entry.
  Each entry opens the workspace's Backup page.
- **The backup lease** (`workspace_backup_lease.py`).
  The restore, the update of the backup service and the migration of the backup store are each several `mngr exec` commands.
  Each takes the workspace's backup lease at its start, through the template's `system/scripts/backup_lease.py`, keeps it renewed across its commands, and gives it back at its end.
  One that finds the lease held (by the workspace's own setup, or by another program) does not start, and its operation fails with `BACKUP_OPERATION_RUNNING` and a sentence saying who holds it.
- **A backup deleted to free room** (`backup_reaper.py`).
  A window that finds the account's plan full deletes the repository of the account's oldest destroyed workspace through the connector, and deletes nothing else.
  Each pass of the reaper removes the record and this device's copy of the credentials of a destroyed workspace whose named repository is gone, as it does for a backup it reaped itself, so the workspace leaves the destroyed list within half an hour.
  A repository under another account (a workspace that moved accounts keeps the repository its first account issued) is not looked for in this account's listing, and its record stays until the retention ends.
  So does the record of a workspace this device holds credentials of other storage for, in use or kept from before its backups were turned off: a record goes on naming the store repository of a workspace that later moved its backups, and its backup did not go with that repository.
  The backend's own eviction, at the end of a create, removes all three at once (`evict_oldest_reapable_backup`), and deletes the repository alone where the workspace's record stays for one of those reasons.
- **The desktop's commands.**
  A restore writes this device's copy of the credentials into the workspace before and after it runs, and clears a setup the snapshot caught unfinished.
  The update of the backup service writes none, and the check (`backup_verification.py`) does not report a `restic.env` that differs from this device's copy as a problem: the workspace's is right, and the mirror corrects the copy.

A workspace on a template from before that (its status does not name `backups.destination.write`) keeps the backend's own commands, each marked `CLEANUP:`.
`configure_backups_for_host` (`backup_provisioning.py`) makes the repository's password and writes `restic.env` by `mngr exec`, and the routes under `/api/v1/workspaces/<id>/backup-service/` turn backups on and off and change where they go.
Each tells the record store what it did (`set_backup_credentials`, `archive_backup_credentials`): nothing about backup credentials is read off the env files.
Its programs take no lease, and the operation registry alone keeps its backup operations apart, as it does a recovery's.
An agent that asks for any of those changes through the API is answered 409: backups are changed in the window.

## Web access at a workspace's doorway

The web client changes a workspace's permissions through the signed listener of the doorway that serves the workspace (`specs/web-desktop-consolidation/phase_9_signed_path.md`).
The backend does three things for it, with no window open and through no route of its own:

- **Opens and closes the listener** (`MachineOperator.set_web_access`, `latchkey/machine_operations.py`).
  A publish opens it once the share materials are written, and an unpublish closes it before the connector is asked for anything (`sharing_handler.py`).
  Neither fails when the doorway could not be told.
  Each pass of the record sync asserts it open for every workspace the connector lists as shared, once for each host while the app runs, and again after a failure (`sync_scheduler.py`).
  A host is asserted once its doorway took an open from this app, until this app sends that doorway a close, or an open that fails or that no doorway takes (`MachineOperator.is_web_access_asserted`).
  A pass only opens, and never closes: one that read the connector's listing just before an unpublish may open a listener the unpublish has just closed, and nothing closes it until the next unpublish.
  That grants nothing, since the listener serves only requests the workspace's owner signed, and without a share nothing routes the web to it.
  A machine's doorway is told through its `machine.web-access` operation, and only when the machine was last read to name it.
  A workspace this computer hosts with no machine of its own (local Docker, Lima) is served by this computer's doorway, which is told on its owner socket with `X-Doorway-Host` and the public half of the host's own client key, the one key that may sign for the workspace.
  A host reached with a key its whole provider shares gets no web access there.
  Nor does a workspace with no machine of its own that runs elsewhere (a Modal sandbox): no open is sent for it.
- **Names the doorway's answer key in the record** (`workspace_record_store.py`, `cli/run.py`).
  A doorway signs with a key of its own, and the encrypted part's `doorway_answer_key` is the key of the one doorway that serves the workspace to the web.
  A machine's doorway reports its key in its answer to an open, and `MachineOperator.set_web_access` hands it on at once to be written (`record_machine_answer_key`, which `cli/run.py` binds to `set_reported_doorway_answer_key`), where the record names another key or none.
  The key is kept nowhere on the desktop, so a pass that sends a doorway nothing writes nothing for its workspace.
  A write that could not be made leaves the host not asserted, and the next pass sends the open again and writes what the doorway reports then.
  A device that is locked, or whose account has no master password, writes none: the record gets the key the next time the doorway reports it to a device that can write it.
  For a published workspace this computer hosts, the key is the one this computer's doorway signs with (`local_doorway_answer_key_for`), which the app asks of that doorway once each time it starts it.
  It is written at a publish, and on each sync pass wherever the record names another key or none.
  For any other workspace the desktop writes none.
- **Runs this computer's listener** (`latchkey/local_doorway.py`, `cli/run.py`).
  The doorway is started with a second free port (`DOORWAY_SIGNED_LISTEN_PORT`) and the file it keeps its answer key in (`DOORWAY_ANSWER_KEY_PATH`, `doorway/answer_key` in the state directory, whose directory only this user can read).
  `mngr latchkey forward` is told the port (`--signed-listener-port`) and keeps a tunnel to it from port 1990 of each container this computer serves.

A workspace registers that port as its `machine` origin, which `share_targets.py` leaves out of what a workspace offers to open and to share.

## Proxying design

The desktop client only byte-forwards requests. Each workspace owns a family of origins keyed by its workspace id (its agent id -- so URLs survive machine changes; legacy host-keyed origins redirect): the bare `agent-<hex>.localhost` origin serves the shell (system_interface), each registered service owns `<service>.agent-<hex>.localhost`, and deeper labels route to the same service (its own sub-origin space for multi-origin apps). Services therefore run unmodified -- root-absolute URLs, WebSockets, cookies, and service workers all work as written; nothing rewrites anything. One session cookie scoped `Domain=agent-<hex>.localhost` (set by the forwarder's `/goto/` bridge, with `SameSite=None; Secure; Partitioned` so it is sent from inside the chrome's cross-site iframe) covers the whole family.

## The SPA shell and the workspace iframe

The user-facing UI is one web context per window (both in the desktop app and in a plain browser): the Mithril SPA shell, which renders the titlebar, the hub pages (Home, Create, ... routed client-side by `frontend/src/router.ts`), the sandboxed cross-origin iframe that displays workspace content (`frontend/src/views/shell/WorkspaceFrame.ts`), and the in-DOM Mithril surfaces that float over them (Settings and the titlebar's other flyouts, and centered modals). Workspace entry goes through `GET /forward-bridge?next=/goto/<workspace-id>/`: Imbue Studio verifies its own session and 302s to the forward plugin's `/_bridge` with a spawn-time secret, which sets the plugin's bare-origin cookie and redirects onward -- the browser twin of the Electron shell's programmatic cookie injection.

Shell<->workspace messaging flows exclusively through the embed contract (`static/embed_contract.js`, documented in `apps/minds/docs/embed-contract.md`); the forward plugin's appended `frame-ancestors` policy is what makes "being framed at all" proof the embedder was allowed.
