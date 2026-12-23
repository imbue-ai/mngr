# Changelog - mngr_forward

A concise, human-friendly summary of changes for the `mngr_forward` library. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: `mngr forward --isolate-default-service-origin` (requires `--service`) adds `Origin-Agent-Cluster: ?1` to responses on the default service's origins unless the backend set it, so browsers keep those pages in their own process.

### Changed

- Changed: A request for an agent discovery does not know logs a rate-limited warning saying whether discovery is still pending or does not list the agent.

### Fixed

- Fixed: `mngr forward` answers `UNKNOWN_AGENT` only once every provider the discovery observer polls has reported in the current run, and `DISCOVERY_PENDING` until then; it used to call a slower provider's agents unknown.
- Fixed: A host whose SSH connect hangs or is slow to fail delays only its own requests, no longer every other host's tunnels.

## [v0.3.0] - 2026-12-14

### Added

- Added: 502/503/504 responses the proxy generates itself carry `X-Mngr-Forward-Reason` (the cause) and `X-Mngr-Forward-Request-Sent` (`no` only when the request never reached the backend).
- Added: An HTTP request whose tunnel connection fails to open is re-dialed up to twice before the proxy gives up.
- Added: Reason `LOCAL_TUNNEL_REFUSED` (in the failure envelope and `X-Mngr-Forward-Reason`) for a request refused by this device's own end of a tunnel, instead of `CONNECT_ERROR` / `NOT_ANSWERING`.

### Changed

- Changed: The `httpx2` dependency floor moves from 2.12.0 to 2.13.1, the version the rest of the repo now requires.
- Changed: `mngr forward` follows each agent's services with `mngr event <agent>@<host>.<provider>`, skipping a discovery pass so a new workspace's origins route sooner; it logs each stream's time to first event.
- Changed: A broken-off connection gets a page with Try again and "See details", a spent sign-in link offers the path it was for, and framed proxy pages post their reason to the parent window.
- Changed: `mngr forward` requests zlib compression on SSH connections to non-loopback hosts, so remote workspace pages load faster (~2.8 s vs ~4 s in one measurement).
- Changed: The reverse-tunnel warning for a refused SSH login is worded to survive Sentry's default scrubber, says whether the offered key is per-host or provider-wide, and, when the user's own SSH setup was offered, counts agent keys and lists the `~/.ssh/id_*` files tried.
- Changed: `mngr forward` relays backend responses unmodified (original `Content-Encoding` and `Content-Length`, no added `Accept-Encoding`) and streams bodies over 1 MiB instead of buffering them; a relay cut short is reset per stream over HTTP/2 (`RST_STREAM`), and the advisory `STALLED` envelope is cancelled once response headers arrive.

### Fixed

