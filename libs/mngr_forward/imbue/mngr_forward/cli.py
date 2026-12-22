"""Click entry point for ``mngr forward``."""

import asyncio
import os
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from collections.abc import Awaitable
from collections.abc import Callable
from pathlib import Path
from typing import Any
from typing import Final

import click
from hypercorn.asyncio import serve as hypercorn_serve
from hypercorn.config import Config
from loguru import logger
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroupState
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.primitives import NonNegativeInt
from imbue.imbue_common.primitives import PositiveInt
from imbue.imbue_common.pure import pure
from imbue.mngr.api.discovery_events import get_discovery_events_path
from imbue.mngr.cli.common_opts import add_common_options
from imbue.mngr.cli.common_opts import setup_command_context
from imbue.mngr.cli.help_formatter import CommandHelpMetadata
from imbue.mngr.cli.help_formatter import add_pager_help_option
from imbue.mngr.config.data_types import CommonCliOptions
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.primitives import AgentInstanceKey
from imbue.mngr.primitives import ErrorBehavior
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.cel_utils import apply_cel_filters_to_context
from imbue.mngr.utils.cel_utils import compile_cel_filters
from imbue.mngr.utils.parent_process import start_parent_death_watcher
from imbue.mngr.utils.thread_cleanup import start_mngr_thread
from imbue.mngr_forward.abandoned_streams import AbandonedHttp2StreamResetter
from imbue.mngr_forward.auth import FileAuthStore
from imbue.mngr_forward.data_types import ForwardAgentSnapshot
from imbue.mngr_forward.data_types import ForwardListSnapshot
from imbue.mngr_forward.data_types import ForwardPortStrategy
from imbue.mngr_forward.data_types import ForwardServiceStrategy
from imbue.mngr_forward.embedding import EmbedderOrigin
from imbue.mngr_forward.envelope import EnvelopeWriter
from imbue.mngr_forward.errors import ForwardManualConfigError
from imbue.mngr_forward.errors import ForwardSubprocessError
from imbue.mngr_forward.errors import ForwardTrustError
from imbue.mngr_forward.primitives import ForwardPort
from imbue.mngr_forward.primitives import OneTimeCode
from imbue.mngr_forward.primitives import ReverseTunnelSpec
from imbue.mngr_forward.primitives import forward_plugin_state_dir
from imbue.mngr_forward.request_headers import RequestHeadersFileReader
from imbue.mngr_forward.resolver import ForwardResolver
from imbue.mngr_forward.reverse_handler import ReverseTunnelHandler
from imbue.mngr_forward.server import ForwardRepeatRateLimiter
from imbue.mngr_forward.server import create_forward_app
from imbue.mngr_forward.service_map_cache import ServiceMapCache
from imbue.mngr_forward.snapshot import mngr_list_snapshot
from imbue.mngr_forward.ssh_tunnel import SSHTunnelManager
from imbue.mngr_forward.stream_manager import ForwardStreamManager
from imbue.mngr_forward.tls import InMemoryTLSConfig
from imbue.mngr_forward.tls import LocalCertificateAuthority
from imbue.mngr_forward.tls import build_server_ssl_context
from imbue.mngr_forward.tls import generate_server_credentials
from imbue.mngr_forward.tls import load_or_create_local_ca
from imbue.mngr_forward.tls import local_ca_cert_path
from imbue.mngr_forward.tls import local_ca_dir
from imbue.mngr_forward.trust import install_ca_into_trust_stores

_DEFAULT_HOST: Final[str] = "127.0.0.1"
_DEFAULT_PORT: Final[int] = 8421
_OTP_LENGTH: Final[int] = 32
_SERVICE_MAP_CACHE_FILENAME: Final[str] = "service_map.json"


class ForwardCliOptions(CommonCliOptions):
    """Options for ``mngr forward``. Backed by the click flags below."""

    host: str = _DEFAULT_HOST
    port: int | None = None
    service: str | None = None
    forward_port: int | None = None
    reverse: tuple[str, ...] = ()
    no_observe: bool = False
    observe_via_file: bool = False
    on_error: str = "abort"
    agent_include: tuple[str, ...] = ()
    agent_exclude: tuple[str, ...] = ()
    event_include: tuple[str, ...] = ()
    event_exclude: tuple[str, ...] = ()
    preauth_cookie: str | None = None
    open_browser: bool = False
    allow_host_loopback: bool = False
    use_http2: bool = False
    browser_bridge_token: str | None = None
    embedder_origin: tuple[str, ...] = ()
    isolate_default_service_origin: bool = False
    trust_ca: bool = False
    request_headers_file: str | None = None


def _parse_reverse_specs(raw: tuple[str, ...]) -> tuple[ReverseTunnelSpec, ...]:
    parsed: list[ReverseTunnelSpec] = []
    for entry in raw:
        if ":" not in entry:
            raise click.UsageError(f"--reverse expects REMOTE:LOCAL, got {entry!r}")
        remote_str, _, local_str = entry.partition(":")
        try:
            remote = int(remote_str)
            local = int(local_str)
        except ValueError as e:
            raise click.UsageError(f"--reverse {entry!r} contains non-integer ports") from e
        if remote < 0:
            raise click.UsageError(f"--reverse remote port must be >= 0, got {remote}")
        if local <= 0:
            raise click.UsageError(f"--reverse local port must be > 0, got {local}")
        parsed.append(
            ReverseTunnelSpec(
                remote_port=NonNegativeInt(remote),
                local_port=PositiveInt(local),
            )
        )
    return tuple(parsed)


