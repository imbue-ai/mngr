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
    "local" for this device only; required: the providers panel and the create form pass the window's account). A this-device-only Modal connection
    may also name its Modal namespace (``modal_user_id``, the block's ``user_id`` and so the
    environment name) instead of deriving it from the connection id; 400 under an account owner. The connection is stored
    and its provider block materialized at once; then the route answers 202 with an operation handle
    (``operation_id`` is the connection's instance name, ``kind`` is ``connection_add``) and a worker
    validates the credentials against the cloud (``mngr <backend> prepare``, or one listing for Modal)
    and, for an account owner, pushes the document. A validation failure (``credentials_rejected``,
    502) or a failed push (``sync_failed``, 502: adding a synced connection needs the connector) rolls
    the connection back. 400 for an unknown or signed-out owner; 409 when the owning account is locked
    here or has no master password; 503 (the row dropped) when the signed-in account listing fails, so
    the caller retries, and 503 when the connection stores or the app's concurrency group are not wired.
    Error bodies of the add, update and delete routes (and the failure a status read reports) carry a
    ``code`` naming the failure where the status alone is ambiguous: ``master_password_required`` (409),
    ``connection_in_use`` (409), ``connection_removed_elsewhere`` (409, PUT), ``connection_too_new`` (409: a
    newer app wrote the connection, so this one cannot change or remove it), ``credentials_rejected``
    (502), ``sync_failed`` (502), ``account_listing_failed`` (503).

    Instead of pasted keys, a connection may name a login installed on each device that uses it
    (``credential_source: "local_profile"``): an AWS profile (``aws_profile``), the tenant and
    subscription of an ``az login`` (``azure_tenant_id``, ``azure_subscription_id``), or a Modal
    profile (``modal_profile``); GCP has no such form (400). The login rides the connection's
    plaintext placement, the document carries no payload, and the provider block names the login
    instead of keys, so nothing secret is stored or synced. The same validation runs. A device
    without that login sees the connection as ``PROFILE_MISSING`` in the providers panel, with the
    command that sets it up; discovery re-checks it every two minutes on its own.

`/api/v1/desktop/cloud-accounts/local-profiles?backend=<aws|azure|modal>` (GET):
    the logins on this machine a connection of that backend can name, read from the tools' own
    files (``~/.aws/config`` and ``~/.aws/credentials``, ``azureProfile.json``, ``~/.modal.toml``):
    ``name``, ``label``, the AWS profile's ``region``, the Azure subscription's ``tenant_id`` and
    ``subscription_id``, and an ``unusable_reason`` for a login the app cannot use (an AWS profile
    with an ``mfa_serial``).

`/api/v1/desktop/cloud-accounts/<instance>/recheck` (POST):
    re-checks a connection now by bouncing discovery: the providers panel's "Check again" button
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

The providers panel on the home screen is fed by the `/ui/ws` channel's ``providers`` frame, scoped
to the window's account: that account's section (its Imbue Cloud instance and its connections, each
with a status; an empty signed-out section for an account that is signed out), the local profile's
section, and the device providers (docker, lima, vultr).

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
    Forwards to the service `<service_name>` of the workspace `<agent_id>` through the local forward, by the route the welcome chat's seed takes (`workspace_service_route.py`): a request to the forward's port with `Host: <service_name>.<agent_id>.localhost`, the forward's session cookie, and the forward's own CA trusted.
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
  A workspace under no account, an account with no master password and a locked account keep the mirror on this device alone.
  A workspace that is stopped, cannot be reached, is too new for this build or is on an older template is not read, and its copy follows its record.
- **The notification** (`backup_setup_notice.py`).
  The same read says how the workspace's own setup stands.
  One entry is raised in the notification feed once a setup has read `FAILED` or `AWAITING_STORAGE` for an hour, and not again until it has been ready.
  The count is kept under `backup_setup_watch/`, so restarting the app raises no second entry.
  The entry opens the workspace's Backup page.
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
  A pass that finds a workspace listed no more closes the listener a pass asserted for it, when this app's last word to the doorway was an open: a pass that read the listing before an unpublish deleted the share can open the listener the unpublish closed.
  A machine's doorway is told through its `machine.web-access` operation, and only when the machine was last read to name it.
  A workspace with no machine of its own is served by this computer's doorway, which is told on its owner socket with `X-Doorway-Host` and the public half of the host's own client key, the one key that may sign for the workspace.
  A host reached with a key its whole provider shares gets no web access there.
- **Names the doorway's answer key in the record** (`workspace_record_store.py`, `host_access_material.py`).
  The encrypted part's `doorway_answer_key` is the machine's SSH host key as this device pins it, or, for a workspace this computer serves that is published, the key this computer's doorway signs with.
  It is written wherever the record names another key: on each sync pass, when a created workspace's record is seeded, and at a publish.
- **Runs this computer's listener** (`latchkey/local_doorway.py`, `cli/run.py`).
  The doorway is started with a second free port (`DOORWAY_SIGNED_LISTEN_PORT`) and the file it keeps its answer key in (`DOORWAY_ANSWER_KEY_PATH`, `doorway/answer_key` in the state directory, whose directory only this user can read).
  `mngr latchkey forward` is told the port (`--signed-listener-port`) and keeps a tunnel to it from port 1990 of each container this computer serves.

A workspace registers that port as its `machine` origin, which `share_targets.py` leaves out of what a workspace offers to open and to share.

## Proxying design

The desktop client only byte-forwards requests. Each workspace owns a family of origins keyed by its workspace id (its agent id -- so URLs survive machine changes; legacy host-keyed origins redirect): the bare `agent-<hex>.localhost` origin serves the shell (system_interface), each registered service owns `<service>.agent-<hex>.localhost`, and deeper labels route to the same service (its own sub-origin space for multi-origin apps). Services therefore run unmodified -- root-absolute URLs, WebSockets, cookies, and service workers all work as written; nothing rewrites anything. One session cookie scoped `Domain=agent-<hex>.localhost` (set by the forwarder's `/goto/` bridge, with `SameSite=None; Secure; Partitioned` so it is sent from inside the chrome's cross-site iframe) covers the whole family.

## The SPA shell and the workspace iframe

The user-facing UI is one web context per window (both in the desktop app and in a plain browser): the Mithril SPA shell, which renders the titlebar, the hub pages (Home, Create, ... routed client-side by `frontend/src/router.ts`), the sandboxed cross-origin iframe that displays workspace content (`frontend/src/views/shell/WorkspaceFrame.ts`), and the in-DOM Mithril surfaces that float over them (Settings and the titlebar's other flyouts, and centered modals). Workspace entry goes through `GET /forward-bridge?next=/goto/<workspace-id>/`: Imbue Studio verifies its own session and 302s to the forward plugin's `/_bridge` with a spawn-time secret, which sets the plugin's bare-origin cookie and redirects onward -- the browser twin of the Electron shell's programmatic cookie injection.

Shell<->workspace messaging flows exclusively through the embed contract (`static/embed_contract.js`, documented in `apps/minds/docs/embed-contract.md`); the forward plugin's appended `frame-ancestors` policy is what makes "being framed at all" proof the embedder was allowed.