- Fixed: An SSH host that closes the connection during the handshake or while a reverse tunnel is being set up now surfaces as an `SSHTunnelError` (`HOST_CONNECT`) instead of a bare paramiko `EOFError` that used to kill the reverse-tunnel health-check thread and abort the latchkey discovery cycle.
- Fixed: Removing a reverse tunnel and `SSHTunnelManager.cleanup()` no longer raise when the host hangs up during the best-effort remote port-forward cancel.
- Fixed: SSH tunnel setup reports the real authentication failure instead of `encountered RSA key, expected OPENSSH key`, authenticates a host with its own key alone, and closes connections that fail key or host-key checks instead of leaking one per retry.
- Fixed: `mngr forward` sessions no longer end 30 days after sign-in while in use: every HTTP response to a request with a valid signed session cookie re-issues a fresh one (WebSocket handshakes, expired or altered cookies and preauth values are not renewed).
- Fixed: `HEAD` requests through `mngr forward` report the backend's `Content-Length` instead of 0.
- Fixed: Reverse tunnels sharing one SSH connection each reach their own local port (previously all reached the last tunnel's), and removing one no longer stops the others.
- Fixed: On macOS, a page opening many connections to one remote agent no longer gets 503s: each tunnel's local socket backlog is the system maximum instead of 8.

## [v0.2.1] - 2026-10-28

### Added

- Added: `local_ca_dir` and `local_ca_cert_path` in `imbue.mngr_forward.tls`, and `forward_plugin_state_dir` in `imbue.mngr_forward.primitives`, so host applications can locate the proxy's local CA certificate from the mngr host dir alone and pin it when verifying the proxy's TLS.

### Changed

- Changed: Leaves minted for a service origin too long for an X.509 CommonName now carry a non-empty subject (`O=mngr forward local service`) instead of an empty one, which Chromium requires (it refused the old leaf with `ERR_CERT_INVALID`).

### Fixed

- Fixed: `mngr forward` no longer leaks a connection-pool slot each time a client gives up on a request before the proxy starts handling it; enough of those (e.g. after sleep/wake) used to exhaust a tunnel's pool ("Proxy connection pool exhausted") until the forward was restarted. The proxy's HTTP clients now use `httpx2` instead of `httpx`.

## [v0.2.0] - 2026-10-22

### Added

- Added: `mngr forward --use-http2` flag terminates TLS and negotiates HTTP/2 (via ALPN) for the workspace origin instead of plain HTTP/1.1, so the workspace UI is no longer capped by Chromium's ~6-connection-per-origin HTTP/1.1 limit. When set, the proxy mints a fresh leaf cert at startup (SANs `localhost`, `*.localhost`, `127.0.0.1`) plus a per-SNI cert for each nested `.localhost` origin, all signed by a persistent local CA under `$MNGR_HOST_DIR/plugin/forward/ca/`; `mngr forward --trust-ca` installs that CA into the platform trust store (macOS login keychain, Linux per-user NSS). It serves TLS + h2 via hypercorn (replacing uvicorn), and its client-facing URLs become `https`/`wss` with the `mngr_forward_session` cookie marked `Secure`. WebSockets (terminal, log stream, `/api/ws` state socket) keep working over the TLS connection. Off by default (a human running `mngr forward` still gets plain HTTP/1.1); there is no runtime HTTP fallback — if TLS setup fails the proxy exits during startup naming TLS/HTTP-2 as the cause.
- Added: `mngr forward` persists its per-agent service map to a small on-disk cache (`$MNGR_HOST_DIR/plugin/forward/service_map.json`) while running, and seeds the resolver from it at startup. A restored window onto a remote mind whose container is up becomes routable as soon as discovery supplies membership + SSH info, instead of waiting on the slow per-agent `mngr event ... services` stream (measured ~10s cold, ~50s under spawn contention). The live stream still runs and overwrites the seed as soon as it delivers, so a stale seed self-corrects within one stream connect. An empty, missing, or corrupt cache is a no-op.
- Added: `mngr forward --on-error {abort,continue}` flag (default `abort`). Under `continue`, the `--no-observe` startup snapshot tolerates an unauthenticated/unreachable provider (runs `mngr list --on-error continue` and forwards the agents the healthy providers reported instead of failing to start).
- Added: Embedding by a trusted host app: a `Content-Security-Policy: frame-ancestors` header is appended to every proxied response, allowing only `--embedder-origin <scheme://host[:port]>` (repeatable) beyond the workspace's own origins (breaking: previously no header was sent, so any page could iframe a workspace); `/_bridge?token=...&next=...` with `--browser-bridge-token` gives an authenticated browser the session cookie without a one-time code; TLS-mode session cookies are `SameSite=None; Secure; Partitioned`.
- Added: `--request-headers-file <path>`: a JSON map of agent id (or `"*"`) to headers; the proxy strips any inbound header named in the file and sets the agent's entry on every proxied HTTP request and WebSocket handshake, re-reading the file when it changes.
- Added: `system_interface_backend_answered` envelope, emitted at most once per agent every five seconds when the agent's shell service answers 2xx or accepts a websocket.
- Added: `SSHTunnelManager.remove_reverse_tunnel(ssh_info, local_port)`, the inverse of `setup_reverse_tunnel`, which leaves the agent's other tunnels alone.
- Added: SSH tunnels (forward and reverse) support credential-deferring SSH hosts (no mngr-owned key, e.g. `DOCKER_HOST=ssh://...`), verifying the host key against `~/.ssh/known_hosts` and using paramiko's default key lookup.
- Added: `render_loading_card` and `LOADING_CARD_CSS` expose the "Loading workspace" card for embedding in a consumer's own page.

### Changed

- Changed: The forward stream manager now logs provider-level discovery errors once per process via the shared `DiscoveryErrorLogSuppressor` (with an info-level recovery line when discovery next succeeds), instead of one warning per poll cycle. Host- and agent-attributed discovery errors keep logging on every occurrence.
- Changed: `mngr forward` consumes mngr's new per-provider discovery model — the stream manager feeds every parsed discovery event into the shared span-aware `DiscoveryStateAggregator` and reacts to the returned membership delta (newly-present agents get a tunnel + `mngr event` stream, newly-absent agents are torn down). The plugin routes `ProviderDiscoverySnapshotEvent` (`DISCOVERY_PROVIDER`) plus incremental agent/host events; handling of the legacy global `FullDiscoverySnapshotEvent` (`DISCOVERY_FULL`) has been removed. Retain-on-provider-error semantics are unchanged, now provided by the aggregator's per-provider scoping.
- Changed: Every registered service gets its own browser origin, `<label>.agent-<hex>.localhost` (an unguessable per-service `<name>-<rand>` label carried by the `services` event), instead of each agent having one `agent-<hex>.localhost` origin that reached only the configured `--service`; the bare agent origin still serves that service but 302s HTML navigations to its label origin, and the `/goto/<agent-id>/` bridge accepts a service label and sets a domain-scoped cookie that covers every service origin.
- Changed: Proxied requests no longer time out after 30s of backend silence: the 30s mark emits an advisory `STALLED` envelope (`SystemInterfaceBackendFailureReason.STALLED`, not an error), a request ends when its client disconnects, and backend read/write silence is bounded at 10 minutes (SSE streams keep 30s).
- Changed: `CONNECT_ERROR` is split into `TUNNEL_SETUP_FAILED` (this device's trust material or socket), `POOL_EXHAUSTED` and `BACKEND_NOT_LISTENING` (host refused the channel), and failure envelopes carry a `detail` field; a backend that resets before answering is a 503 connect failure rather than a 502 `SSE_EOF`.
- Changed: The resolver, stream manager and service-map cache are keyed by agent instance (`<agent_id>@<host_id>`), and per-agent `mngr event` streams address `ID@HOST`; cache entries keyed by bare agent id are dropped at startup.
- Changed: Dead per-agent `mngr event` streams respawn with exponential backoff (2s doubling to 60s; a flat 15 minutes after repeated target-not-found exits) and are held back while discovery reports the host stopping, stopped, paused, crashed, failed or destroyed; a child whose reader dies now exits so it is respawned, and its exit log includes its last stderr lines.
- Changed: Discovery lines written by a different mngr version are skipped with one warning per distinct failure, and additive fields from newer versions parse cleanly.
- Changed: `mngr forward` logs why it exits (the signal, or the escaping exception and its frame, plus the exit status) and, when an agent host's sshd refuses this device's key, what was offered (user, port, error, key SHA256 fingerprint and mtime, allowed auth types); serve-loop exceptions are logged as one line (traceback at debug), each repeating failure at most once a minute.
- Changed: Per-agent services streams run `mngr event ... --latest-by services:service`, so a (re)spawned stream replays each service's latest registration instead of the agent's whole services history.

### Removed

- Removed: The `resolver_snapshot` envelope.
- Removed: The per-agent `requests` event source from the default stream sources; only `services` remains.

### Fixed

- Fixed: "Loading workspace" proxy loader now re-attempts the workspace by polling in the background and reloading once it answers, instead of full-reloading itself every second via a `<meta http-equiv="refresh">`. The old full reload stole OS focus from any other view layered over the loader (in the minds app, the bug-report modal), which made the modal's text field impossible to type into — the focus was cleared every second. Polling leaves the loader (and any overlay focused above it) untouched while waiting, and also keeps the spinner from visibly jumping on each tick.
- Fixed: Forward respawns a dead per-agent events stream instead of skipping it forever. After an agent's host restarted, the `mngr event --follow` child exited and `_start_events_stream`'s guard skipped the dead entry, so the service map stayed empty and the proxy returned 503 indefinitely even though discovery (including fresh SSH info) had fully recovered. The guard now treats a dead entry as absent: it drops the exited child, logs the respawn, and starts a fresh stream; respawns ride the periodic discovery snapshot, and already-known services are preserved across the respawn.
- Fixed: The websocket forward path now emits a `system_interface_backend_failure` envelope when the backend connection fails (unresolved target, SSH-tunnel setup failure, refused host-loopback dial, or a connect-time backend-websocket failure), matching the HTTP/SSE paths. Previously a consumer like minds could go blind to a dead system interface whose only live channel was a websocket — the user was stranded on a frozen workspace because the recovery redirect never fired.
- Fixed: `mngr forward --use-http2` no longer dumps "Unhandled exception in client_connected_cb / TimeoutError: SSL shutdown timed out" tracebacks for abandoned TLS connections. The serve loop bounds the wait for the peer's close_notify to a few seconds (instead of asyncio's full 30-second SSL shutdown timeout) and drops benign teardown errors of already-dead connections (SSL-shutdown `TimeoutError`, TLS handshake failures) instead of logging them as unhandled exceptions.
- Fixed: `mngr forward` exits 0 within seconds on SIGTERM/SIGINT instead of waiting out the 10-second thread-exit timeout and failing with `StrandTimedOutError` (exit status 1).
- Fixed: Unbounded memory growth: the supervised `mngr observe` and `mngr event` children no longer retain every output line.
- Fixed: The tunnel relay uses `poll()` instead of `select()`, so a process holding descriptors numbered 1024 or above no longer fails every relay with `ValueError: filedescriptor out of range in select()`.
- Fixed: SSH tunnels no longer wedge after a laptop sleep or a silently dead connection: channel opens are bounded to 30s and run per connection, a timed-out open retires the cached connection, tunnels built before a suspension are rebuilt before use, and a tunnel's Unix socket is listening before its path is handed out.
- Fixed: SSE streams whose client went quiet (e.g. a half-open HTTP/2 connection after a sleep) no longer pin pooled backend connections until every request times out: client writes have a 30s budget, backend streams close on every exit path, pools have explicit ceilings (1000 loopback, 200 per agent tunnel), and pool exhaustion returns 504 "Proxy connection pool exhausted".
- Fixed: The WebSocket forwarder closes the client (code 1011) when the backend leg ends, instead of leaving it half-open with real-time updates silently stopped.

### Security

- Security: SSH tunnels no longer fall back to trust-on-first-use (`AutoAddPolicy`) when a host's known_hosts file is missing; connecting requires a pinned host key (`SSHTunnelError` otherwise), the host's explicit `known_hosts_path` is preferred, and missing known_hosts or key material is refused before connecting, naming the paths checked.

## [v0.1.6] - 2026-06-18

## [v0.1.5] - 2026-06-16

## [v0.1.4] - 2026-06-16

## [v0.1.3] - 2026-06-15

## [v0.1.2] - 2026-06-13

### Fixed

- Fixed: Reverse SSH tunnel teardown no longer leaves the forwarded port allocated on the remote sshd (which had caused the next run's port-forward request to be denied). `SSHTunnelManager.cleanup()` now attempts to cancel each reverse port forward unconditionally, instead of skipping the cancel when the connection looks inactive. Every tunnel SSH connection also sends periodic keepalives so an idle reverse tunnel does not silently die and the health check can repair a dead connection promptly.

## [v0.1.1] - 2026-06-08

### Added

- Added: Auto-discovered as a publishable package by the release tooling (it is a standalone `mngr forward` plugin, usable outside the minds bundle); will be offered for first publication to PyPI on the next release.

## [v0.1.0] - 2026-06-05

### Added

- Added: `mngr_forward` emits `system_interface_backend_failure` envelopes (renamed from `workspace_backend_failure`) on connection errors, mid-SSE EOF, or 5xx responses, so consumers like minds can drive a recovery UI; the plugin's 503 fallback page is now a styled card with a loading spinner.
- Added: `ReverseTunnelInfo.agent_id` field and matching `agent_id` parameter on `setup_reverse_tunnel`; new `remove_reverse_tunnels_for_agent(agent_id)` method that tears down every reverse tunnel tagged with a given agent (careful not to close an SSH client shared with live forward tunnels).
- Added: New `resolver_snapshot` envelope — the plugin emits the full per-agent service map on every mutation (both `update_services` and the destruction paths) so a consumer's mirror does not retain stale entries for destroyed agents. The full map is sent on every change (no per-agent diff) so a late-attaching consumer only needs the most recent envelope to be in sync.
- Added: `mngr forward --observe-via-file` makes the forward server consume discovery by tailing the shared discovery events file in-process instead of spawning its own `mngr observe --discovery-only` subprocess. Per-agent `mngr event` streams are still spawned for discovered agents. The flag is mutually exclusive with `--no-observe` and works with either `--service` or `--forward-port`. In this mode SIGHUP is a no-op (there is no observe child to bounce; the file's writer re-emits snapshots the tailer picks up automatically).

### Changed

- Changed: `SSHTunnelManager` (in `mngr_forward/ssh_tunnel.py`) is now the single SSH tunneling implementation in the monorepo — absorbed the latchkey package's parallel copy. The reverse-tunnel repair loop now uses per-tunnel exponential backoff (1s, 2s, 4s, ..., capped at 5min) instead of a flat 30s cadence; failures clear on successful repair.
- Changed: `mngr forward` no longer crashes when its bind port is already in use — `--port` is now optional and falls back to an OS-assigned port if the default (8421) is taken; the server binds its listen socket up front and hands it to uvicorn so the `listening` envelope always reports the bound port.
- Changed: Renamed the workspace-server envelope contract to system-interface in lockstep with the mngr-side rename (`WorkspaceBackendFailure*` → `SystemInterfaceBackendFailure*`, envelope type `workspace_backend_failure` → `system_interface_backend_failure`); the 503 loader page now reads "System interface starting".
- Changed: Picks up the `FullDiscoverySnapshotEvent` schema bump (`providers`, `error_by_provider_name`); older builds raise `DiscoverySchemaChangedError` against new snapshots.
- Changed: `mngr forward` no longer drops a live agent when its provider's discovery merely errored on a poll — the stream manager retains agents whose provider is in the snapshot's `error_by_provider_name`, keeping their service mapping and per-agent event stream alive (logged at debug). A retained agent is only torn down on an explicit destroy or a later successful snapshot that omits it.
- Changed: Stopped following the per-agent `refresh` event source in `ForwardStreamManager`; default event sources are now just `services` and `requests`. The refresh-via-desktop-client mechanism has been superseded by an `open_tab` WebSocket broadcast from the workspace server.
- Changed: Unreachable backends (SSH-tunnel setup failure and refused host-loopback dial) are now treated as backend failures — the plugin emits a `CONNECT_ERROR` `system_interface_backend_failure` envelope and serves the styled "Loading workspace" loader to HTML callers. The "Loading workspace" loader no longer shows the explanatory "This page will reload automatically…" line.
- Changed: HTTP error handling simplified — the plugin no longer special-cases which status codes matter (previously tagged only 502/503/504 as `FIVEXX_RESPONSE` and 404-on-`GET` as `NOT_FOUND_RESPONSE`). It now forwards every response unchanged and emits a single `ERROR_RESPONSE` reason (carrying the `status_code`) for any non-2xx response, leaving the policy decision to the consumer.
- Changed: Added to the release tooling's publish graph (`scripts/utils.py`); will be offered for first publication to PyPI on the next release. Previously-unpinned internal deps (`imbue-mngr`, `imbue-common`, `concurrency-group`) are now pinned with `==` to their current workspace versions, as a published wheel requires. No runtime change.

### Fixed

- Fixed: "Workspace server starting" loader spinner animation duration now matches the page's 1-second auto-refresh interval so the spinner is at the cycle boundary when the reload fires.

## [v0.2.7] - 2026-05-11

### Added

- Added: New `mngr_forward` plugin (`libs/mngr_forward/`) that serves `<agent-id>.localhost:8421/*` subdomain forwarding, signed login cookies, optional reverse SSH tunnels (`--reverse`), and CEL agent/event filters; SIGHUP bounces just the `mngr observe` child.

### Fixed

- Fixed: `mngr forward` subprocess no longer pegs ~130% CPU after agents disconnect — the bidirectional relay (lifted to `mngr_forward/relay.py`) now terminates when the paramiko channel has received EOF.