def _bind_listen_socket(host: str, requested_port: int | None) -> socket.socket:
    """Bind the TCP socket the forward server will listen on.

    ``requested_port`` semantics:

    - ``None`` (``--port`` not supplied): bind ``_DEFAULT_PORT``; if it is
      already in use, fall back to an OS-assigned ephemeral port.
    - an explicit value: bind exactly that port. If it is unavailable a
      ``click.ClickException`` is raised -- a caller that picked a specific
      port did so deliberately, so silently moving would hide a real conflict.

    The returned socket is bound but not listening; hypercorn calls
    ``listen()`` on it via ``asyncio.start_server`` after the fd handoff.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family=family)
    # Close the socket if anything below fails (the caller only ever gets a
    # socket back on the success path); ``finally`` covers every exit,
    # including KeyboardInterrupt, without catching and re-raising.
    is_bound = False
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if requested_port is None:
            try:
                sock.bind((host, _DEFAULT_PORT))
            except OSError as e:
                logger.warning(
                    "Default forward port {} is unavailable ({}); requesting an OS-assigned port instead.",
                    _DEFAULT_PORT,
                    e,
                )
                sock.bind((host, 0))
        else:
            try:
                sock.bind((host, requested_port))
            except OSError as e:
                raise click.ClickException(f"Could not bind requested port {requested_port} on {host}: {e}") from e
        sock.set_inheritable(True)
        is_bound = True
        return sock
    finally:
        if not is_bound:
            sock.close()


@click.command(name="forward")
@click.option("--host", default=_DEFAULT_HOST, show_default=True, help="Bind host")
@click.option(
    "--port",
    type=int,
    default=None,
    help=(
        f"Bind port. When omitted, the server tries {_DEFAULT_PORT} and falls back to an "
        "OS-assigned port if it is already in use. When supplied explicitly, the server "
        "binds exactly that port and fails if it is unavailable."
    ),
)
@click.option("--service", default=None, help="Service name to forward (e.g. 'system_interface')")
@click.option(
    "--forward-port",
    "forward_port",
    type=int,
    default=None,
    help="Forward to a fixed remote port on the agent's host (manual mode). Mutually exclusive with --service.",
)
@click.option(
    "--reverse",
    multiple=True,
    help="Reverse tunnel pair REMOTE:LOCAL. Repeatable. REMOTE may be 0 (sshd-assigned).",
)
@click.option(
    "--no-observe",
    is_flag=True,
    default=False,
    help="Do not spawn `mngr observe` / `mngr event`; take a single `mngr list` snapshot instead. Requires --forward-port.",
)
@click.option(
    "--observe-via-file",
    is_flag=True,
    default=False,
    help="Do not spawn `mngr observe`; instead tail the shared discovery events file written by another "
    "`mngr observe --discovery-only` (e.g. the one `mngr latchkey forward` runs). Per-agent `mngr event` "
    "streams are still spawned. Mutually exclusive with --no-observe.",
)
@click.option(
    "--on-error",
    type=click.Choice(["abort", "continue"], case_sensitive=False),
    default="abort",
    help="What to do when a provider errors during the `--no-observe` `mngr list` snapshot (both the "
    "startup snapshot and SIGHUP re-snapshots): abort (fail fast, the default) or continue (tolerate "
    "unauthenticated/unreachable providers and forward the agents the healthy providers reported). Has "
    "no effect in the observe / --observe-via-file modes, which always tolerate provider errors.",
)
@click.option(
    "--agent-include",
    multiple=True,
    help="CEL expression to include agents (repeatable). Default: include every discovered agent.",
)
@click.option(
    "--agent-exclude",
    multiple=True,
    help="CEL expression to exclude agents (repeatable).",
)
@click.option(
    "--event-include",
    multiple=True,
    help="CEL expression to include `mngr event` source streams (repeatable).",
)
@click.option(
    "--event-exclude",
    multiple=True,
    help="CEL expression to exclude `mngr event` source streams (repeatable).",
)
@click.option(
    "--preauth-cookie",
    default=None,
    envvar="MNGR_FORWARD_PREAUTH_COOKIE",
    help="Pre-shared cookie value accepted in lieu of an OTP-issued cookie.",
)
@click.option(
    "--open-browser/--no-open-browser",
    default=False,
    show_default=True,
    help="Open the printed login URL in the system browser.",
)
@click.option(
    "--allow-host-loopback",
    is_flag=True,
    default=False,
    help=(
        "Permit dialing host loopback (localhost / 127.0.0.0/8 / ::1) when an agent's registered URL "
        "is loopback and no SSH tunnel exists. Off by default: any agent whose SSH info hasn't been "
        "published returns a 502 instead of silently serving whatever else is bound to that port on "
        "the host. Pass this flag only for setups that intentionally run agents directly on the host."
    ),
)
@click.option(
    "--use-http2",
    is_flag=True,
    default=False,
    help=(
        "Terminate TLS and negotiate HTTP/2 (via ALPN) instead of serving plain HTTP/1.1. "
        "Removes Chromium's ~6-connection-per-origin ceiling for the workspace UI. Server leaf "
        "certs are minted per startup from a persistent local CA under the plugin state dir; "
        "trust the CA once via --trust-ca to browse without cert warnings (the Imbue Studio desktop "
        "app trusts programmatically and needs no install)."
    ),
)
@click.option(
    "--browser-bridge-token",
    default=None,
    envvar="MNGR_FORWARD_BROWSER_BRIDGE_TOKEN",
    help=(
        "Opaque spawn-time secret enabling the /_bridge route: a host application 302s an "
        "already-authenticated browser to /_bridge?token=...&next=... to obtain the bare-origin "
        "session cookie without consuming an OTP."
    ),
)
@click.option(
    "--embedder-origin",
    multiple=True,
    help=(
        "Origin (scheme://host[:port]) allowed to embed workspace content in an iframe. "
        "Repeatable. Without it, the appended frame-ancestors policy denies all external "
        "embedding ('self' + the workspace's own origin family only)."
    ),
)
@click.option(
    "--isolate-default-service-origin",
    is_flag=True,
    default=False,
    help=(
        "Send 'Origin-Agent-Cluster: ?1' on every response from the origins the --service backend is "
        "served on (the bare agent origin and the service's own label), the pages the proxy answers "
        "itself included. A browser that honors it keeps that service's pages in a process of their "
        "own, apart from the agent's other service origins they frame. Requires --service."
    ),
)
@click.option(
    "--request-headers-file",
    default=None,
    help=(
        "Path to a JSON file of headers to stamp onto every forwarded request and WebSocket "
        "handshake: an object mapping agent ids (agent-<hex>) to {header name: value} objects, "
        "with the key '*' holding the headers for every agent not listed. Every header the file "
        "names anywhere is first deleted from the inbound request, so a page cannot forge one. "
        "Re-read whenever the file changes; without the flag nothing is stripped or stamped."
    ),
)
@click.option(
    "--trust-ca",
    is_flag=True,
    default=False,
    help=(
        "Install the plugin's persistent local CA into this platform's trust stores (macOS login "
        "keychain / Linux per-user NSS) so plain browsers accept the proxy's TLS, then exit. "
        "One-time, user-consented; intended for the local browser testing/dev surface."
    ),
)
@add_common_options
@click.pass_context
def forward(ctx: click.Context, **kwargs: Any) -> None:
    """Forward web traffic to workspaces via [<service>.]<host-id>.localhost origins [experimental]."""
    mngr_ctx, _output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="forward",
        command_class=ForwardCliOptions,
        is_format_template_supported=False,
    )

    if opts.trust_ca:
        # A standalone maintenance action: ensure the CA exists and install it
        # into the platform trust stores, then exit (no server is started, so
        # the --service/--forward-port requirement does not apply).
        mngr_host_dir = _resolve_mngr_host_dir(mngr_ctx)
        load_or_create_local_ca(local_ca_dir(mngr_host_dir))
        try:
            install_ca_into_trust_stores(mngr_ctx.concurrency_group, local_ca_cert_path(mngr_host_dir))
        except ForwardTrustError as e:
            raise click.ClickException(str(e)) from e
        logger.info("Local CA trusted. Browsers now accept `mngr forward --use-http2` origins.")
        return

    _validate_options(opts)

    start_parent_death_watcher(mngr_ctx.concurrency_group)

    # Bind the listen socket up front so the rest of startup (login URL,
    # app construction, the `listening` envelope) all uses the port the
    # server actually bound -- which may differ from `--port` when the
    # default was unavailable. Binding here also fails fast when an
    # explicitly-requested port is already in use.
    listen_socket = _bind_listen_socket(host=opts.host, requested_port=opts.port)
    listen_port = ForwardPort(listen_socket.getsockname()[1])

    envelope_writer = EnvelopeWriter()

    mngr_host_dir = _resolve_mngr_host_dir(mngr_ctx)
    plugin_state_dir = forward_plugin_state_dir(mngr_host_dir)
    service_map_cache = ServiceMapCache(cache_path=plugin_state_dir / _SERVICE_MAP_CACHE_FILENAME)

    strategy = _build_strategy(opts)
    resolver = ForwardResolver(
        strategy=strategy,
        service_map_cache=service_map_cache,
    )
    tunnel_manager = SSHTunnelManager()

    reverse_specs = _parse_reverse_specs(opts.reverse)
    reverse_handler = ReverseTunnelHandler(
        tunnel_manager=tunnel_manager,
        envelope_writer=envelope_writer,
        specs=reverse_specs,
    )

    if opts.no_observe:
        kept = _seed_resolver_from_snapshot(
            resolver=resolver,
            reverse_handler=reverse_handler,
            opts=opts,
            require_non_empty=True,
        )
        del kept  # used internally by the helper
        stream_manager: ForwardStreamManager | None = None
    else:
        # Seed the resolver's service + origin-label maps from the previous
        # run's cache so a restored window (shell AND app origins) resolves as
        # soon as discovery supplies membership + SSH info, instead of waiting
        # on the slow per-agent event stream. The live stream still runs and
        # overwrites the seed as it delivers; an empty/absent cache is a no-op.
        resolver.seed_services(service_map_cache.load())
        discovery_events_path = get_discovery_events_path(mngr_ctx.config) if opts.observe_via_file else None
        stream_manager = ForwardStreamManager(
            resolver=resolver,
            envelope_writer=envelope_writer,
            agent_include=tuple(opts.agent_include),
            agent_exclude=tuple(opts.agent_exclude),
            event_include=tuple(opts.event_include),
            event_exclude=tuple(opts.event_exclude),
            discovery_events_path=discovery_events_path,
        )
        if reverse_specs:
            stream_manager.add_on_agent_discovered_callback(reverse_handler)
        stream_manager.start()

    if reverse_specs:
        tunnel_manager.start_reverse_tunnel_health_check()

    auth_store = FileAuthStore(data_directory=plugin_state_dir)

    one_time_code = OneTimeCode(secrets.token_urlsafe(_OTP_LENGTH))
    auth_store.add_one_time_code(code=one_time_code)
    login_host = "localhost" if opts.host in {"127.0.0.1", "0.0.0.0", "::1", "::"} else opts.host
    scheme = "https" if opts.use_http2 else "http"
    login_url = f"{scheme}://{login_host}:{listen_port}/login?one_time_code={one_time_code}"

    logger.info("Login URL (one-time use): {}", login_url)
    envelope_writer.emit_login_url(login_url)

    if opts.open_browser:
        threading.Thread(
            target=_sleep_then_open_browser,
            args=(login_url,),
            daemon=True,
            name="open-browser",
        ).start()

    _install_sighup_handler(stream_manager, opts, resolver, reverse_handler, mngr_ctx.concurrency_group)

    def _on_listening() -> None:
        envelope_writer.emit_listening(host=opts.host, port=listen_port)

    try:
        embedder_origins = tuple(EmbedderOrigin(origin) for origin in opts.embedder_origin)
    except ValueError as e:
        raise click.UsageError(str(e)) from e

    app = create_forward_app(
        auth_store=auth_store,
        resolver=resolver,
        tunnel_manager=tunnel_manager,
        envelope_writer=envelope_writer,
        listen_host=opts.host,
        listen_port=listen_port,
        preauth_cookie_value=opts.preauth_cookie,
        on_listening=_on_listening,
        allow_host_loopback=opts.allow_host_loopback,
        use_http2=opts.use_http2,
        browser_bridge_token=opts.browser_bridge_token,
        embedder_origins=embedder_origins,
        is_default_service_origin_isolated=opts.isolate_default_service_origin,
        request_headers_reader=(
            RequestHeadersFileReader(path=Path(opts.request_headers_file)) if opts.request_headers_file else None
        ),
        stream_manager=stream_manager,
    )

    ca = load_or_create_local_ca(local_ca_dir(mngr_host_dir)) if opts.use_http2 else None
    shutdown_signal_listener = ShutdownSignalListener()
    try:
        try:
            _serve_forward_app(app, listen_socket, ca=ca, shutdown_signal_listener=shutdown_signal_listener)
        finally:
            listen_socket.close()
            if stream_manager is not None:
                stream_manager.stop()
            tunnel_manager.cleanup()
            envelope_writer.close()
    finally:
        # Inside a `finally`, `sys.exception()` is the exception propagating
        # out of the block (None when it completed), so this names the exit
        # path without catching anything.
        _log_forward_exit_reason(shutdown_signal_listener.get_received_signal_name(), sys.exception())


@pure
def _exit_status_for_escaping_exception(error: BaseException | None) -> int:
    """The exit status the process ends with when ``error`` escapes the command (None: the command returned).

    Mirrors click's standalone handling: its own exceptions carry their exit
    code, ``Abort`` (Ctrl-C) exits 1, and anything else escapes the interpreter
    as an uncaught exception, which exits 1.
    """
    match error:
        case None:
            return 0
        case SystemExit(code=int() as code):
            return code
        case SystemExit(code=None):
            return 0
        case click.exceptions.Exit() | click.ClickException():
            return error.exit_code
        case _:
            return 1


def _log_forward_exit_reason(received_signal_name: str | None, error: BaseException | None) -> None:
    """Say on stderr why the forward is exiting, so the consumer that relays it can name the exit path.

    Logged above the default console level: the consumer's exit report quotes the last
    stderr lines, and this is the one that tells a signal-driven graceful stop
    from a crash, and which status the process is about to exit with.
    """
    exit_status = _exit_status_for_escaping_exception(error)
    if error is None:
        logger.info(
            "mngr forward exiting: serve loop returned; shutdown_signal={} exit_status={}",
            received_signal_name,
            exit_status,
        )
        return
    logger.warning(
        "mngr forward exiting: {} escaped the serve loop or its cleanup{}; shutdown_signal={} exit_status={}",
        type(error).__name__,
        _format_raising_frame(error),
        received_signal_name,
        exit_status,
    )


# hypercorn has no "off" value for its per-connection request cap (it compares the
# request count against this number, so 0 would close every connection after its
# first request); the largest int is the way to never reach it.
_UNLIMITED_KEEP_ALIVE_REQUESTS: Final[int] = sys.maxsize


def _build_hypercorn_config(listen_socket: socket.socket, ca: LocalCertificateAuthority | None) -> Config:
    """Build the hypercorn ``Config`` for serving over the already-bound socket.

    When ``ca`` is provided (the ``--use-http2`` path) the config carries an
    in-memory TLS context serving a fresh CA-signed leaf (HTTP/2 negotiated via
    ALPN); otherwise it is plain HTTP/1.1, matching the previous uvicorn
    behaviour. The bound-but-not-listening socket is handed off by file
    descriptor (``fd://``): hypercorn's ``asyncio.start_server`` performs the
    ``listen()``, so there is no window where a different server could claim
    the port. hypercorn closes the fd it wraps on shutdown, so we hand it a
    ``os.dup`` of the socket's fd and let the caller's ``finally`` close the
    original -- avoiding a double close.
    """
    config: Config
    if ca is not None:
        try:
            chain_pem, server_key_pem = generate_server_credentials(ca)
            ssl_context = build_server_ssl_context(chain_pem, server_key_pem, ca)
        except (ValueError, ssl.SSLError, OSError) as e:
            # Names TLS/HTTP-2 setup as the failing step, which the escaping exception alone does not.
            logger.error("mngr forward TLS/HTTP-2 setup failed (cert generation or SSL context): {}", e)
            raise
        config = InMemoryTLSConfig(ssl_context)
    else:
        config = Config()

    dup_fd = os.dup(listen_socket.fileno())
    config.bind = [f"fd://{dup_fd}"]
    # Match the previous uvicorn settings: 1s graceful drain and warning-level
    # logging (so hypercorn's per-connection "Running on ..." info line is
    # suppressed).
    config.graceful_timeout = 1.0
    config.loglevel = "WARNING"
    # hypercorn's default per-connection request cap (1000) ends an HTTP/2
    # connection with a GOAWAY, which silently strands the server-sent-event
    # streams still open on the one connection a browser multiplexes an origin
    # over. Nothing here needs connections recycled, so the cap is lifted.
    config.keep_alive_max_requests = _UNLIMITED_KEEP_ALIVE_REQUESTS
    return config


# How long a TLS teardown may wait for the peer's close_notify reply before
# the connection is force-closed. asyncio's default (30s) keeps every
# abandoned connection's task alive for the full wait; a loopback peer that
# has not answered within a few seconds is gone.
_SSL_SHUTDOWN_TIMEOUT_SECONDS: Final[float] = 5.0

# The exact message asyncio's sslproto puts on the TimeoutError it raises when
# the close_notify reply never arrives (stable since Python 3.11).
_SSL_SHUTDOWN_TIMED_OUT_MESSAGE: Final[str] = "SSL shutdown timed out"


class _BoundedSSLShutdownEventLoop(asyncio.SelectorEventLoop):
    """Event loop that bounds server-side TLS shutdown waits to a few seconds.

    hypercorn's ``asyncio.start_server`` call does not expose asyncio's
    ``ssl_shutdown_timeout`` option, so the only seam for shortening the 30s
    default is the loop's SSL transport factory. ``_make_ssl_transport`` is
    private CPython API: the override therefore only rewrites the stdlib's
    "use the default" sentinel (``None``) when that keyword is actually
    present, so a future signature change degrades to the stdlib default
    instead of breaking connection accepts.
    """

    ssl_shutdown_timeout_seconds: float = _SSL_SHUTDOWN_TIMEOUT_SECONDS

    def _make_ssl_transport(self, *args: Any, **kwargs: Any) -> Any:
        if "ssl_shutdown_timeout" in kwargs and kwargs["ssl_shutdown_timeout"] is None:
            kwargs["ssl_shutdown_timeout"] = self.ssl_shutdown_timeout_seconds
        return super()._make_ssl_transport(*args, **kwargs)  # ty: ignore[missing-attribute]


@pure
def _is_benign_tls_teardown_error(exception: BaseException | None) -> bool:
    """True for per-connection TLS noise that should not reach the log as an error.

    Covers ``ssl.SSLError`` (handshake failures -- hypercorn's own runner drops
    these, and we replace its exception handler by running the loop ourselves)
    and the ``TimeoutError`` asyncio raises when a peer abandons a connection
    without answering ``close_notify``. hypercorn's ``TCPServer._close``
    catches the other already-gone connection errors but not that
    ``TimeoutError``, so it would otherwise escape ``client_connected_cb`` and
    be logged as an alarming unhandled-exception traceback.
    """
    is_handshake_failure = isinstance(exception, ssl.SSLError)
    is_abandoned_shutdown = isinstance(exception, TimeoutError) and _SSL_SHUTDOWN_TIMED_OUT_MESSAGE in str(exception)
    return is_handshake_failure or is_abandoned_shutdown


# The headline asyncio puts on a context that carries none of its own.
_DEFAULT_LOOP_EXCEPTION_HEADLINE: Final[str] = "Unhandled exception in event loop"
# Context keys holding a list of frames rather than an object: their repr says
# nothing, so they are rendered as the frames they are.
_LOOP_EXCEPTION_FRAME_LIST_KEYS: Final[tuple[str, ...]] = ("source_traceback", "handle_traceback")
# Rendered on the summary line rather than in the context block, so they are
# not also repeated under it.
_LOOP_EXCEPTION_SUMMARY_KEYS: Final[tuple[str, ...]] = ("message", "exception")


@pure
def _format_raising_frame(exception: BaseException) -> str:
    """Name where ``exception`` was raised, as the one frame worth carrying on a single-line summary.

    The whole traceback follows at debug, but that is below the console level a
    forward runs at by default, so this line is all a consumer reading the
    plugin's stderr gets to place the failure with.
    """
    frames = traceback.extract_tb(exception.__traceback__)
    if not frames:
        return ""
    raising_frame = frames[-1]
    return f" at {raising_frame.filename}:{raising_frame.lineno} in {raising_frame.name}"


@pure
def _format_loop_exception_summary(context: dict[str, Any]) -> str:
    """Render a loop-exception context as the one line that says which failure this was."""
    headline = str(context.get("message") or _DEFAULT_LOOP_EXCEPTION_HEADLINE)
    exception = context.get("exception")
    if not isinstance(exception, BaseException):
        return headline
    # A repr escapes the newlines of a multi-line exception message; str would
    # not, and this line's whole point is to be one line.
    return f"{headline}: {exception!r}{_format_raising_frame(exception)}"


@pure
def _format_loop_exception_context(context: dict[str, Any]) -> str:
    """Render the objects asyncio prints under the headline (the transport, the future, ...) for the debug detail."""
    lines: list[str] = []
    for key in sorted(context):
        if key in _LOOP_EXCEPTION_SUMMARY_KEYS:
            continue
        value = context[key]
        if key in _LOOP_EXCEPTION_FRAME_LIST_KEYS:
            lines.append(f"{key}:\n{''.join(traceback.format_list(value)).rstrip()}")
        else:
            lines.append(f"{key}: {value!r}")
    return "\n".join(lines)


@pure
def _loop_exception_rate_limit_key(context: dict[str, Any]) -> str:
    """Key one loop exception by the failure it is, so a storm of the same failure rations as one report.

    Where it was raised is part of which failure it is: almost everything the
    loop is handed arrives under one of a handful of fixed headlines, so two
    unrelated bugs of the same exception class would otherwise share a key --
    and a report that shares a key is written nowhere at all, then counted as a
    repeat of the other. A storm still collapses, since it raises from one site.
    The exception's message stays out: it interpolates per-task data, which
    would give every task in a storm a line of its own.
    """
    headline = str(context.get("message") or _DEFAULT_LOOP_EXCEPTION_HEADLINE)
    exception = context.get("exception")
    if not isinstance(exception, BaseException):
        return f"{headline}|no-exception"
    return f"{headline}|{type(exception).__name__}{_format_raising_frame(exception)}"


class ServeLoopExceptionReporter(MutableModel):
    """Reports what asyncio hands the serve loop as one log line per failure, rationed per repeat.

    asyncio's own handler writes the headline, every context object's repr and
    the traceback to the ``asyncio`` stdlib logger, which nothing here
    configures: the report goes to stderr through logging's last-resort
    handler, so it never reaches loguru, is absent from the process's
    structured log, and costs dozens of lines apiece -- a proxy pool timing out
    on a backlog after a network outage wrote 1640 unretrieved-task reports in
    ninety seconds, which was 94% of a log rotation for the consumer relaying
    that stderr.

    Each report instead becomes one error line naming the failure and where it
    was raised, at most one per failure per interval with the suppressed count
    carried on the one that is due, and the context objects and full traceback
    follow at debug -- kept by the structured log, and below the console level a
    forward runs at by default, so the stderr a consumer reads stays one line
    per failure. Benign TLS teardown noise is dropped outright, as hypercorn's
    own runner drops it.
    """

    limiter: ForwardRepeatRateLimiter = Field(
        default_factory=ForwardRepeatRateLimiter,
        description="Rations repeats of one failure, so a storm costs a line an interval rather than a line per task",
    )

    def handle(self, loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        """Take one loop exception, in the shape ``loop.set_exception_handler`` calls a handler with."""
        exception = context.get("exception")
        if _is_benign_tls_teardown_error(exception):
            logger.debug("Dropped benign TLS teardown error from an abandoned connection: {!r}", exception)
            return
        suppressed_count = self.limiter.suppressed_repeats_if_due(_loop_exception_rate_limit_key(context))
        if suppressed_count is None:
            return
        summary = _format_loop_exception_summary(context)
        if suppressed_count > 0:
            logger.error("{} ({} identical report(s) suppressed since the last one)", summary, suppressed_count)
        else:
            logger.error("{}", summary)
        logger.opt(exception=exception if isinstance(exception, BaseException) else None).debug(
            "Serve loop exception detail: {}\n{}", summary, _format_loop_exception_context(context)
        )


class ShutdownSignalListener(MutableModel):
    """Stands in for hypercorn's own SIGINT/SIGTERM handlers, remembering which signal stopped the server.

    hypercorn installs equivalent handlers when given no shutdown trigger, but
    keeps no record of which signal fired, so a graceful stop and a crash look
    the same from outside. These are installed on the serve loop before it
    runs -- no later than hypercorn would install its own, at the start of
    serving -- so a signal during startup still ends in the same graceful
    shutdown.
    """

    # Written by the loop's signal callback, read after the loop has stopped.
    _received_signal_name: str | None = PrivateAttr(default=None)
    _signal_event: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)

    def install(self, loop: asyncio.AbstractEventLoop) -> None:
        """Register the handlers on ``loop``; must be called on the main thread."""
        for signal_number in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signal_number, self.handle_signal, signal_number)

    def handle_signal(self, signal_number: signal.Signals) -> None:
        """Record the first shutdown signal and release ``wait``."""
        if self._received_signal_name is None:
            self._received_signal_name = signal_number.name
        self._signal_event.set()

    def wait(self) -> Awaitable[bool]:
        """The hypercorn shutdown trigger: an awaitable that completes once a shutdown signal has arrived."""
        return self._signal_event.wait()

    def get_received_signal_name(self) -> str | None:
        """The name of the first shutdown signal received, or None if none was."""
        return self._received_signal_name


def _run_serve_loop(
    app: Any,
    config: Config,
    loop_factory: Callable[[], asyncio.AbstractEventLoop],
    shutdown_trigger: Callable[..., Awaitable[Any]] | ShutdownSignalListener,
) -> None:
    """Run hypercorn on a loop from ``loop_factory``, reporting what the loop raises one line at a time.

    The app is served behind :class:`AbandonedHttp2StreamResetter`, so a
    response the app leaves unfinished fails visibly over HTTP/2 too.

    A ``ShutdownSignalListener`` has its SIGINT/SIGTERM handlers installed on
    the loop before serving (which requires running on the main thread); tests
    pass a plain trigger instead so they can stop the server from another
    thread.
    """
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        loop = runner.get_loop()
        loop.set_exception_handler(ServeLoopExceptionReporter().handle)
        if isinstance(shutdown_trigger, ShutdownSignalListener):
            shutdown_trigger.install(loop)
            shutdown_trigger = shutdown_trigger.wait
        runner.run(hypercorn_serve(AbandonedHttp2StreamResetter(app=app), config, shutdown_trigger=shutdown_trigger))


def _serve_forward_app(
    app: Any,
    listen_socket: socket.socket,
    ca: LocalCertificateAuthority | None,
    shutdown_signal_listener: ShutdownSignalListener,
) -> None:
    """Serve the forward app over the already-bound ``listen_socket`` via hypercorn.

    ``shutdown_signal_listener`` handles SIGINT/SIGTERM as a graceful stop --
    the behaviour a consumer that stops it with SIGTERM relies on -- and records which signal
    it was. Must run on the main thread so the loop can install those signal
    handlers.

    The loop carries two TLS teardown adjustments hypercorn does not expose
    (both matter only with ``--use-http2``): the SSL shutdown wait is bounded to
    seconds instead of asyncio's 30s default, and the benign teardown errors of
    abandoned connections are dropped rather than logged as unhandled-exception
    tracebacks.
    """
    config = _build_hypercorn_config(listen_socket, ca)
    _run_serve_loop(app, config, loop_factory=_BoundedSSLShutdownEventLoop, shutdown_trigger=shutdown_signal_listener)


def _validate_options(opts: ForwardCliOptions) -> None:
    if opts.service is None and opts.forward_port is None:
        raise click.UsageError("Exactly one of --service NAME or --forward-port REMOTE_PORT is required.")
    if opts.service is not None and opts.forward_port is not None:
        raise click.UsageError("--service and --forward-port are mutually exclusive.")
    if opts.no_observe and opts.service is not None:
        # Spec calls this a "CLI usage error" — use click.UsageError for
        # consistency with the other mutex checks above.
        raise click.UsageError(
            "--no-observe is only valid with --forward-port REMOTE_PORT (service URLs are not in `mngr list` output)."
        )
    if opts.isolate_default_service_origin and opts.service is None:
        raise click.UsageError("--isolate-default-service-origin requires --service NAME.")
    if opts.no_observe and opts.observe_via_file:
        raise click.UsageError(
            "--no-observe and --observe-via-file are mutually exclusive: one takes a single `mngr list` "
            "snapshot, the other tails a live discovery events file."
        )


def _build_strategy(opts: ForwardCliOptions) -> ForwardServiceStrategy | ForwardPortStrategy:
    if opts.service is not None:
        return ForwardServiceStrategy(service_name=opts.service)
    assert opts.forward_port is not None  # validated above
    return ForwardPortStrategy(remote_port=PositiveInt(opts.forward_port))


def _filter_snapshot(
    snapshot: ForwardListSnapshot,
    include: tuple[str, ...],
    exclude: tuple[str, ...],
) -> ForwardListSnapshot:
    """Apply CEL include/exclude filters to a `mngr list` snapshot.

    The CEL context shape matches ``ForwardStreamManager._agent_passes_filter``
    so the same ``--agent-include`` / ``--agent-exclude`` expressions evaluate
    identically in both observe and ``--no-observe`` modes.
    """
    if not include and not exclude:
        return snapshot
    compiled_includes, compiled_excludes = compile_cel_filters(list(include), list(exclude))
    kept = []
    for entry in snapshot.agents:
        context = {
            "agent": {
                "id": str(entry.agent_id),
                "name": entry.agent_name,
                "host_id": entry.host_id,
                "provider_name": entry.provider_name,
                "labels": dict(entry.labels),
            }
        }
        if apply_cel_filters_to_context(
            context=context,
            include_filters=compiled_includes,
            exclude_filters=compiled_excludes,
            error_context_description=f"agent {entry.agent_id}",
        ):
            kept.append(entry)
    return ForwardListSnapshot(agents=tuple(kept))


def _resolve_mngr_host_dir(mngr_ctx: MngrContext) -> Path:
    """Resolve the mngr host dir from the CLI context.

    ``MngrContext.config.default_host_dir`` is always populated by
    ``setup_command_context``; we just expand ``~`` if present.
    """
    return mngr_ctx.config.default_host_dir.expanduser()


def _seed_resolver_from_snapshot(
    resolver: ForwardResolver,
    reverse_handler: ReverseTunnelHandler,
    opts: "ForwardCliOptions",
    require_non_empty: bool,
) -> ForwardListSnapshot:
    """Run ``mngr list`` once and seed the resolver + reverse handler.

    Used both at startup (``require_non_empty=True``: raises
    ``ForwardManualConfigError`` if the post-filter snapshot is empty) and
    on ``SIGHUP`` (``require_non_empty=False``: keeps the previous set on an
    empty snapshot, treating it as a transient).
    """
    snapshot = mngr_list_snapshot(error_behavior=ErrorBehavior(opts.on_error.upper()))
    kept = _filter_snapshot(snapshot, opts.agent_include, opts.agent_exclude)
    if not kept.agents:
        if require_non_empty:
            raise ForwardManualConfigError(
                "`mngr list` returned no matching agents in --no-observe mode; nothing to forward."
            )
        logger.warning("SIGHUP re-snapshot returned no agents; keeping previous set rather than emptying.")
        return kept
    # Instance keys need the host coordinate; an entry without one could never
    # be routed (routing is by host origin), so it is skipped with a warning.
    entries_with_host: list[ForwardAgentSnapshot] = []
    for entry in kept.agents:
        if entry.host_id:
            entries_with_host.append(entry)
        else:
            logger.warning("Skipping snapshot agent {} with no host id; it cannot be routed", entry.agent_id)
    instance_keys = tuple(AgentInstanceKey.build(entry.agent_id, HostId(entry.host_id)) for entry in entries_with_host)
    resolver.update_known_agents(instance_keys)
    # One ``mngr list`` covers every provider.
    resolver.set_discovery_complete(True)
    for entry, instance_key in zip(entries_with_host, instance_keys, strict=True):
        if entry.ssh_info is not None:
            resolver.update_ssh_info(instance_key, entry.ssh_info)
    reverse_handler.setup_for_snapshot(
        tuple((entry.agent_id, entry.ssh_info) for entry in kept.agents if entry.ssh_info is not None)
    )
    return kept


def _install_sighup_handler(
    stream_manager: ForwardStreamManager | None,
    opts: ForwardCliOptions,
    resolver: ForwardResolver,
    reverse_handler: ReverseTunnelHandler,
    concurrency_group: ConcurrencyGroup,
) -> None:
    """Install a SIGHUP handler that bounces observe (or re-snapshots in --no-observe mode).

    The signal handler itself just sets a threading.Event; a watcher thread
    consumes it and dispatches off the signal-handling thread (paramiko /
    FastAPI state are not re-entrant safe).
    """
    bounce_event = threading.Event()

    def _on_sighup(signum: int, frame: object) -> None:
        del signum, frame
        bounce_event.set()

    try:
        signal.signal(signal.SIGHUP, _on_sighup)
    except (ValueError, OSError) as e:
        logger.debug("Could not install SIGHUP handler: {}", e)
        return

    def _dispatch() -> None:
        if stream_manager is not None:
            stream_manager.bounce_observe()
        else:
            _resnapshot_no_observe(resolver, reverse_handler, opts)

    start_mngr_thread(
        concurrency_group=concurrency_group,
        target=_watch_for_sighup_bounces,
        args=(bounce_event, _dispatch, concurrency_group),
        daemon=True,
        name="mngr-forward-sighup-watcher",
        is_checked=False,
    )


_SIGHUP_WATCHER_POLL_SECONDS: Final[float] = 0.5


def _watch_for_sighup_bounces(
    bounce_event: threading.Event,
    dispatch: Callable[[], None],
    concurrency_group: ConcurrencyGroup,
) -> None:
    """Run ``dispatch`` for each SIGHUP that sets ``bounce_event``, until ``concurrency_group`` stops being active.

    The group joins this thread when it exits (when ``forward()`` returns after
    a graceful SIGTERM/SIGINT stop) and fails if the thread is still alive after
    its exit timeout, so the wait is bounded and the loop ends once the group
    has begun exiting.
    """
    while concurrency_group.state == ConcurrencyGroupState.ACTIVE:
        if not bounce_event.wait(timeout=_SIGHUP_WATCHER_POLL_SECONDS):
            continue
        bounce_event.clear()
        try:
            dispatch()
        except (OSError, RuntimeError) as e:
            logger.warning("SIGHUP dispatch failed: {}", e)


def _resnapshot_no_observe(
    resolver: ForwardResolver,
    reverse_handler: ReverseTunnelHandler,
    opts: ForwardCliOptions,
) -> None:
    """Re-run `mngr list` snapshot in --no-observe mode after SIGHUP.

    Delegates to ``_seed_resolver_from_snapshot`` with
    ``require_non_empty=False`` so an empty snapshot is treated as transient
    (the spec says startup-empty is fatal but mid-flight-empty is not).
    """
    try:
        _seed_resolver_from_snapshot(
            resolver=resolver,
            reverse_handler=reverse_handler,
            opts=opts,
            require_non_empty=False,
        )
    except (ForwardSubprocessError, OSError, subprocess.SubprocessError) as e:
        logger.warning("SIGHUP re-snapshot failed: {}", e)


def _sleep_then_open_browser(url: str, delay: float = 1.0) -> None:
    time.sleep(delay)
    try:
        webbrowser.open(url)
    except (OSError, RuntimeError) as e:
        logger.debug("Could not open browser: {}", e)


CommandHelpMetadata(
    key="forward",
    one_line_description="Forward web traffic to workspaces via <host-id>.localhost origins [experimental]",
    synopsis="mngr forward [--service NAME | --forward-port REMOTE_PORT] [OPTIONS]",
    description="""Runs a local HTTP/WS proxy that serves
``[<service>.]<host-id>.localhost:<port>/*`` and byte-forwards each request to
the matching backend: the bare origin goes to the configured backend (a
service URL discovered via ``mngr observe``/``mngr event``, or a fixed remote
port), and ``<service>.`` origins go to that agent-registered service. Remote
agents are reached via SSH tunnels.

Authentication uses a one-time login URL printed on stderr; in subprocess
mode the same URL is also emitted on stdout as a JSONL ``login_url`` event.
Browser sessions survive SIGHUP-driven observe restarts because the cookie
signing key is persisted to disk under ``$MNGR_HOST_DIR/plugin/forward/``.""",
    examples=(
        ("Forward system_interface for every workspace agent", "mngr forward --service system_interface"),
        ("Manual mode against a fixed port", "mngr forward --no-observe --forward-port 8080"),
        (
            "Tail a shared discovery log instead of spawning observe",
            "mngr forward --service system_interface --observe-via-file",
        ),
        ("Set up reverse tunnels", "mngr forward --service system_interface --reverse 8420:8420"),
        (
            "Filter to a single label set",
            "mngr forward --service system_interface --agent-include 'has(agent.labels.is_primary)'",
        ),
    ),
).register()

add_pager_help_option(forward)
