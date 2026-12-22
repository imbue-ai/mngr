"""FastAPI app for ``mngr forward``: auth + workspace-origin HTTP/WS forwarding.

Adapted from the subdomain-forwarding portions of minds' desktop client.
Application-specific routes (create form, accounts, sharing, request inbox,
telegram, chrome, etc.) stay in the host application; the plugin handles the
proxy surface:

- the bare-origin login flow (``/login``, ``/authenticate``, ``/`` debug index)
- the ``/_bridge`` browser-bridge handoff
- the ``/goto/<agent-id>/`` cookie-bridge to workspace-domain auth
- the ``/_subdomain_auth`` token-redemption handler on each workspace origin
- byte-level HTTP forwarding for ``[<service>.]agent-<hex>.localhost``
- WebSocket forwarding for ``[<service>.]agent-<hex>.localhost``
- the host-header middleware that routes the above

Every workspace owns a family of origins keyed by its agent id: the bare
``agent-<hex>.localhost`` origin serves the configured shell service, and
each registered service owns ``<name>.agent-<hex>.localhost`` (deeper labels
route to the same service -- they are the service's own sub-origin space).
One domain-scoped session cookie covers the whole family. Legacy
``host-<hex>`` origins still parse but are only ever redirected (or refused)
toward the canonical agent-keyed origin.
"""

import asyncio
import ipaddress
import re
import secrets
import socket as socket_module
import threading
import time
from collections.abc import AsyncGenerator
from collections.abc import AsyncIterator
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from contextlib import aclosing
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from typing import Final
from typing import assert_never
from urllib.parse import quote
from urllib.parse import urlsplit

import httpx2
import paramiko
import websockets
import websockets.asyncio.client
from fastapi import FastAPI
from fastapi import Request
from fastapi import WebSocket
from fastapi import WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.responses import PlainTextResponse
from fastapi.responses import Response
from fastapi.responses import StreamingResponse
from fastapi.websockets import WebSocketState
from jinja2 import Environment
from jinja2 import PackageLoader
from jinja2 import select_autoescape
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from starlette.types import Send
from websockets import ClientConnection

from imbue.imbue_common.errors import SwitchError
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentInstanceKey
from imbue.mngr_forward.auth import AuthStoreInterface
from imbue.mngr_forward.cookie import SessionCookieVerdict
from imbue.mngr_forward.cookie import classify_session_cookie
from imbue.mngr_forward.cookie import create_session_cookie
from imbue.mngr_forward.cookie import create_subdomain_auth_token
from imbue.mngr_forward.cookie import verify_subdomain_auth_token
from imbue.mngr_forward.data_types import ForwardServiceStrategy
from imbue.mngr_forward.data_types import ProxyAnswerReason
from imbue.mngr_forward.data_types import SystemInterfaceBackendAnsweredPayload
from imbue.mngr_forward.data_types import SystemInterfaceBackendFailurePayload
from imbue.mngr_forward.data_types import SystemInterfaceBackendFailureReason
from imbue.mngr_forward.embedding import EmbedderOrigin
from imbue.mngr_forward.embedding import ORIGIN_AGENT_CLUSTER_HEADER
from imbue.mngr_forward.embedding import ORIGIN_KEYED_AGENT_CLUSTER
from imbue.mngr_forward.embedding import build_frame_ancestors_policy
from imbue.mngr_forward.envelope import EnvelopeWriter
from imbue.mngr_forward.errors import MngrForwardError
from imbue.mngr_forward.primitives import BROWSER_BRIDGE_PATH
from imbue.mngr_forward.primitives import MNGR_FORWARD_SESSION_COOKIE_NAME
from imbue.mngr_forward.primitives import OneTimeCode
from imbue.mngr_forward.primitives import ParsedForwardHost
from imbue.mngr_forward.primitives import ServiceLabel
from imbue.mngr_forward.primitives import parse_forward_host
from imbue.mngr_forward.proxy_pages import EXPIRED_LINK_PLAIN_TEXT
from imbue.mngr_forward.proxy_pages import PROXY_REASON_HEADER
from imbue.mngr_forward.proxy_pages import REQUEST_SENT_HEADER
from imbue.mngr_forward.proxy_pages import render_expired_link_page
from imbue.mngr_forward.proxy_pages import render_proxy_answer_page
from imbue.mngr_forward.request_headers import AgentRequestHeaders
from imbue.mngr_forward.request_headers import NO_REQUEST_HEADERS
from imbue.mngr_forward.request_headers import RequestHeadersFileReader
from imbue.mngr_forward.resolver import ForwardResolver
from imbue.mngr_forward.ssh_tunnel import RemoteSSHInfo
from imbue.mngr_forward.ssh_tunnel import SSHTunnelError
from imbue.mngr_forward.ssh_tunnel import SSHTunnelManager
from imbue.mngr_forward.ssh_tunnel import SSHTunnelPhase
from imbue.mngr_forward.ssh_tunnel import parse_url_host_port
from imbue.mngr_forward.stream_manager import ForwardStreamManager

# How long a backend may go without answering before the plugin emits an
# advisory ``STALLED`` envelope. The request is deliberately *not* abandoned:
# the envelope only enrolls the agent for active probing, and the probe --
# not this timer -- decides whether the workspace is wedged. Cancelling here
# would additionally cap every proxied request at this value, which silently
# breaks any user app endpoint that legitimately takes longer.
_STALL_NOTICE_SECONDS: Final[float] = 30.0
# Minimum seconds between two ``system_interface_backend_answered`` envelopes
# for one agent. A shell under a live renderer answers several requests a
# second, and one observation per interval is all a consumer clearing a stale
# verdict needs.
_BACKEND_ANSWERED_ENVELOPE_INTERVAL_SECONDS: Final[float] = 5.0

# Backstop for a backend that goes silent. httpx2 applies this per read, not to
# the request as a whole, so it bounds the gap between bytes: a backend that
# answers headers and then keeps trickling never trips it, and is bounded only
# by its client staying connected. That is the first line of defence anyway --
# a request ends when its client disconnects, which is what keeps abandoned
# requests (minds' 2s health probe against a wedged backend) from accumulating
# against the proxy's connection pool (``_PROXY_POOL_LIMITS``). Nothing caps
# total request duration, by design: a cap there breaks any user app endpoint
# that legitimately runs long.
#
# The write side gets the same budget, and for the same reason: a backend that
# accepted the connection and then stopped reading the body is the mirror of one
# that stopped answering. A short budget there would be worse than on reads,
# because the body of a large upload is relayed byte-for-byte (over the SSH
# channel, for a remote agent), so a slow link legitimately spends minutes on it.
_PROXY_BACKSTOP_TIMEOUT_SECONDS: Final[float] = 600.0

# Establishing the connection and acquiring a pooled slot keep a short budget:
# unlike a slow response, neither is ever legitimately slow here (the dial is
# loopback or a local unix socket).
_PROXY_CONNECT_TIMEOUT_SECONDS: Final[float] = 30.0

# SSE gets a tight read budget rather than the backstop. A silent stream is the
# chrome's fastest wedged-backend signal, and an SSE producer is expected to
# heartbeat, so a 30s gap here really is evidence of a problem rather than slow
# work. Its write side rides along on the same value, which costs nothing: an
# SSE request carries no body worth speaking of.
_SSE_READ_TIMEOUT_SECONDS: Final[float] = 30.0

# How long a single write to the *client* leg of a streamed response may block.
# This is the mirror of the read budget above, on the other side of the proxy:
# the ASGI server enforces no write timeout of its own, so a client that goes
# quiet without disconnecting would otherwise block ``send`` forever. Kept as
# tight as the SSE read budget and for the same reason -- an SSE consumer that
# cannot accept a heartbeat within 30s is not reading the stream.
_SSE_CLIENT_WRITE_TIMEOUT_SECONDS: Final[float] = 30.0

# Timeout for the non-SSE forwarding path: short to connect, long to respond.
_PROXY_TIMEOUT: Final[httpx2.Timeout] = httpx2.Timeout(
    connect=_PROXY_CONNECT_TIMEOUT_SECONDS,
    pool=_PROXY_CONNECT_TIMEOUT_SECONDS,
    read=_PROXY_BACKSTOP_TIMEOUT_SECONDS,
    write=_PROXY_BACKSTOP_TIMEOUT_SECONDS,
)

# Timeout for the SSE forwarding path: the same short connect budget, and a read
# budget just as short.
_SSE_TIMEOUT: Final[httpx2.Timeout] = httpx2.Timeout(
    connect=_PROXY_CONNECT_TIMEOUT_SECONDS,
    pool=_PROXY_CONNECT_TIMEOUT_SECONDS,
    read=_SSE_READ_TIMEOUT_SECONDS,
    write=_SSE_READ_TIMEOUT_SECONDS,
)

# Explicit pool ceilings for the two proxying paths. Both exist because httpx2's
# default (100 connections) exactly matches hypercorn's h2_max_concurrent_streams,
# so 100 wedged streaming responses used to dead-end every proxied request with a
# pool timeout that never dialed the backend. What both values buy is distance
# from that coincidence: a ceiling well clear of the h2 stream limit means one
# wedged client connection can no longer saturate the pool, and a leak that gets
# past the guards below degrades gradually instead of hard-failing all traffic at
# once. Neither is tuned against a measured resource budget -- this process never
# sets its own RLIMIT_NOFILE, and what it inherits depends on whoever spawned it
# -- so both are set far above any healthy concurrency rather than at a
# calculated breaking point.
#
# The direct (loopback) client gets the higher of the two: a pooled slot there
# costs one loopback socket and nothing else.
_PROXY_POOL_LIMITS: Final[httpx2.Limits] = httpx2.Limits(max_connections=1000, max_keepalive_connections=20)

# The per-tunnel transports get a lower ceiling, because a pooled slot there
# costs more than a descriptor: ``ssh_tunnel._tunnel_accept_loop`` hands every
# accepted connection to a dedicated OS thread that opens a paramiko
# direct-tcpip channel and relays it. The ceiling also applies per agent tunnel,
# so unlike the single shared ceiling above, the process-wide worst case scales
# with the number of remote agents -- which is the reason to keep the per-tunnel
# number well below the shared one.
_TUNNEL_POOL_LIMITS: Final[httpx2.Limits] = httpx2.Limits(max_connections=200, max_keepalive_connections=20)

# How many times a per-tunnel transport re-dials a connection that failed to open.
# The tunnel's local socket refuses a connection when more are waiting than its
# listen queue holds (macOS), which clears as soon as the accept loop catches up;
# a failed open never sent the request, so re-dialing is safe for every method.
_TUNNEL_CONNECT_RETRIES: Final[int] = 2

# How much of a backend's body the proxy holds before the client sees anything.
# A body that fits is sent whole, so a backend lost partway through it can
# still be answered with a 502. A longer one is relayed as it arrives once this
# much is held, or at once when the backend declares a longer length, so a
# download costs the proxy this much memory, not its full size.
_RELAY_BUFFER_BYTES: Final[int] = 1024 * 1024

_SUBDOMAIN_AUTH_PATH: Final[str] = "/_subdomain_auth"


# Strict shape for the /goto/{coordinate} path segment: the exact (lowercased)
# coordinates FORWARD_SUBDOMAIN_PATTERN routes -- the canonical agent id, or
# a legacy host id from persisted pre-agent-keying URLs.
_GOTO_COORDINATE_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?:host|agent)-[a-f0-9]{32}")

# One sub-origin label of a service's deeper origin space: the per-label
# charset FORWARD_SUBDOMAIN_PATTERN routes (looser than ServiceLabel, which
# applies only to the service name itself).
_SUB_ORIGIN_LABEL_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z0-9_-]+")

# CLEANUP: drop this pattern together with ``_parse_legacy_service_path`` and the
# legacy ``/service/<name>/`` redirect in ``_handle_workspace_forward_http`` once no
# supported host still serves the legacy ``/service/`` path-prefix proxy (removed
# from the shell service ahead of minds v0.3.12; older hosts clear it via their
# self-update).
#
# Path shape of that legacy in-workspace service proxy: old system_interface
# builds render every non-shell service panel as an iframe at
# ``/service/<name>/...`` on the shell's own origin. The name charset matches
# the origin-label grammar so the redirect can reuse the name as a hostname
# label verbatim.
_LEGACY_SERVICE_PATH_PATTERN: Final[re.Pattern[str]] = re.compile(r"^/service/([a-z0-9_-]+)(/.*)?$")


def _parse_legacy_service_path(path: str) -> tuple[str, str] | None:
    """Split a legacy ``/service/<name>/<rest>`` path into ``(name, "/<rest>")``, or None."""
    match = _LEGACY_SERVICE_PATH_PATTERN.match(path)
    if match is None:
        return None
    return match.group(1), match.group(2) or "/"


# WebSocket close-reasons are capped at 123 bytes by RFC 6455. Keep messages
# short; full diagnostic detail goes to ``logger.warning`` instead.
_WS_CLOSE_REASON_LOOPBACK_REFUSED: Final[str] = "Loopback fallback refused"


def _is_loopback_url(url: str) -> bool:
    """Return True if the URL's host is the local loopback (`localhost`, `127.0.0.0/8`, `::1`, `0.0.0.0`).

    Used by ``_handle_workspace_forward_*`` to decide whether the proxy is
    safe to dial without an SSH tunnel: a registered URL pointing at host
    loopback when no tunnel exists for the agent means the desktop client
    would silently serve whatever happens to be bound on the host's
    loopback at that port (a security issue, see PR 1482).
    """
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    raw_host = parsed.hostname
    if raw_host is None:
        return False
    host = raw_host.lower()
    if host == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_unspecified


def _build_jinja_env() -> Environment:
    return Environment(
        loader=PackageLoader("imbue.mngr_forward", "templates"),
        autoescape=select_autoescape(["html"]),
    )


def _render_login_page(env: Environment) -> str:
    return env.get_template("login.html").render()


def _render_login_redirect_page(env: Environment, one_time_code: OneTimeCode) -> str:
    return env.get_template("login_redirect.html").render(one_time_code=str(one_time_code))


def _render_auth_error_page(env: Environment, message: str) -> str:
    return env.get_template("auth_error.html").render(message=message)


def _render_index_page(
    env: Environment,
    agents: list[dict[str, Any]],
    port: int,
) -> str:
    return env.get_template("index.html").render(agents=agents, port=port)


def _append_partitioned_to_last_set_cookie(response: Response) -> None:
    """Append ``; Partitioned`` to the most recently written ``Set-Cookie`` header.

    ``http.cookies`` (which starlette's ``set_cookie`` serializes through)
    only learned the ``Partitioned`` attribute in Python 3.14, so on earlier
    interpreters the attribute must be appended to the raw header.
    """
    for index in range(len(response.raw_headers) - 1, -1, -1):
        header_key, header_value = response.raw_headers[index]
        if header_key == b"set-cookie":
            response.raw_headers[index] = (header_key, header_value + b"; Partitioned")
            return
    raise MngrForwardError("No Set-Cookie header to mark Partitioned")


def _set_forward_session_cookie(
    response: Response,
    cookie_value: str,
    use_http2: bool,
    domain: str | None = None,
) -> None:
    """Set the plugin session cookie with embedding-compatible attributes.

    On the TLS path (``use_http2``) the cookie is ``SameSite=None; Secure;
    Partitioned`` so it is sent from inside a cross-site iframe (the minds
    chrome embeds workspace origins; the top-level page is a different site).
    ``Partitioned`` keys the jar by the embedding top-level site in browsers
    that block unpartitioned third-party cookies; browsers without CHIPS
    support ignore the attribute. The plain-HTTP path keeps ``Lax``
    (``SameSite=None`` requires ``Secure``), so embedding is unsupported
    there -- top-level navigation keeps working as before.
    """
    if use_http2:
        response.set_cookie(
            key=MNGR_FORWARD_SESSION_COOKIE_NAME,
            value=cookie_value,
            path="/",
            domain=domain,
            httponly=True,
            samesite="none",
            secure=True,
        )
        # starlette's ``partitioned=`` kwarg needs the Python 3.14 SimpleCookie,
        # so the attribute is appended to the just-written header directly.
        _append_partitioned_to_last_set_cookie(response)
    else:
        response.set_cookie(
            key=MNGR_FORWARD_SESSION_COOKIE_NAME,
            value=cookie_value,
            path="/",
            domain=domain,
            httponly=True,
            samesite="lax",
            secure=False,
        )


def _classify_presented_session_cookie(
    cookies: Mapping[str, str],
    auth_store: AuthStoreInterface,
    preauth_cookie_value: str | None,
) -> SessionCookieVerdict:
    cookie_value = cookies.get(MNGR_FORWARD_SESSION_COOKIE_NAME)
    if cookie_value is None:
        return SessionCookieVerdict.INVALID
    return classify_session_cookie(
        cookie_value=cookie_value,
        signing_key=auth_store.get_signing_key(),
        preauth_cookie_value=preauth_cookie_value,
    )


def _is_request_signed_in(request: Request) -> bool:
    """Whether the routing middleware, which every HTTP request passes through, accepted the request's session cookie."""
    return request.state.session_cookie_verdict != SessionCookieVerdict.INVALID


def _is_session_cookie_set_on(response: Response) -> bool:
    cookie_prefix = f"{MNGR_FORWARD_SESSION_COOKIE_NAME}=".encode()
    return any(key == b"set-cookie" and value.startswith(cookie_prefix) for key, value in response.raw_headers)


def _renew_signed_session_cookie(
    response: Response,
    session_cookie_verdict: SessionCookieVerdict,
    auth_store: AuthStoreInterface,
    use_http2: bool,
    # The domain the presented cookie is scoped to: the agent's origin family on
    # an agent origin, None (host-only) on the bare origin.
    domain: str | None,
) -> None:
    """Answer a request that presented a valid signed session cookie with a newly signed one.

    A signed cookie stops being accepted a fixed time after it was signed, so a
    session outlives that only by being re-signed while it is in use. A page
    left open never passes through the bridge again, and its background
    requests are refused rather than redirected once the cookie lapses. The
    preauth value is not signed and does not expire, so it is left in place.
    """
    match session_cookie_verdict:
        case SessionCookieVerdict.SIGNED:
            if not _is_session_cookie_set_on(response):
                _set_forward_session_cookie(
                    response,
                    cookie_value=create_session_cookie(signing_key=auth_store.get_signing_key()),
                    use_http2=use_http2,
                    domain=domain,
                )
        case SessionCookieVerdict.PREAUTH | SessionCookieVerdict.INVALID:
            pass
        case _ as unreachable:
            assert_never(unreachable)


def _unauthenticated_subdomain_response(
    request: Request,
    port: int,
    use_http2: bool,
    host_info: ParsedForwardHost,
) -> Response:
    """Redirect HTML navigations to the workspace's /goto/ bridge; 403 for everything else.

    The bridge re-mints a fresh workspace auth token using the bare-origin
    session cookie (which the host app refreshes on every restart) and
    sets a new domain-scoped workspace cookie before bouncing the browser
    back. Without this, a workspace cookie that fails verification (stale
    signing key after a host-app restart, expired window) would land the
    user on the bare-origin landing instead of self-healing into the
    workspace.

    Service origins (``<name>.agent-<hex>.localhost``) carry their label
    chain through the bridge via ``service`` so the final bounce returns to
    the exact origin (and path) that was requested; the cookie the bridge
    sets is domain-scoped to ``agent-<hex>.localhost`` so one hop covers the
    shell and every service subtree.
    """
    accept = request.headers.get("accept", "")
    if "text/html" not in accept:
        return PlainTextResponse("Not authenticated", status_code=403)
    scheme = "https" if use_http2 else "http"
    next_url = request.url.path
    if request.url.query:
        next_url = f"{next_url}?{request.url.query}"
    location = f"{scheme}://localhost:{port}/goto/{host_info.coordinate}/?next={quote(next_url, safe='')}"
    if host_info.service_labels is not None:
        location = f"{location}&service={host_info.service_labels}"
    return Response(status_code=302, headers={"Location": location})


def _connect_backend_websocket(
    ws_url: str,
    subprotocols: list[str],
    tunnel_socket_path: Path | None,
    request_headers: AgentRequestHeaders,
) -> "websockets.asyncio.client.connect":
    ws_subprotocols = [websockets.Subprotocol(s) for s in subprotocols] if subprotocols else None
    # The backend handshake carries only what we set here (client headers are not
    # forwarded), so there is nothing to strip on this path: the configured
    # per-agent headers are stamped exactly as on the HTTP path.
    additional_headers = dict(request_headers.values_by_name)
    if tunnel_socket_path is not None:
        sock = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        try:
            sock.connect(str(tunnel_socket_path))
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        return websockets.connect(
            ws_url, subprotocols=ws_subprotocols, additional_headers=additional_headers, sock=sock
        )
    return websockets.connect(ws_url, subprotocols=ws_subprotocols, additional_headers=additional_headers)


def _select_ws_receive_payload(event: Mapping[str, Any]) -> str | bytes | None:
    """Return the payload of an ASGI ``websocket.receive`` event (text or bytes), or None.

    Per the ASGI spec exactly one of ``text``/``bytes`` is non-None. We select by
    value rather than key presence because hypercorn always includes BOTH keys
    (setting the unused one to None), so a key-presence check would pick the
    co-present ``text: None`` on a binary frame and forward ``None`` -- which
    raises ``TypeError`` in the ``websockets`` client and kills the socket
    (uvicorn omitted the unused key, which masked this). Returns None for an
    event carrying neither payload, which the caller skips.
    """
    text = event.get("text")
    if text is not None:
        return text
    return event.get("bytes")


async def _forward_client_to_backend(
    client_websocket: WebSocket,
    backend_ws: ClientConnection,
) -> None:
    try:
        while True:
            data = await client_websocket.receive()
            msg_type = data.get("type", "")
            if msg_type == "websocket.disconnect":
                break
            payload = _select_ws_receive_payload(data)
            if payload is not None:
                await backend_ws.send(payload)
    except WebSocketDisconnect:
        logger.trace("Client WebSocket disconnected")
    except RuntimeError as e:
        logger.trace("Client WebSocket receive error (likely post-disconnect): {}", e)
    except websockets.exceptions.ConnectionClosed:
        logger.debug("Backend WebSocket closed while forwarding client message")
    try:
        await backend_ws.close()
    except websockets.exceptions.ConnectionClosed:
        logger.trace("Backend WebSocket already closed during cleanup")


async def _forward_backend_to_client(
    client_websocket: WebSocket,
    backend_ws: ClientConnection,
    agent_id: AgentId,
) -> None:
    try:
        async for msg in backend_ws:
            if isinstance(msg, str):
                await client_websocket.send_text(msg)
            else:
                await client_websocket.send_bytes(msg)
    except websockets.exceptions.ConnectionClosed:
        logger.debug("Backend WebSocket closed for {}", agent_id)
    except RuntimeError as e:
        logger.trace("Client WebSocket send error (likely post-disconnect): {}", e)


def _get_tunnel_socket_path(
    tunnel_manager: SSHTunnelManager,
    backend_url: str,
    ssh_info: RemoteSSHInfo | None,
) -> Path | None:
    if ssh_info is None:
        return None
    remote_host, remote_port = parse_url_host_port(backend_url)
    return tunnel_manager.get_tunnel_socket_path(
        ssh_info=ssh_info,
        remote_host=remote_host,
        remote_port=remote_port,
    )


def _get_tunnel_http_client(
    tunnel_manager: SSHTunnelManager,
    backend_url: str,
    ssh_info: RemoteSSHInfo | None,
    ssh_http_clients: dict[str, httpx2.AsyncClient],
    ssh_http_clients_lock: threading.Lock,
) -> httpx2.AsyncClient | None:
    """Return a cached httpx2 client tied to the per-tunnel Unix socket, or None for direct.

    The client is cached on ``ssh_http_clients`` (owned by the FastAPI app's
    lifespan) keyed by the tunnel socket path, so its connection pool is reused
    across requests and aclose'd exactly once on shutdown. Constructing a new
    client per request would leak the underlying transport + pool every call.

    The lookup-and-insert is guarded by ``ssh_http_clients_lock`` because the
    function runs in the default executor's thread pool (via
    ``run_in_executor``), so two concurrent requests to the same backend would
    otherwise both miss the cache, both construct a fresh ``AsyncClient``, and
    one of the clients would be orphaned and never ``aclose``'d on shutdown --
    leaking its transport + connection pool.
    """
    socket_path = _get_tunnel_socket_path(tunnel_manager, backend_url, ssh_info)
    if socket_path is None:
        return None
    socket_path_str = str(socket_path)
    with ssh_http_clients_lock:
        cached = ssh_http_clients.get(socket_path_str)
        if cached is not None:
            return cached
        transport = httpx2.AsyncHTTPTransport(
            uds=socket_path_str, limits=_TUNNEL_POOL_LIMITS, retries=_TUNNEL_CONNECT_RETRIES
        )
        client = httpx2.AsyncClient(
            transport=transport,
            follow_redirects=False,
            timeout=_PROXY_TIMEOUT,
        )
        ssh_http_clients[socket_path_str] = client
        return client


class _BackendRefusalProbe(FrozenModel):
    """Whether this request's tunnel had a channel open refused while it was in flight.

    A refused ``direct-tcpip`` open cannot reach the proxy as anything but the
    tunnel socket closing, which is indistinguishable from every other
    connect-time failure. The tunnel layer counts refusals instead (see
    :meth:`SSHTunnelManager.get_backend_refusal_count`); this holds the count as
    it stood when the request was dialed, so a later reading that has moved says
    the host answered and refused the inner port.
    """

    tunnel_manager: SSHTunnelManager = Field(description="Manager holding the tunnel's refusal count")
    ssh_info: RemoteSSHInfo = Field(description="SSH host the tunnel runs over")
    remote_host: str = Field(description="Backend host inside the tunnel")
    remote_port: int = Field(description="Backend port inside the tunnel")
    refusals_at_dial: int = Field(description="Refusal count read just before the request was dialed")

    def __call__(self) -> bool:
        current = self.tunnel_manager.get_backend_refusal_count(self.ssh_info, self.remote_host, self.remote_port)
        return current > self.refusals_at_dial


def _never_refused() -> bool:
    """A backend dialed without an SSH tunnel has no channel open to be refused."""
    return False


def _snapshot_backend_refusals(
    tunnel_manager: SSHTunnelManager,
    backend_url: str,
    ssh_info: RemoteSSHInfo | None,
) -> Callable[[], bool]:
    """Arm the refused-channel check for one request, or a constant False when there is no tunnel.

    Must be called before the request is dialed: the check is a comparison
    against the count as it stands now, so anything refused earlier (a previous
    request, a backend that has since come up) is excluded by construction.
    """
    if ssh_info is None:
        return _never_refused
    remote_host, remote_port = parse_url_host_port(backend_url)
    return _BackendRefusalProbe(
        tunnel_manager=tunnel_manager,
        ssh_info=ssh_info,
        remote_host=remote_host,
        remote_port=remote_port,
        refusals_at_dial=tunnel_manager.get_backend_refusal_count(ssh_info, remote_host, remote_port),
    )


def _tunnel_setup_failure_reason(exc: BaseException) -> SystemInterfaceBackendFailureReason:
    """Classify a failure raised while establishing the tunnel to a remote backend.

    Only a failure the tunnel layer itself tagged ``LOCAL_SETUP`` counts as
    device-side: it is raised against this machine's own socket table and
    filesystem, so it says nothing about the agent's host. Everything else -- a
    dial that did not answer, a handshake paramiko rejected, a bare ``OSError``
    out of the dial -- reached the network and stays ``CONNECT_ERROR``, where a
    consumer may still read it as evidence about the backend.
    """
    if isinstance(exc, SSHTunnelError) and exc.phase is SSHTunnelPhase.LOCAL_SETUP:
        return SystemInterfaceBackendFailureReason.TUNNEL_SETUP_FAILED
    return SystemInterfaceBackendFailureReason.CONNECT_ERROR


def _is_local_dial_refusal(exc: BaseException) -> bool:
    """Whether ``exc`` is, or was raised from, a dial refused before the connection was accepted.

    Follows ``__context__`` as well as ``__cause__``: httpcore's connection pool
    re-raises the dial's ``ConnectError`` ``from None``, which drops the cause
    but leaves the ``ConnectionRefusedError`` it was raised while handling.
    Python breaks cycles only in ``__context__``, so a chain can still loop
    back through a ``__cause__``; the walk stops at the first repeat.
    """
    seen_ids: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen_ids:
        if isinstance(cause, ConnectionRefusedError):
            return True
        seen_ids.add(id(cause))
        cause = cause.__cause__ if cause.__cause__ is not None else cause.__context__
    return False


def _connect_failure_reason(
    exc: BaseException, is_tunneled: bool, was_backend_refused: Callable[[], bool]
) -> SystemInterfaceBackendFailureReason:
    """Classify a connect-time failure of a request that was actually dialed.

    A tunneled request dials this device's own Unix socket, and a host that
    refuses the inner port shows up as that socket accepting and then closing.
    So a tunneled dial refused outright was turned away by this device (macOS
    refuses a connection that finds the listen queue full) and is
    ``LOCAL_TUNNEL_REFUSED``. A missing socket file is not: it is what a dial
    gets when the tunnel retired under it after its SSH transport failed.
    Otherwise, a refusal recorded against this request's tunnel while it was in
    flight means the host answered and nothing is listening on the inner port;
    anything else leaves the backend's reachability unresolved and stays
    ``CONNECT_ERROR``.
    """
    if is_tunneled and _is_local_dial_refusal(exc):
        return SystemInterfaceBackendFailureReason.LOCAL_TUNNEL_REFUSED
    if was_backend_refused():
        return SystemInterfaceBackendFailureReason.BACKEND_NOT_LISTENING
    return SystemInterfaceBackendFailureReason.CONNECT_ERROR


class _BackendBodyError(MngrForwardError):
    """Raised when a backend response failed *after* its headers had arrived.

    Exists because httpx2 raises the same exceptions either side of that line,
    while the two mean opposite things to a consumer: before the headers the
    backend never answered at all (a connect-time failure the recovery UI acts
    on), after them it answered and then dropped the body (``SSE_EOF``). The
    read that produces the second case is the only place that distinction is
    still visible, so it is recorded there rather than guessed at afterwards.
    """


class _WholeBackendAnswer(FrozenModel):
    """A backend's answer read to the end of a body that fit the relay buffer; its response is closed."""

    # ``httpx2.Response`` is not pydantic-native.
    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    response: httpx2.Response = Field(description="The backend's response, for its status and headers")
    body: bytes = Field(description="The whole body, as encoded on the wire")


class _PartialBackendAnswer(FrozenModel):
    """A backend's answer whose body is still arriving; whoever holds it must close its response."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    response: httpx2.Response = Field(description="The backend's open response")
    buffered_body: bytes = Field(description="The body read so far, as encoded on the wire")
    remaining_body: AsyncIterator[bytes] = Field(description="The rest of the body, as encoded on the wire")


def _is_declared_longer_than_relay_buffer(response: httpx2.Response) -> bool:
    declared_length = response.headers.get("content-length", "")
    return declared_length.isdigit() and int(declared_length) > _RELAY_BUFFER_BYTES


async def _send_and_buffer_backend_response(
    http_client: httpx2.AsyncClient, backend_request: httpx2.Request, stall_notice: asyncio.TimerHandle
) -> _WholeBackendAnswer | _PartialBackendAnswer:
    """Send a buffered request and read its body into the relay buffer, whole if it fits.

    Streams rather than using ``request()`` so the headers land before the body
    is read, which is what separates a backend that never answered from one
    that answered and then dropped the connection. A body failure before the
    buffer is handed on is re-raised as :class:`_BackendBodyError` so the
    caller can tell them apart; everything else propagates unchanged.

    A timeout is wrapped alongside the transport errors, and has to be: a body
    that stalls and a backend that never sent headers both raise
    ``httpx2.ReadTimeout``, so the phase is the only thing separating them and
    this is the last point that still knows it. Left unwrapped it would reach
    the caller's timeout branch and be reported as an unreachable backend,
    against a backend that demonstrably answered.

    The response is closed here unless a partial answer hands it on, which
    keeps its lifetime inside the task the caller races against the client
    disconnect: cancelling that task while the buffer fills still releases the
    pooled connection.
    """
    response = await http_client.send(backend_request, stream=True)
    # The backend has answered, so a body that takes long is a long body, not a
    # stalled backend.
    stall_notice.cancel()
    raw_body = response.aiter_raw()
    buffered_chunks: list[bytes] = []
    buffered_byte_count = 0
    is_handed_on = False
    try:
        if not _is_declared_longer_than_relay_buffer(response):
            async for chunk in raw_body:
                buffered_chunks.append(chunk)
                buffered_byte_count += len(chunk)
                if buffered_byte_count > _RELAY_BUFFER_BYTES:
                    break
            else:
                return _WholeBackendAnswer(response=response, body=b"".join(buffered_chunks))
        partial_answer = _PartialBackendAnswer(
            response=response, buffered_body=b"".join(buffered_chunks), remaining_body=raw_body
        )
        is_handed_on = True
        return partial_answer
    except (httpx2.ReadError, httpx2.RemoteProtocolError, httpx2.TimeoutException) as e:
        raise _BackendBodyError(_describe_backend_failure_cause(e)) from e
    finally:
        if not is_handed_on:
            await _close_backend_response_quietly(response)


async def _close_backend_response_quietly(response: httpx2.Response) -> None:
    """Close a backend response, logging rather than raising a failure to close it.

    httpx2 closes the response itself once its body has been read to the end or
    has failed, so this is normally a no-op; it keeps the pool slot's release
    from resting on that library detail. Guarded so an error raised here cannot
    replace a :class:`_BackendBodyError` and be reported as a backend that never
    answered.
    """
    try:
        await response.aclose()
    except (httpx2.HTTPError, OSError) as close_error:
        logger.trace("Error closing the backend response: {}", close_error)


def _schedule_stall_notice(
    envelope_writer: EnvelopeWriter, agent_id: AgentId, delay_seconds: float
) -> asyncio.TimerHandle:
    """Arm the advisory ``STALLED`` envelope for a request that has not answered yet.

    The caller must cancel the returned handle once the backend responds (or
    the attempt ends). Firing does not touch the request.
    """
    return asyncio.get_running_loop().call_later(
        delay_seconds,
        _emit_backend_failure,
        envelope_writer,
        agent_id,
        SystemInterfaceBackendFailureReason.STALLED,
        None,
    )


async def _wait_for_client_disconnect(request: Request) -> None:
    """Block until the ASGI server reports that the client went away.

    The request body is fully read before this runs, so the next message on
    the channel is the disconnect itself (hypercorn puts one there when the
    stream closes). ``Request.is_disconnected`` cannot serve this purpose: it
    polls inside an already-cancelled scope and so answers immediately.

    Anything else on the channel is skipped rather than treated as a
    disconnect: mistaking one would abandon a request whose client is still
    waiting, which is the failure this whole path exists to avoid.

    Over HTTP/1.1 the message means read EOF, not strictly "stopped waiting":
    hypercorn emits it once its socket read ends, so a client that half-closes
    its request direction and then waits for the response is treated as gone.
    That is accepted rather than worked around -- h11 cannot express the
    difference, and no client the forward serves half-closes. HTTP/2 does
    distinguish the two, and reports a disconnect only on stream reset or
    connection close.

    Cancelling a caller that lost this race consumes nothing: hypercorn's
    receive channel is an ``asyncio.Queue``, whose ``get`` re-wakes another
    getter rather than dropping the item it was cancelled out of. That matters
    on the SSE path, where starlette reads the same channel afterwards.
    """
    message = await request.receive()
    while message["type"] != "http.disconnect":
        message = await request.receive()


class _RelayedBodyLostError(MngrForwardError):
    """Raised by a relayed body when its backend is lost after the client's response has started.

    The status already sent cannot become a 502, so the response ends without
    its final body message instead, and the client's transfer is cut short.
    """


class _StallGuardedStreamingResponse(StreamingResponse):
    """StreamingResponse that bounds each client write and always closes the backend stream.

    The ASGI server has no write timeout for an active stream, so a client leg
    that goes quiet without disconnecting (e.g. a half-open HTTP/2 connection
    left behind by a laptop sleep) blocks ``send`` forever. That pins the
    suspended body generator -- and the pooled backend connection it holds --
    permanently; enough of these saturate the connection pool, after which
    every proxied request times out without ever dialing the backend.

    A body generator that raises :class:`_RelayedBodyLostError` ends the
    response without its final body message. The ASGI server then closes the
    connection with the response unfinished, so the client's transfer visibly
    fails rather than looking complete.
    """

    def __init__(
        self,
        body_generator: AsyncGenerator[bytes, None],
        close_backend: Callable[[], Awaitable[None]],
        agent_id: AgentId,
        status_code: int,
        media_type: str | None,
        headers: Mapping[str, str],
        send_timeout_seconds: float,
    ) -> None:
        super().__init__(content=body_generator, status_code=status_code, media_type=media_type, headers=dict(headers))
        self._body_generator = body_generator
        self._close_backend = close_backend
        self._agent_id = agent_id
        self._send_timeout_seconds = send_timeout_seconds

    async def stream_response(self, send: Send) -> None:
        # Releasing the backend's pool slot is this method's own job rather than
        # the body generator's, because the first send below happens before the
        # generator is ever started -- and closing an async generator that never
        # started runs none of its body, so a generator-owned close would skip
        # exactly the exit path that matters most. That first send is the
        # response headers, which hypercorn writes straight to the socket and
        # drains, so it blocks on precisely the unwritable client leg this class
        # exists to survive (routinely, under HTTP/2, where one TCP connection
        # carries every stream).
        try:
            async with aclosing(self._body_generator) as body_generator:
                async with asyncio.timeout(self._send_timeout_seconds):
                    await send(
                        {"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers}
                    )
                async for chunk in body_generator:
                    async with asyncio.timeout(self._send_timeout_seconds):
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                async with asyncio.timeout(self._send_timeout_seconds):
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
        except TimeoutError:
            logger.warning(
                "Timed out writing a streamed response to {}'s client; closing the backend stream",
                self._agent_id,
            )
        except _RelayedBodyLostError as e:
            logger.debug("Ended {}'s relayed response short of its end: {}", self._agent_id, e)
        finally:
            await self._close_backend()


def _relayed_raw_headers(backend_headers: httpx2.Headers) -> list[tuple[bytes, bytes]]:
    """The backend's headers exactly as sent, duplicates included, less the transfer framing the proxy owns."""
    return [(name.lower(), value) for name, value in backend_headers.raw if name.lower() != b"transfer-encoding"]


def _build_whole_answer_response(answer: _WholeBackendAnswer, is_head_request: bool) -> Response:
    """The client's response to a backend answer read whole: the backend's status, headers, and bytes.

    A length is derived from the body only where the backend declared none. A
    ``HEAD`` answer's body is empty whatever the length of the body a ``GET``
    would carry, so none is ever derived for one.
    """
    response = Response(content=answer.body, status_code=answer.response.status_code)
    if "content-length" in answer.response.headers or is_head_request:
        del response.headers["content-length"]
    response.raw_headers.extend(_relayed_raw_headers(answer.response.headers))
    return response


async def _relay_backend_body(
    answer: _PartialBackendAnswer,
    agent_id: AgentId,
    backend_url: str,
    envelope_writer: EnvelopeWriter,
) -> AsyncGenerator[bytes, None]:
    """Yield the buffered part of a backend's body, then the rest as it arrives.

    A backend lost partway is reported as a lost response, as one lost before
    the relay began is, and then raises :class:`_RelayedBodyLostError` so the
    client's response ends short of its end.
    """
    if answer.buffered_body:
        yield answer.buffered_body
    try:
        async for chunk in answer.remaining_body:
            yield chunk
    except (httpx2.ReadError, httpx2.RemoteProtocolError, httpx2.TimeoutException) as e:
        logger.warning(
            "Lost the backend connection for {} at {} while relaying its answer: {}", agent_id, backend_url, e
        )
        _emit_backend_failure(envelope_writer, agent_id, SystemInterfaceBackendFailureReason.SSE_EOF, None, e)
        raise _RelayedBodyLostError(_describe_backend_failure_cause(e)) from e


def _build_relayed_answer_response(
    answer: _PartialBackendAnswer,
    agent_id: AgentId,
    backend_url: str,
    envelope_writer: EnvelopeWriter,
) -> _StallGuardedStreamingResponse:
    """The client's response to a backend answer whose body is still arriving; it closes the backend response.

    A client write gets the backstop rather than the event-stream bound: a
    paused download, or a video that has buffered ahead, stops reading for
    minutes without being gone.
    """
    response = _StallGuardedStreamingResponse(
        body_generator=_relay_backend_body(answer, agent_id, backend_url, envelope_writer),
        close_backend=answer.response.aclose,
        agent_id=agent_id,
        status_code=answer.response.status_code,
        media_type=None,
        headers={},
        send_timeout_seconds=_PROXY_BACKSTOP_TIMEOUT_SECONDS,
    )
    response.raw_headers.extend(_relayed_raw_headers(answer.response.headers))
    return response


# Above this many tracked keys, the limiter forgets the ones whose interval has
# already lapsed. The unresolved-origin key carries the request's own Host
# label, which nothing validates against a known service, so without this the
# key space a long-lived forward accumulates is whatever clients ask for.
_MAX_TRACKED_RATE_LIMIT_KEYS: Final[int] = 512


class ForwardRepeatRateLimiter(MutableModel):
    """Interval rate limit for a report the forward repeats under one key.

    For a report whose repeats say nothing its first did: a proxied view open on
    an unhealthy agent re-dials the tunnel and polls its dead origin about once
    a second, and a pool timing out on a backlog wrote 1640 identical reports in
    ninety seconds. One per interval per key says everything the whole run of
    them would. The suppressed count comes back with the report that is due, for
    a caller whose report has somewhere to put it.
    """

    interval_seconds: float = Field(
        frozen=True, default=60.0, description="Minimum seconds between two reports for one key"
    )
    now_fn: Callable[[], float] = Field(
        frozen=True, default=time.monotonic, description="Monotonic clock, injectable for tests"
    )
    last_logged_at_by_key: dict[str, float] = Field(
        default_factory=dict, description="Monotonic time of the last reported event per key"
    )
    suppressed_count_by_key: dict[str, int] = Field(
        default_factory=dict, description="Events suppressed since the last reported one per key"
    )

    def suppressed_repeats_if_due(self, key: str) -> int | None:
        """Return the count suppressed since the last report when this key is due for one now, or None to suppress."""
        now = self.now_fn()
        last_logged_at = self.last_logged_at_by_key.get(key)
        if last_logged_at is None or now - last_logged_at >= self.interval_seconds:
            suppressed_count = self.suppressed_count_by_key.pop(key, 0)
            self.last_logged_at_by_key[key] = now
            self._forget_lapsed_keys_over_capacity(now)
            return suppressed_count
        self.suppressed_count_by_key[key] = self.suppressed_count_by_key.get(key, 0) + 1
        return None

    def _forget_lapsed_keys_over_capacity(self, now: float) -> None:
        """Drop keys whose interval has lapsed, once more than ``_MAX_TRACKED_RATE_LIMIT_KEYS`` are tracked.

        Only lapsed keys may ever be dropped: evicting one still inside its
        interval would let the flood this limiter exists to damp silence it.
        """
        if len(self.last_logged_at_by_key) <= _MAX_TRACKED_RATE_LIMIT_KEYS:
            return
        for key, last_logged_at in tuple(self.last_logged_at_by_key.items()):
            if now - last_logged_at >= self.interval_seconds:
                del self.last_logged_at_by_key[key]
                self.suppressed_count_by_key.pop(key, None)


def _request_headers_for(reader: RequestHeadersFileReader | None, agent_id: AgentId) -> AgentRequestHeaders:
    """The header edits for a request to one of ``agent_id``'s origins: nothing without a request-headers file."""
    return NO_REQUEST_HEADERS if reader is None else reader.headers_for_agent(str(agent_id))


async def _forward_workspace_http(
    request: Request,
    backend_url: str,
    http_client: httpx2.AsyncClient,
    agent_id: AgentId,
    envelope_writer: EnvelopeWriter,
    stall_notice_seconds: float,
    is_tunneled: bool,
    was_backend_refused: Callable[[], bool],
    is_shell_target: bool,
    answered_envelope_limiter: ForwardRepeatRateLimiter,
    request_headers: AgentRequestHeaders,
) -> Response:
    """Byte-forward one request to ``backend_url`` and report what happened.

    ``is_shell_target`` is whether the origin routes to the agent's shell
    service, which is the one backend whose answers are reported as
    ``system_interface_backend_answered`` envelopes: a readiness probe of the
    bare origin reaches the same service, so an answer here is the same
    evidence such a probe would have produced.

    ``is_tunneled`` is whether ``http_client`` dials an SSH tunnel's local
    socket. ``was_backend_refused`` must have been armed by
    :func:`_snapshot_backend_refusals` before this is called: it is what tells a
    connect-time failure over a live tunnel (the host refused the inner port)
    from one that leaves the backend's reachability unknown.
    ``request_headers`` is what the host application's request-headers file
    prescribes for this agent (see :func:`_request_headers_for`).
    """
    base = backend_url.rstrip("/")
    path = request.url.path.lstrip("/")
    url = f"{base}/{path}" if path else base + "/"
    if request.url.query:
        url = f"{url}?{request.url.query}"

    headers = dict(request.headers)
    headers.pop("host", None)
    raw_cookie = headers.get("cookie")
    if raw_cookie is not None:
        # Strip our session cookie so agent-controlled backends can't lift it.
        stripped = "; ".join(
            c.strip()
            for c in raw_cookie.split(";")
            if not c.strip().startswith(MNGR_FORWARD_SESSION_COOKIE_NAME + "=")
        )
        if stripped:
            headers["cookie"] = stripped
        else:
            del headers["cookie"]

    # Apply the host application's per-agent headers: strip every name the file
    # mentions anywhere (Starlette lowercases header keys, so an inbound copy
    # only ever appears in lowercase), then set this agent's values, so a
    # backend page can never forge a header the file controls.
    for name in request_headers.names_to_strip:
        headers.pop(name, None)
    headers.update(request_headers.values_by_name)

    body = await request.body()
    accept = request.headers.get("accept", "")
    is_likely_sse = "text/event-stream" in accept

    if is_likely_sse:
        backend_request = http_client.build_request(
            method=request.method, url=url, headers=headers, content=body, timeout=_SSE_TIMEOUT
        )
        # Race the backend handoff against the client giving up, as the buffered
        # path below does. Once the response object exists starlette's own
        # disconnect watcher guards the body (hypercorn advertises ASGI spec
        # 2.1, so ``StreamingResponse.__call__`` races ``listen_for_disconnect``
        # against the body loop); until then nothing does, so a client that
        # leaves during the handoff would hold its pooled slot for the full
        # ``_SSE_TIMEOUT`` read budget.
        handoff_task = asyncio.create_task(http_client.send(backend_request, stream=True))
        disconnect_task = asyncio.create_task(_wait_for_client_disconnect(request))
        try:
            done, _pending = await asyncio.wait({handoff_task, disconnect_task}, return_when=asyncio.FIRST_COMPLETED)
            if handoff_task not in done:
                # As on the buffered path: a disconnect watcher that raised
                # instead of reporting a disconnect must propagate, rather than
                # abandon a request whose client is in fact still waiting.
                disconnect_task.result()
                logger.debug("Client disconnected before the backend stream for {} opened", agent_id)
                return PlainTextResponse("Client disconnected", status_code=499)
            backend_response = handoff_task.result()
        except (httpx2.ConnectError, httpx2.RemoteProtocolError, httpx2.ReadError) as e:
            # All three mean the same thing here, because ``send(stream=True)``
            # returns as soon as the response headers are in: the backend never
            # answered. Typical when the system interface died between the SSH
            # tunnel accepting the unix-socket connection and the channel-open
            # completing -- and which exception carries it is the platform's
            # choice, not a distinction about the backend. A peer that closes a
            # socket still holding the unread request is a clean EOF on macOS
            # (``RemoteProtocolError``) and an RST on Linux (``ReadError``).
            return _connect_failure_response(
                request, e, agent_id, backend_url, envelope_writer, is_tunneled, was_backend_refused
            )
        except httpx2.PoolTimeout as e:
            # PoolTimeout fires while waiting to check out a pooled connection,
            # before the backend is ever dialed: the proxy's own pool is
            # exhausted (e.g. by leaked streaming responses), and the backend's
            # health is unknown. POOL_EXHAUSTED says exactly that, so a consumer
            # does not read a proxy of its own that ran out of slots as evidence
            # against the backend.
            logger.warning("Exhausted the proxy connection pool for {} at {}: {}", agent_id, backend_url, e)
            _emit_backend_failure(
                envelope_writer, agent_id, SystemInterfaceBackendFailureReason.POOL_EXHAUSTED, None, e
            )
            return _proxy_answer_response(
                request,
                504,
                "Proxy connection pool exhausted",
                ProxyAnswerReason.POOL_EXHAUSTED,
                is_request_sent=False,
            )
        except httpx2.TimeoutException as e:
            # A wedged-but-listening backend produces a TimeoutException
            # rather than ConnectError. Surface this as CONNECT_ERROR so a
            # consumer still treats the agent as failing, matching the
            # behaviour for a backend that returns a 504.
            logger.warning("Timed out reaching the backend for {} at {}: {}", agent_id, backend_url, e)
            _emit_backend_failure(
                envelope_writer, agent_id, SystemInterfaceBackendFailureReason.CONNECT_ERROR, None, e
            )
            return _proxy_answer_response(
                request,
                504,
                "Backend stream timed out",
                ProxyAnswerReason.TIMED_OUT,
                is_request_sent=_was_request_sent(e, was_backend_refused),
            )
        finally:
            # Cancelling the loser is what releases its resources; a no-op on
            # whichever task already finished, so the success path leaves
            # ``handoff_task`` (and the ``backend_response`` it produced) alone.
            # Cancelled here rather than after the race because ``asyncio.wait``,
            # unlike ``gather``, leaves both running if this handler is itself
            # cancelled (server shutdown).
            handoff_task.cancel()
            disconnect_task.cancel()

        if disconnect_task in done:
            # Both finished in the same wait, so the client is gone *and* the
            # stream is open. Handing the stream on would strand it: hypercorn
            # queues exactly one ``http.disconnect`` and the wait above consumed
            # it, so starlette's own watcher never fires, and a write to a
            # connection asyncio has already lost is discarded rather than
            # failing or blocking, so the stall guard never trips either.
            # Nothing would then end a response the backend does not end.
            try:
                # As above: a disconnect watcher that raised instead of
                # reporting a disconnect must propagate. Either way the stream
                # is closed here, so its pooled slot is released.
                disconnect_task.result()
            finally:
                await backend_response.aclose()
            logger.debug("Client disconnected as the backend stream for {} opened", agent_id)
            return PlainTextResponse("Client disconnected", status_code=499)

        if is_shell_target and 200 <= backend_response.status_code < 300:
            _emit_backend_answered(envelope_writer, answered_envelope_limiter, agent_id, backend_response.status_code)

        # Closing the backend is the response's job, not this generator's: see
        # ``_StallGuardedStreamingResponse.stream_response``.
        async def _stream() -> AsyncGenerator[bytes, None]:
            try:
                async for chunk in backend_response.aiter_bytes():
                    yield chunk
            except (httpx2.ReadError, httpx2.RemoteProtocolError, httpx2.TimeoutException) as e:
                logger.warning("Backend SSE stream failed for {}: {}", request.url.path, e)
                _emit_backend_failure(envelope_writer, agent_id, SystemInterfaceBackendFailureReason.SSE_EOF, None, e)

        media_type = backend_response.headers.get("content-type", "text/event-stream")
        return _StallGuardedStreamingResponse(
            body_generator=_stream(),
            close_backend=backend_response.aclose,
            agent_id=agent_id,
            status_code=backend_response.status_code,
            media_type=media_type,
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
            send_timeout_seconds=_SSE_CLIENT_WRITE_TIMEOUT_SECONDS,
        )

    # The stall notice fires *without* cancelling: a backend that is merely
    # slow (a user app's own long-running endpoint) stays in flight, while a
    # genuinely wedged one still gets enrolled for probing at the 30s mark.
    stall_notice = _schedule_stall_notice(envelope_writer, agent_id, stall_notice_seconds)
    backend_request = http_client.build_request(method=request.method, url=url, headers=headers, content=body)
    # The backend's bytes reach the client as encoded, so the backend is offered
    # only the encodings the client itself accepts, not the HTTP library's own.
    if "accept-encoding" not in request.headers:
        backend_request.headers.pop("accept-encoding", None)
    # What ends the request is the client giving up, not a clock: race the
    # backend against the disconnect so an abandoned request releases its
    # pooled connection (and, for a remote agent, the SSH channel and relay
    # thread behind it) as soon as nobody is waiting for it.
    backend_task = asyncio.create_task(_send_and_buffer_backend_response(http_client, backend_request, stall_notice))
    disconnect_task = asyncio.create_task(_wait_for_client_disconnect(request))
    try:
        done, _pending = await asyncio.wait({backend_task, disconnect_task}, return_when=asyncio.FIRST_COMPLETED)
        # A backend that finished at all is in ``done``, even if it lost the
        # race by a hair: ``asyncio.wait`` partitions on ``done()`` right before
        # returning and nothing runs between that and here, so it reports every
        # task that finished before its waiter resumed. Missing from ``done``
        # therefore means still in flight, and its outcome below is the only
        # one there is to read.
        if backend_task not in done:
            # Finishing is not the same as reporting a disconnect: if reading
            # the ASGI channel raised instead, that must propagate rather than
            # abandon a request whose client is in fact still waiting.
            disconnect_task.result()
            # Nothing reads this response -- the socket is already closed -- so
            # it exists only to end the ASGI exchange. No envelope either: a
            # client that gave up is evidence about the client, not the backend.
            logger.debug("Client disconnected before the backend for {} answered at {}", agent_id, backend_url)
            return PlainTextResponse("Client disconnected", status_code=499)
        backend_answer = backend_task.result()
    except (httpx2.ConnectError, httpx2.RemoteProtocolError, httpx2.ReadError) as e:
        # System interface may not yet be listening, or it may have closed the
        # connection before sending headers (typical during startup). Surface
        # a 503 (and the failure envelope below) so a consumer can react (e.g.
        # navigate the user to its recovery UI); non-HTML callers can interpret
        # the 503 programmatically.
        #
        # ``ReadError`` belongs here rather than with the mid-response failure
        # below because the read that produces one is the read of the headers:
        # a peer that closes a socket still holding the unread request is a
        # clean EOF on macOS (``RemoteProtocolError``) and an RST on Linux
        # (``ReadError``). Which one arrives is the platform's choice, not a
        # distinction about the backend.
        return _connect_failure_response(
            request, e, agent_id, backend_url, envelope_writer, is_tunneled, was_backend_refused
        )
    except _BackendBodyError as e:
        # The headers arrived and the body did not finish before the client was
        # sent anything, so the backend was reachable and answered -- a
        # mid-response failure (same shape as SSE_EOF on the streaming path),
        # not a connect-time one. Hence warning: unlike a connect failure, a
        # backend that is merely still starting does not produce this.
        logger.warning("Lost the backend connection for {} at {}: {}", agent_id, backend_url, e)
        _emit_backend_failure(envelope_writer, agent_id, SystemInterfaceBackendFailureReason.SSE_EOF, None, e)
        return _proxy_answer_response(
            request,
            502,
            "Backend connection lost",
            ProxyAnswerReason.CONNECTION_LOST,
            is_request_sent=True,
        )
    except httpx2.PoolTimeout as e:
        # Same distinction as the SSE branch above: the proxy's own pool is
        # exhausted and the backend was never dialed.
        logger.warning("Exhausted the proxy connection pool for {} at {}: {}", agent_id, backend_url, e)
        _emit_backend_failure(envelope_writer, agent_id, SystemInterfaceBackendFailureReason.POOL_EXHAUSTED, None, e)
        return _proxy_answer_response(
            request,
            504,
            "Proxy connection pool exhausted",
            ProxyAnswerReason.POOL_EXHAUSTED,
            is_request_sent=False,
        )
    except httpx2.TimeoutException as e:
        # Either the dial timed out, or the backstop expired on a backend that
        # never answered at all. Both are genuine failures (the stall notice
        # already covers merely-slow), so surface CONNECT_ERROR.
        # Logged at warning while a backend-side connect failure above is not: a
        # backend still starting refuses the connection or closes it, so one
        # that accepted it and then stayed silent is a different condition.
        logger.warning("Timed out reaching the backend for {} at {}: {}", agent_id, backend_url, e)
        _emit_backend_failure(envelope_writer, agent_id, SystemInterfaceBackendFailureReason.CONNECT_ERROR, None, e)
        return _proxy_answer_response(
            request,
            504,
            "Backend timed out",
            ProxyAnswerReason.TIMED_OUT,
            is_request_sent=_was_request_sent(e, was_backend_refused),
        )
    finally:
        stall_notice.cancel()
        # Cancelling the loser is what actually releases the backend
        # connection; a no-op on a task that already finished. Both are
        # cancelled here rather than after the race because ``asyncio.wait``,
        # unlike ``gather``, leaves them running if this handler is itself
        # cancelled (server shutdown).
        backend_task.cancel()
        disconnect_task.cancel()

    if isinstance(backend_answer, _PartialBackendAnswer) and disconnect_task in done:
        # Both finished in the same wait, so the client is gone and the backend
        # is still sending. As on the event-stream path, the wait consumed the
        # one disconnect hypercorn queues, so nothing would end a relay handed
        # on from here before the backend finished sending into nowhere.
        try:
            disconnect_task.result()
        finally:
            await backend_answer.response.aclose()
        logger.debug("Client disconnected as the backend for {} answered at {}", agent_id, backend_url)
        return PlainTextResponse("Client disconnected", status_code=499)

    backend_status_code = backend_answer.response.status_code
    is_answered = 200 <= backend_status_code < 300
    if not is_answered:
        # Any non-2xx response is surfaced as a single ``ERROR_RESPONSE`` signal
        # carrying the status code. The plugin forwards the response unchanged
        # and does not interpret which codes matter -- the consumer decides
        # whether (and how) to react to a given status.
        _emit_backend_failure(
            envelope_writer,
            agent_id,
            SystemInterfaceBackendFailureReason.ERROR_RESPONSE,
            backend_status_code,
        )
    if is_answered and is_shell_target:
        _emit_backend_answered(envelope_writer, answered_envelope_limiter, agent_id, backend_status_code)

    match backend_answer:
        case _WholeBackendAnswer():
            return _build_whole_answer_response(backend_answer, is_head_request=request.method == "HEAD")
        case _PartialBackendAnswer():
            return _build_relayed_answer_response(backend_answer, agent_id, backend_url, envelope_writer)
        case _ as unreachable:
            assert_never(unreachable)


# What ``PoolTimeout`` means, spelled out because it is the one message-less
# exception here whose description is read by a person rather than by a log.
# ``POOL_EXHAUSTED`` is a device-side reason, and the recovery card expands a
# device-side detail verbatim behind "See details" -- so the class-name
# fallback below would put the bare word "PoolTimeout" in front of a user. Every
# other message-less case reaches only the log, where the class name is exactly
# the right amount of detail.
_POOL_TIMEOUT_DESCRIPTION: Final[str] = (
    "Timed out waiting for a free connection in this device's forwarding pool; the machine was never contacted"
)


def _describe_backend_failure_cause(exc: BaseException) -> str:
    """Describe the exception behind a backend failure, for a consumer to show or log.

    Its message, except that several httpx2 exceptions do not carry one: both
    ``ReadError`` and every ``TimeoutException`` stringify empty, which is
    exactly the RST and the stalled read this plugin classifies most carefully.
    Reporting those as an empty string leaves a consumer with the bare category
    name again, so the class name stands in -- the only thing a message-less
    exception still says about itself.
    """
    if isinstance(exc, httpx2.PoolTimeout):
        return _POOL_TIMEOUT_DESCRIPTION
    return str(exc) or type(exc).__name__


def _emit_backend_failure(
    envelope_writer: EnvelopeWriter,
    agent_id: AgentId,
    reason: SystemInterfaceBackendFailureReason,
    status_code: int | None,
    cause: BaseException | None = None,
) -> None:
    """Emit a ``system_interface_backend_failure`` envelope on best-effort basis.

    The plugin never lets envelope-emission errors break a forwarded
    request -- if stdout is gone (parent died) we just log and continue.

    ``cause`` is the exception behind the observation, when there is one. Its
    description crosses the envelope as ``detail`` so a consumer can show the
    user what actually went wrong rather than a category name; the plugin does
    not interpret it. Taking the exception rather than a string is what keeps
    that promise: a caller cannot hand this an empty description, because
    :func:`_describe_backend_failure_cause` is the only thing that renders one.
    """
    try:
        payload = SystemInterfaceBackendFailurePayload(
            agent_id=agent_id,
            reason=reason,
            status_code=status_code,
            detail=None if cause is None else _describe_backend_failure_cause(cause),
        )
        envelope_writer.emit_system_interface_backend_failure(payload)
    except (OSError, ValueError) as e:
        logger.trace("Could not emit system_interface_backend_failure envelope for {}: {}", agent_id, e)


def _emit_backend_answered(
    envelope_writer: EnvelopeWriter,
    answered_envelope_limiter: ForwardRepeatRateLimiter,
    agent_id: AgentId,
    status_code: int | None,
) -> None:
    """Emit a ``system_interface_backend_answered`` envelope, at most once per agent per interval, best-effort.

    Rate-limited for the reason the limiter exists: the event recurs many
    times a second per agent while a page is open, and one per interval
    carries all the information there is.
    """
    if answered_envelope_limiter.suppressed_repeats_if_due(str(agent_id)) is None:
        return
    try:
        payload = SystemInterfaceBackendAnsweredPayload(agent_id=agent_id, status_code=status_code)
        envelope_writer.emit_system_interface_backend_answered(payload)
    except (OSError, ValueError) as e:
        logger.trace("Could not emit system_interface_backend_answered envelope for {}: {}", agent_id, e)


def _proxy_answer_response(
    request: Request,
    status_code: int,
    plain_text: str,
    reason: ProxyAnswerReason,
    is_request_sent: bool,
) -> Response:
    """Answer an agent-origin request the proxy could not hand a backend's answer to.

    A browser gets a page (see :mod:`imbue.mngr_forward.proxy_pages`): a 503 is
    the loading page, which re-attempts the origin in the background and reloads
    once it answers; a 502/504 is the broken-off-connection page, with
    ``plain_text`` behind its "See details". Any other caller gets
    ``plain_text``. Both carry the reason and whether the request reached the
    backend as headers.

    Recovery navigation is driven by a consumer off the per-agent
    ``system_interface_backend_failure`` envelope, not by the plugin, which keeps
    the plugin origin-agnostic.
    """
    headers = {
        PROXY_REASON_HEADER: reason.value,
        REQUEST_SENT_HEADER: "yes" if is_request_sent else "no",
    }
    if "text/html" in request.headers.get("accept", ""):
        page = render_proxy_answer_page(reason, status_code=status_code, details=plain_text)
        return HTMLResponse(content=page, status_code=status_code, headers=headers)
    return PlainTextResponse(plain_text, status_code=status_code, headers=headers)


def _service_unavailable_response(
    request: Request, reason: ProxyAnswerReason, is_request_sent: bool = False
) -> Response:
    """The 503 for a request no backend answered before its response headers."""
    return _proxy_answer_response(request, 503, "Backend not yet available", reason, is_request_sent)


def _was_request_sent(exc: BaseException, was_backend_refused: Callable[[], bool]) -> bool:
    """Whether a request that failed with ``exc`` may have reached the backend.

    False only where the proxy knows it did not: the connection was never made
    (a refused or timed-out dial, no free pool slot), or the agent's host refused
    the channel to the backend's port. Anything later -- the connection dropped
    or went silent after the request was written -- may have been acted on.
    """
    if isinstance(exc, (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)):
        return False
    return not was_backend_refused()


def _connect_failure_response(
    request: Request,
    exc: BaseException,
    agent_id: AgentId,
    backend_url: str,
    envelope_writer: EnvelopeWriter,
    is_tunneled: bool,
    was_backend_refused: Callable[[], bool],
) -> Response:
    """Report a request whose backend never answered, and answer it with the 503 that says why."""
    failure_reason = _connect_failure_reason(exc, is_tunneled, was_backend_refused)
    if failure_reason is SystemInterfaceBackendFailureReason.LOCAL_TUNNEL_REFUSED:
        logger.warning(
            "Refused a connection to the tunnel for {} at {} on this device: {}",
            agent_id,
            backend_url,
            exc,
        )
    else:
        # A workspace that has not finished starting is the expected source of these.
        logger.debug("Failed to reach the backend for {} at {}: {}", agent_id, backend_url, exc)
    _emit_backend_failure(envelope_writer, agent_id, failure_reason, None, exc)
    return _service_unavailable_response(
        request,
        _connect_failure_answer_reason(failure_reason),
        is_request_sent=_was_request_sent(exc, was_backend_refused),
    )


def _connect_failure_answer_reason(failure_reason: SystemInterfaceBackendFailureReason) -> ProxyAnswerReason:
    """The page reason for a request that was dialed and got no response headers."""
    match failure_reason:
        case SystemInterfaceBackendFailureReason.LOCAL_TUNNEL_REFUSED:
            return ProxyAnswerReason.LOCAL_TUNNEL_REFUSED
        case SystemInterfaceBackendFailureReason.BACKEND_NOT_LISTENING:
            return ProxyAnswerReason.NOT_LISTENING
        case SystemInterfaceBackendFailureReason.CONNECT_ERROR:
            return ProxyAnswerReason.NOT_ANSWERING
        case _:
            raise SwitchError(f"{failure_reason} is not a reason a connect failure is classified as")


def _sanitize_next_url(value: str) -> str:
    """Return ``value`` if it is a same-origin path; otherwise ``"/"``.

    A same-origin redirect target must start with a single ``/`` and must
    not start with ``//`` or ``/\\`` -- those forms are protocol-relative
    URLs that browsers interpret as cross-origin, which would let an
    attacker craft ``?next=//evil.com`` to bounce an authenticated user
    off-origin.
    """
    if not value.startswith("/"):
        return "/"
    if value.startswith("//") or value.startswith("/\\"):
        return "/"
    return value


def _handle_subdomain_auth_bridge(
    request: Request,
    host_info: ParsedForwardHost,
    auth_store: AuthStoreInterface,
    use_http2: bool,
) -> Response:
    """Redeem a /goto/ token and set the workspace session cookie.

    The cookie is scoped with ``Domain=agent-<hex>.localhost`` (the parsed
    ``workspace_domain`` of whichever origin the bridge ran on), so a single
    bridge hop authenticates the bare shell origin and every service origin
    (``<name>.agent-<hex>.localhost``) at any depth.
    """
    token = request.query_params.get("token", "")
    next_url = _sanitize_next_url(request.query_params.get("next", "/"))
    signing_key = auth_store.get_signing_key()
    if not verify_subdomain_auth_token(
        token=token, signing_key=signing_key, origin_coordinate=str(host_info.coordinate)
    ):
        if "text/html" in request.headers.get("accept", ""):
            return HTMLResponse(content=render_expired_link_page(next_url), status_code=403)
        return PlainTextResponse(EXPIRED_LINK_PLAIN_TEXT, status_code=403)
    cookie_value = create_session_cookie(signing_key=signing_key)
    response = Response(status_code=302, headers={"Location": next_url})
    _set_forward_session_cookie(
        response,
        cookie_value=cookie_value,
        use_http2=use_http2,
        domain=str(host_info.workspace_domain),
    )
    return response


def _log_unresolved_origin_rate_limited(
    limiter: ForwardRepeatRateLimiter,
    instance_key: AgentInstanceKey,
    origin_label: str | None,
    stream_manager: ForwardStreamManager | None,
) -> None:
    """Log (rate-limited per agent+label) that a request's origin had no backend route.

    This is the only trace the permanent loading-page state leaves on
    the desktop: the 503 response itself is silent, and the UNRESOLVED failure
    envelope is deliberately not enrolled by the health machinery (an agent
    restart routes *through* the forward, so it cannot refill the forward's own
    maps). Without this line, a wedged label map is invisible in every log.
    """
    origin_description = "the bare host origin" if origin_label is None else f"origin label {origin_label!r}"
    suppressed_repeats = limiter.suppressed_repeats_if_due(f"{instance_key}|{origin_label}")
    if suppressed_repeats is not None:
        repeat_suffix = f" ({suppressed_repeats} earlier occurrences suppressed)" if suppressed_repeats > 0 else ""
        stream_suffix = (
            f"; {stream_manager.get_events_stream_status(instance_key).describe()}"
            if stream_manager is not None
            else ""
        )
        logger.warning(
            "Resolved no backend for {} on {}; serving the 503 loading page "
            "(service not registered, or its origin label is not yet mapped){}{}",
            origin_description,
            instance_key,
            stream_suffix,
            repeat_suffix,
        )


def _log_unknown_agent_rate_limited(
    limiter: ForwardRepeatRateLimiter,
    coordinate: str,
    has_completed_initial_discovery: bool,
    is_websocket: bool,
) -> None:
    """Log (rate-limited per coordinate) that a request named an agent discovery does not know.

    The 503 loading page (or, for a WebSocket, the 1013 close) it gets is
    otherwise silent, and with no agent there is nothing to attribute a failure
    envelope to, so this line is its only trace.
    """
    suppressed_repeats = limiter.suppressed_repeats_if_due(f"unknown-agent|{coordinate}")
    if suppressed_repeats is None:
        return
    repeat_suffix = f" ({suppressed_repeats} earlier occurrences suppressed)" if suppressed_repeats > 0 else ""
    discovery_state = (
        "discovery does not list it" if has_completed_initial_discovery else "discovery has not reported yet"
    )
    answer = "closing the WebSocket with 1013" if is_websocket else "serving the 503 loading page"
    logger.warning("Resolved no agent for {}; {} ({}){}", coordinate, answer, discovery_state, repeat_suffix)


async def _handle_workspace_forward_http(
    request: Request,
    host_info: ParsedForwardHost,
    auth_store: AuthStoreInterface,
    resolver: ForwardResolver,
    tunnel_manager: SSHTunnelManager,
    http_client: httpx2.AsyncClient,
    ssh_http_clients: dict[str, httpx2.AsyncClient],
    ssh_http_clients_lock: threading.Lock,
    listen_port: int,
    allow_host_loopback: bool,
    envelope_writer: EnvelopeWriter,
    use_http2: bool,
    stall_notice_seconds: float,
    tunnel_warning_limiter: ForwardRepeatRateLimiter,
    unresolved_warning_limiter: ForwardRepeatRateLimiter,
    answered_envelope_limiter: ForwardRepeatRateLimiter,
    request_headers_reader: RequestHeadersFileReader | None,
    stream_manager: ForwardStreamManager | None,
) -> Response:
    if request.url.path == _SUBDOMAIN_AUTH_PATH:
        return _handle_subdomain_auth_bridge(request, host_info, auth_store, use_http2)

    if not _is_request_signed_in(request):
        return _unauthenticated_subdomain_response(request, listen_port, use_http2, host_info)

    instance_key = resolver.resolve_instance_for_coordinate(str(host_info.coordinate))
    if instance_key is None:
        # No agent to attribute a failure envelope to, so just serve the
        # auto-retrying loader, saying whether discovery has looked yet.
        has_completed_initial_discovery = resolver.has_completed_initial_discovery()
        _log_unknown_agent_rate_limited(
            unresolved_warning_limiter,
            str(host_info.coordinate),
            has_completed_initial_discovery,
            is_websocket=False,
        )
        reason = (
            ProxyAnswerReason.UNKNOWN_AGENT if has_completed_initial_discovery else ProxyAnswerReason.DISCOVERY_PENDING
        )
        return _service_unavailable_response(request, reason)
    # Envelopes and logs carry the bare agent id (the wire contract); resolver
    # lookups use the host-scoped instance key.
    agent_id = instance_key.agent_id

    # CLEANUP: drop this legacy-origin redirect once no persisted browser
    # state (bookmarks, Electron window URLs) predates the agent-keyed
    # origins. A host-coordinate origin is the pre-agent-keying URL shape;
    # HTML navigations move to the canonical agent origin (so browser state
    # accumulates in one place), while non-navigations 404 -- a stale open
    # page heals by reloading onto the canonical origin.
    if host_info.is_legacy_host_coordinate:
        if "text/html" in request.headers.get("accept", "") and request.method in ("GET", "HEAD"):
            scheme = "https" if use_http2 else "http"
            label_prefix = f"{host_info.service_labels}." if host_info.service_labels is not None else ""
            next_path = request.url.path
            if request.url.query:
                next_path = f"{next_path}?{request.url.query}"
            location = f"{scheme}://{label_prefix}{agent_id}.localhost:{listen_port}{next_path}"
            return Response(status_code=301, headers={"Location": location})
        return PlainTextResponse("This origin moved to its agent-keyed URL; reload.", status_code=404)

    # CLEANUP: drop this redirect (with ``_parse_legacy_service_path`` and
    # ``ForwardResolver.is_shell_target``) once no supported workspace predates
    # default-workspace-template's deletion of the ``/service/`` path-prefix
    # proxy (dwt 222b95ef; ``update-self`` clears it per workspace).
    #
    # Old system_interface builds serve service panels at ``/service/<name>/...``
    # on their own origin, behind a service-worker bootstrap whose
    # ``document.cookie`` write the desktop's partitioned content embedding
    # rejects -- so the bootstrap page reloads forever. Send the navigation to
    # the service's own origin instead, where the proxy serves the service
    # directly and no bootstrap is involved. The service name doubles as the
    # origin label: ``resolve_by_origin_label`` falls back to treating an
    # unmapped label as the name itself, which is exactly the label-less legacy
    # registration case. Scoped to navigations that would route to the shell,
    # for services that actually resolve; anything else passes through.
    legacy_service = _parse_legacy_service_path(request.url.path)
    if (
        legacy_service is not None
        and request.headers.get("sec-fetch-mode") == "navigate"
        and resolver.is_shell_target(instance_key, host_info.service_name)
    ):
        legacy_service_name, legacy_remainder_path = legacy_service
        if resolver.resolve(instance_key, legacy_service_name) is not None:
            scheme = "https" if use_http2 else "http"
            next_path = legacy_remainder_path
            if request.url.query:
                next_path = f"{next_path}?{request.url.query}"
            location = f"{scheme}://{legacy_service_name}.{host_info.workspace_domain}:{listen_port}{next_path}"
            return Response(status_code=307, headers={"Location": location})

    if host_info.service_name is None:
        # Bare origin: redirect HTML navigations to the shell service's own
        # label origin, keeping the local grammar identical to a share (where
        # the bare domain cannot be served at all). Non-HTML requests (the
        # workspace readiness probe, assets) fall through to serving the shell
        # directly, so nothing that is not a top-level navigation is disrupted.
        shell_label = resolver.shell_origin_label(instance_key)
        if shell_label is not None and "text/html" in request.headers.get("accept", ""):
            scheme = "https" if use_http2 else "http"
            next_path = request.url.path
            if request.url.query:
                next_path = f"{next_path}?{request.url.query}"
            location = f"{scheme}://{shell_label}.{host_info.workspace_domain}:{listen_port}{next_path}"
            return Response(status_code=302, headers={"Location": location})
        target = resolver.resolve(instance_key)
    else:
        target = resolver.resolve_by_origin_label(instance_key, host_info.service_name)
    if target is None:
        _log_unresolved_origin_rate_limited(
            unresolved_warning_limiter, instance_key, host_info.service_name, stream_manager
        )
        _emit_backend_failure(envelope_writer, agent_id, SystemInterfaceBackendFailureReason.UNRESOLVED, None)
        is_events_stream_down = (
            stream_manager is not None
            and stream_manager.get_events_stream_status(instance_key).running_seconds is None
        )
        return _service_unavailable_response(
            request,
            ProxyAnswerReason.NO_ROUTE_EVENTS_STOPPED if is_events_stream_down else ProxyAnswerReason.NO_ROUTE,
        )

    backend_url = str(target.url)
    try:
        tunnel_client = await asyncio.get_running_loop().run_in_executor(
            None,
            _get_tunnel_http_client,
            tunnel_manager,
            backend_url,
            target.ssh_info,
            ssh_http_clients,
            ssh_http_clients_lock,
        )
    except (SSHTunnelError, paramiko.SSHException, OSError) as e:
        # A stopped container fails here (its SSH endpoint is gone) rather
        # than at the resolver -- the resolver still holds a stale entry. So
        # does trust material this device is missing, which is not about the
        # container at all; ``_tunnel_setup_failure_reason`` reads the phase the
        # tunnel layer tagged to tell the two apart.
        # Emit a backend-failure envelope so a consumer can react (e.g. drive
        # its own recovery UI), and serve the same styled loader as the
        # UNRESOLVED path instead of raw error text.
        suppressed_repeats = tunnel_warning_limiter.suppressed_repeats_if_due(str(agent_id))
        if suppressed_repeats is not None:
            repeat_suffix = f" ({suppressed_repeats} earlier failures suppressed)" if suppressed_repeats > 0 else ""
            logger.warning("SSH tunnel setup failed for {}: {}{}", agent_id, e, repeat_suffix)
        tunnel_failure_reason = _tunnel_setup_failure_reason(e)
        _emit_backend_failure(envelope_writer, agent_id, tunnel_failure_reason, None, e)
        return _service_unavailable_response(
            request,
            ProxyAnswerReason.LOCAL_CONNECTION_FAILED
            if tunnel_failure_reason is SystemInterfaceBackendFailureReason.TUNNEL_SETUP_FAILED
            else ProxyAnswerReason.UNREACHABLE,
        )

    if tunnel_client is None and _is_loopback_url(backend_url) and not allow_host_loopback:
        # A loopback registered URL with no SSH tunnel is what a stopped
        # container looks like once discovery drops its SSH info: there is
        # nothing safe to dial. Treat it exactly like the SSH-tunnel setup
        # failure above -- emit a backend-failure envelope so a consumer can
        # react, and serve the styled loader instead of raw 502 error text.
        # (When allow_host_loopback is set the agent really runs on the host,
        # so that case never reaches here.)
        logger.warning(
            "Refusing to dial host loopback for agent {}: registered URL {} has no SSH tunnel "
            "(pass --allow-host-loopback if the agent really runs on the host).",
            agent_id,
            backend_url,
        )
        _emit_backend_failure(envelope_writer, agent_id, SystemInterfaceBackendFailureReason.CONNECT_ERROR, None)
        return _service_unavailable_response(request, ProxyAnswerReason.UNREACHABLE)

    active_client = tunnel_client or http_client
    return await _forward_workspace_http(
        request=request,
        backend_url=backend_url,
        http_client=active_client,
        agent_id=agent_id,
        envelope_writer=envelope_writer,
        stall_notice_seconds=stall_notice_seconds,
        is_tunneled=tunnel_client is not None,
        # Armed here rather than inside the forward, so the count it compares
        # against is read before the request is dialed.
        was_backend_refused=_snapshot_backend_refusals(tunnel_manager, backend_url, target.ssh_info),
        is_shell_target=resolver.is_shell_target(instance_key, host_info.service_name),
        answered_envelope_limiter=answered_envelope_limiter,
        request_headers=_request_headers_for(request_headers_reader, agent_id),
    )


async def _handle_workspace_forward_websocket(
    websocket: WebSocket,
    host_info: ParsedForwardHost,
    auth_store: AuthStoreInterface,
    resolver: ForwardResolver,
    tunnel_manager: SSHTunnelManager,
    preauth_cookie_value: str | None,
    allow_host_loopback: bool,
    envelope_writer: EnvelopeWriter,
    unresolved_warning_limiter: ForwardRepeatRateLimiter,
    answered_envelope_limiter: ForwardRepeatRateLimiter,
    request_headers_reader: RequestHeadersFileReader | None,
    stream_manager: ForwardStreamManager | None,
) -> None:
    session_cookie_verdict = _classify_presented_session_cookie(
        cookies=websocket.cookies,
        auth_store=auth_store,
        preauth_cookie_value=preauth_cookie_value,
    )
    if session_cookie_verdict == SessionCookieVerdict.INVALID:
        await websocket.close(code=4003, reason="Not authenticated")
        return

    instance_key = resolver.resolve_instance_for_coordinate(str(host_info.coordinate))
    if instance_key is None or host_info.is_legacy_host_coordinate:
        # No resolvable agent yet -- or a legacy host-keyed origin: sockets
        # cannot be redirected, so the page that opened this one heals by
        # reloading onto the canonical agent origin.
        is_unresolved = instance_key is None
        if is_unresolved:
            _log_unknown_agent_rate_limited(
                unresolved_warning_limiter,
                str(host_info.coordinate),
                resolver.has_completed_initial_discovery(),
                is_websocket=True,
            )
        await websocket.close(
            code=1013 if is_unresolved else 4004,
            reason="Backend not yet available" if is_unresolved else "Origin moved to its agent-keyed URL",
        )
        return
    agent_id = instance_key.agent_id

    # A websocket to a service origin routes by its label; to the bare origin
    # it maps to the shell (no redirect -- there is no navigation to redirect).
    if host_info.service_name is None:
        target = resolver.resolve(instance_key)
    else:
        target = resolver.resolve_by_origin_label(instance_key, host_info.service_name)
    if target is None:
        # Mirror the HTTP path: an unresolved backend is a backend failure a
        # consumer must hear about. A loaded SPA whose only live channel is a
        # websocket would otherwise leave minds blind to the dead workspace.
        _log_unresolved_origin_rate_limited(
            unresolved_warning_limiter, instance_key, host_info.service_name, stream_manager
        )
        _emit_backend_failure(envelope_writer, agent_id, SystemInterfaceBackendFailureReason.UNRESOLVED, None)
        await websocket.close(code=1013, reason="Backend not yet available")
        return

    backend_url = str(target.url)
    try:
        tunnel_socket_path = await asyncio.get_running_loop().run_in_executor(
            None,
            _get_tunnel_socket_path,
            tunnel_manager,
            backend_url,
            target.ssh_info,
        )
    except (SSHTunnelError, paramiko.SSHException, OSError) as e:
        logger.debug("SSH tunnel setup failed for WS {}: {}", agent_id, e)
        _emit_backend_failure(envelope_writer, agent_id, _tunnel_setup_failure_reason(e), None, e)
        try:
            await websocket.close(code=1011, reason="SSH tunnel failed")
        except RuntimeError:
            pass
        return

    if tunnel_socket_path is None and _is_loopback_url(backend_url) and not allow_host_loopback:
        logger.warning(
            "Refusing WS to host loopback for agent {}: registered URL {} has no SSH tunnel "
            "(pass --allow-host-loopback if the agent really runs on the host).",
            agent_id,
            backend_url,
        )
        _emit_backend_failure(envelope_writer, agent_id, SystemInterfaceBackendFailureReason.CONNECT_ERROR, None)
        try:
            await websocket.close(code=1013, reason=_WS_CLOSE_REASON_LOOPBACK_REFUSED)
        except RuntimeError:
            pass
        return

    # Armed before the backend socket is opened, so the refusal count it
    # compares against predates this connection's own channel open.
    was_backend_refused = _snapshot_backend_refusals(tunnel_manager, backend_url, target.ssh_info)

    ws_backend = backend_url.replace("http://", "ws://").replace("https://", "wss://").rstrip("/")
    path = websocket.url.path.lstrip("/")
    ws_url = f"{ws_backend}/{path}" if path else ws_backend + "/"
    if websocket.url.query:
        ws_url = f"{ws_url}?{websocket.url.query}"

    client_subprotocol_header = websocket.headers.get("sec-websocket-protocol")
    subprotocols: list[str] = []
    if client_subprotocol_header:
        subprotocols = [s.strip() for s in client_subprotocol_header.split(",")]

    # The except below spans the whole relay, not just the handshake, so it has
    # to know which side of the handshake a failure came from: the refusal count
    # answers "was this connection's own channel open refused?", and it stops
    # meaning that the moment the connection exists and the count is free to
    # move for other requests.
    is_backend_connected = False
    try:
        backend_ws_conn = _connect_backend_websocket(
            ws_url=ws_url,
            subprotocols=subprotocols,
            tunnel_socket_path=tunnel_socket_path,
            request_headers=_request_headers_for(request_headers_reader, agent_id),
        )
        async with backend_ws_conn as backend_ws:
            is_backend_connected = True
            await websocket.accept(subprotocol=backend_ws.subprotocol)
            logger.info("WS forward established for {} path={}", agent_id, websocket.url.path)
            if resolver.is_shell_target(instance_key, host_info.service_name):
                _emit_backend_answered(envelope_writer, answered_envelope_limiter, agent_id, None)
            client_to_backend = asyncio.create_task(
                _forward_client_to_backend(client_websocket=websocket, backend_ws=backend_ws)
            )
            backend_to_client = asyncio.create_task(
                _forward_backend_to_client(client_websocket=websocket, backend_ws=backend_ws, agent_id=agent_id)
            )
            # Race the two legs instead of awaiting both: when the backend leg
            # dies, the client->backend task would otherwise keep blocking on a
            # send-quiet client (the system interface's /api/ws sends nothing
            # after registration), leaving the client's socket half-open
            # forever -- the browser never learns the backend is gone and
            # silently stops receiving all real-time updates.
            try:
                done, pending = await asyncio.wait(
                    {client_to_backend, backend_to_client},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                # asyncio.wait, unlike gather, does not cancel the awaited
                # tasks if this coroutine is itself cancelled (e.g. at server
                # shutdown), so cancel both here; the relay tasks must not
                # outlive the handler. A no-op on tasks that already finished.
                client_to_backend.cancel()
                backend_to_client.cancel()
            # return_exceptions captures the pending task's expected
            # CancelledError while still re-raising a cancellation of this
            # handler itself; anything else the task raised during teardown is
            # unexpected and must at least be logged.
            pending_results = await asyncio.gather(*pending, return_exceptions=True)
            for pending_result in pending_results:
                if isinstance(pending_result, BaseException) and not isinstance(
                    pending_result, asyncio.CancelledError
                ):
                    logger.warning("WS relay task for {} raised during teardown: {!r}", agent_id, pending_result)
            first_ended = "client" if client_to_backend in done else "backend"
            for task in done:
                # The relay helpers swallow all expected disconnect errors
                # themselves, so anything raised here is an unexpected bug and
                # must propagate instead of being dropped with the task object.
                task.result()
        # Close the client leg explicitly so the browser observes the close and
        # reconnects. A no-op if the client already disconnected.
        if websocket.client_state == WebSocketState.CONNECTED:
            try:
                await websocket.close(code=1011, reason="Backend WebSocket closed")
            except RuntimeError:
                pass
        logger.info("WS forward ended for {} path={} ({} leg ended first)", agent_id, websocket.url.path, first_ended)
    except (
        ConnectionRefusedError,
        OSError,
        TimeoutError,
        SSHTunnelError,
        paramiko.SSHException,
        # A backend that dies part-way through the opening handshake surfaces as
        # ``InvalidHandshake``, which descends from ``WebSocketException`` rather
        # than ``OSError``. Caught at ``InvalidHandshake`` so a backend serving
        # the loader page instead of a 101 (``InvalidStatus``) lands here too,
        # but deliberately NOT at the wider ``WebSocketException``:
        # ``ConnectionClosed`` names a failure during relaying, which the block
        # above must keep propagating.
        websockets.exceptions.InvalidHandshake,
    ) as connection_error:
        # A failure after the backend answered is a mid-connection failure, and
        # says nothing about the inner port: this connection's own channel open
        # succeeded, so any refusal the count has picked up since belongs to
        # some other request. Only a handshake that never completed can be read
        # against the count.
        reason = (
            SystemInterfaceBackendFailureReason.CONNECT_ERROR
            if is_backend_connected
            else _connect_failure_reason(connection_error, tunnel_socket_path is not None, was_backend_refused)
        )
        if reason is SystemInterfaceBackendFailureReason.LOCAL_TUNNEL_REFUSED:
            logger.warning(
                "Refused a WS connection to the tunnel for {} on this device: {}",
                agent_id,
                connection_error,
            )
        else:
            logger.debug("Backend WS connection failed for {}: {}", agent_id, connection_error)
        _emit_backend_failure(envelope_writer, agent_id, reason, None, connection_error)
        try:
            await websocket.close(code=1011, reason="Backend connection failed")
        except RuntimeError:
            pass


def _handle_login(
    one_time_code: str,
    request: Request,
    env: Environment,
) -> Response:
    if _is_request_signed_in(request):
        return Response(status_code=307, headers={"Location": "/"})
    if not one_time_code or not one_time_code.strip():
        html = _render_auth_error_page(env, message="This login code is invalid or has already been used.")
        return HTMLResponse(content=html, status_code=403)
    code = OneTimeCode(one_time_code)
    html = _render_login_redirect_page(env, code)
    return HTMLResponse(content=html)


def _handle_authenticate(
    one_time_code: str,
    auth_store: AuthStoreInterface,
    env: Environment,
    use_http2: bool,
) -> Response:
    if not one_time_code or not one_time_code.strip():
        html = _render_auth_error_page(env, message="This login code is invalid or has already been used.")
        return HTMLResponse(content=html, status_code=403)
    code = OneTimeCode(one_time_code)
    is_valid = auth_store.validate_and_consume_code(code=code)
    if not is_valid:
        html = _render_auth_error_page(env, message="This login code is invalid or has already been used.")
        return HTMLResponse(content=html, status_code=403)
    signing_key = auth_store.get_signing_key()
    cookie_value = create_session_cookie(signing_key=signing_key)
    response = Response(status_code=307, headers={"Location": "/"})
    _set_forward_session_cookie(response, cookie_value=cookie_value, use_http2=use_http2)
    return response


def _handle_browser_bridge(
    request: Request,
    auth_store: AuthStoreInterface,
    browser_bridge_token: str | None,
    use_http2: bool,
) -> Response:
    """Redeem the spawn-time browser-bridge token and set the bare-origin cookie.

    A host application (minds) that spawned the plugin with
    ``--browser-bridge-token`` 302s an already-authenticated browser here so
    it obtains a bare-origin plugin session without consuming an OTP -- the
    browser twin of the Electron shell's programmatic preauth cookie
    injection. The token compare is constant-time; when the flag was never
    passed the route does not exist (404).
    """
    if browser_bridge_token is None:
        return Response(status_code=404)
    token = request.query_params.get("token", "")
    # Compare bytes: compare_digest raises TypeError on non-ASCII str, and the
    # token comes straight from the query string.
    if not token or not secrets.compare_digest(token.encode("utf-8"), browser_bridge_token.encode("utf-8")):
        return PlainTextResponse("Invalid browser bridge token", status_code=403)
    next_url = _sanitize_next_url(request.query_params.get("next", "/"))
    signing_key = auth_store.get_signing_key()
    cookie_value = create_session_cookie(signing_key=signing_key)
    response = Response(status_code=302, headers={"Location": next_url})
    _set_forward_session_cookie(response, cookie_value=cookie_value, use_http2=use_http2)
    return response


def _handle_debug_index(
    request: Request,
    resolver: ForwardResolver,
    env: Environment,
    listen_port: int,
) -> Response:
    if not _is_request_signed_in(request):
        html = _render_login_page(env)
        return HTMLResponse(content=html)
    agents = []
    for instance_key in resolver.list_known_agent_instances():
        agent_id = instance_key.agent_id
        host_id = str(instance_key.host_id)
        target = resolver.resolve(instance_key)
        if target is None:
            agents.append(
                {
                    "agent_id": str(agent_id),
                    "host_id": host_id,
                    "is_unresolved": True,
                    "reason": "(no service URL yet)",
                }
            )
        else:
            agents.append({"agent_id": str(agent_id), "host_id": host_id, "is_unresolved": False, "reason": ""})
    html = _render_index_page(env, agents=agents, port=listen_port)
    return HTMLResponse(content=html)


def _handle_goto_workspace(
    coordinate: str,
    request: Request,
    auth_store: AuthStoreInterface,
    listen_port: int,
    use_http2: bool,
    resolver: ForwardResolver,
) -> Response:
    if not _is_request_signed_in(request):
        return Response(status_code=302, headers={"Location": "/"})
    # Typed ids alone are too lax for a value interpolated into the redirect
    # hostname (``int(hex, 16)`` accepts newlines / underscores / ``0x`` and
    # preserves case, which the lowercased subdomain parse then never matches),
    # so require the exact 32-hex coordinate shapes the subdomain pattern routes.
    normalized_coordinate = coordinate.lower()
    if _GOTO_COORDINATE_PATTERN.fullmatch(normalized_coordinate) is None:
        return Response(status_code=404)
    # Canonicalize a legacy host coordinate (a persisted pre-agent-keying URL)
    # to the agent origin when the agent is resolvable; an unresolvable one
    # falls through unchanged so the origin handler serves its loader.
    if normalized_coordinate.startswith("host-"):
        resolved_instance = resolver.resolve_instance_for_coordinate(normalized_coordinate)
        if resolved_instance is not None:
            normalized_coordinate = str(resolved_instance.agent_id)
    # An optional ``service`` carries the dotted label chain of the origin
    # that bounced here (e.g. ``svc`` or ``sub.svc``) so the bridge -- and
    # its final redirect -- run on that exact origin. Only the LAST label is a
    # service name; deeper labels are that service's own sub-origin space,
    # which FORWARD_SUBDOMAIN_PATTERN routes with the looser hostname-label
    # charset (a sub-origin like ``a--b`` must bounce back to its own origin,
    # not 404 mid-login). Anything outside either rule is a crafted URL.
    service_param = request.query_params.get("service", "")
    service_host_prefix = ""
    if service_param:
        *sub_origin_labels, service_label = service_param.split(".")
        if any(_SUB_ORIGIN_LABEL_PATTERN.fullmatch(label) is None for label in sub_origin_labels):
            return Response(status_code=404)
        try:
            validated_service = ServiceLabel(service_label)
        except ValueError:
            return Response(status_code=404)
        service_host_prefix = ".".join([*sub_origin_labels, str(validated_service)]) + "."
    signing_key = auth_store.get_signing_key()
    token = create_subdomain_auth_token(signing_key=signing_key, origin_coordinate=normalized_coordinate)
    next_url = _sanitize_next_url(request.query_params.get("next", "/"))
    encoded_next = quote(next_url, safe="")
    scheme = "https" if use_http2 else "http"
    location = (
        f"{scheme}://{service_host_prefix}{normalized_coordinate}.localhost:{listen_port}"
        f"{_SUBDOMAIN_AUTH_PATH}?token={token}&next={encoded_next}"
    )
    return Response(status_code=302, headers={"Location": location})


@asynccontextmanager
async def _managed_lifespan(
    inner_app: FastAPI,
    on_listening: Callable[[], None] | None,
) -> AsyncGenerator[None, None]:
    # Load the signing key eagerly so a corrupt or unreadable key file fails the
    # process at startup rather than on the first request that needs it: an empty
    # or unreadable file raises here, and a missing one is minted once (the key is
    # never silently re-minted afterward).
    inner_app.state.auth_store.get_signing_key()
    inner_app.state.http_client = httpx2.AsyncClient(
        follow_redirects=False, timeout=_PROXY_TIMEOUT, limits=_PROXY_POOL_LIMITS
    )
    # Per-tunnel httpx2 clients are cached here so they outlive a single request
    # and their connection pools are reused. Lifespan teardown aclose's them
    # all; without this every request to a remote agent would leak a fresh
    # AsyncClient + AsyncHTTPTransport. The lock guards the cache's
    # check-then-set against concurrent executor threads (the cache lookup
    # runs via run_in_executor) so two concurrent requests to the same
    # backend don't both construct + insert their own AsyncClient and
    # orphan one of them.
    inner_app.state.ssh_http_clients = {}
    inner_app.state.ssh_http_clients_lock = threading.Lock()
    if on_listening is not None:
        try:
            on_listening()
        except (OSError, RuntimeError) as e:
            logger.warning("on_listening callback failed: {}", e)
    try:
        yield
    finally:
        for ssh_client in inner_app.state.ssh_http_clients.values():
            try:
                await ssh_client.aclose()
            except (OSError, RuntimeError) as e:
                logger.trace("Error closing per-tunnel httpx2 client: {}", e)
        inner_app.state.ssh_http_clients.clear()
        await inner_app.state.http_client.aclose()


def _is_default_service_origin(resolver: ForwardResolver, host_info: ParsedForwardHost) -> bool:
    """Whether an agent origin is one its agent's default service is served on.

    The bare agent origin always is, known agent or not. A label origin is
    when its label names the default service, which nothing says until the
    agent is known and its labels are reported.
    """
    if host_info.service_name is None:
        return isinstance(resolver.strategy, ForwardServiceStrategy)
    instance_key = resolver.resolve_instance_for_coordinate(str(host_info.coordinate))
    if instance_key is None:
        return False
    return resolver.is_shell_target(instance_key, host_info.service_name)


def create_forward_app(
    auth_store: AuthStoreInterface,
    resolver: ForwardResolver,
    tunnel_manager: SSHTunnelManager,
    envelope_writer: EnvelopeWriter,
    listen_host: str,
    listen_port: int,
    preauth_cookie_value: str | None = None,
    on_listening: Callable[[], None] | None = None,
    allow_host_loopback: bool = False,
    use_http2: bool = False,
    browser_bridge_token: str | None = None,
    embedder_origins: tuple[EmbedderOrigin, ...] = (),
    is_default_service_origin_isolated: bool = False,
    stall_notice_seconds: float = _STALL_NOTICE_SECONDS,
    request_headers_reader: RequestHeadersFileReader | None = None,
    stream_manager: ForwardStreamManager | None = None,
) -> FastAPI:
    """Create the FastAPI app for ``mngr forward``.

    ``allow_host_loopback`` opts the proxy in to dialing host loopback when an
    agent's registered URL is loopback and no SSH tunnel exists. The default
    of ``False`` is the safe one: any non-DEV agent whose SSH info hasn't
    been published gets a 502 instead of silently serving whatever else is
    bound on the host's loopback at the registered port. Pass ``True`` only
    for setups that intentionally run agents directly on the host (the
    legacy ``LaunchMode.DEV`` flow).

    ``stall_notice_seconds`` is how long a backend may go without answering a
    buffered request before an advisory ``STALLED`` envelope is emitted (the
    SSE path arms no such timer -- it still fails outright at its own read
    budget). It never abandons the request: what ends one is its client
    disconnecting, behind which ``_PROXY_BACKSTOP_TIMEOUT_SECONDS`` bounds only
    how long the backend may stay silent, not the request as a whole.

    ``use_http2`` reflects whether the server terminates TLS (and negotiates
    HTTP/2); when set, the client-facing URLs this app constructs use
    ``https``/``wss`` and its session cookie is marked ``Secure``. It does not
    itself enable TLS -- the serve path does -- but the two must agree so the
    URLs the browser is told to visit match the scheme the socket speaks.

    ``browser_bridge_token`` enables the ``/_bridge`` route (see
    ``_handle_browser_bridge``); ``embedder_origins`` extends the
    ``frame-ancestors`` policy appended to every proxied workspace response
    beyond the default 'self' + workspace-family deny-external posture.

    ``is_default_service_origin_isolated`` adds ``Origin-Agent-Cluster: ?1`` to
    every response on an origin the agent's default service is served on (see
    :mod:`imbue.mngr_forward.embedding`).

    ``request_headers_reader`` serves the per-agent headers a host application
    lists in its request-headers file (``--request-headers-file``): on every
    forwarded request and WebSocket handshake the names the file mentions are
    stripped and the agent's entry (or the ``"*"`` default) is set. Without a
    reader, requests are forwarded with their headers untouched.

    ``stream_manager`` owns the per-agent events streams that feed the
    resolver's service maps. Given one, the warning for an origin that resolves
    to no backend names the state of that agent's stream; without one
    (``--no-observe``) the miss is logged without it.
    """
    env = _build_jinja_env()
    tunnel_warning_limiter = ForwardRepeatRateLimiter()
    unresolved_warning_limiter = ForwardRepeatRateLimiter()
    answered_envelope_limiter = ForwardRepeatRateLimiter(interval_seconds=_BACKEND_ANSWERED_ENVELOPE_INTERVAL_SECONDS)

    app = FastAPI(
        title="mngr forward",
        lifespan=lambda inner: _managed_lifespan(inner, on_listening),
    )
    app.state.auth_store = auth_store
    app.state.resolver = resolver
    app.state.tunnel_manager = tunnel_manager
    app.state.envelope_writer = envelope_writer
    app.state.listen_host = listen_host
    app.state.listen_port = listen_port
    app.state.preauth_cookie_value = preauth_cookie_value
    app.state.allow_host_loopback = allow_host_loopback
    app.state.use_http2 = use_http2

    @app.middleware("http")
    async def _subdomain_routing_middleware(request: Request, call_next: Any) -> Response:
        session_cookie_verdict = _classify_presented_session_cookie(
            cookies=request.cookies,
            auth_store=auth_store,
            preauth_cookie_value=preauth_cookie_value,
        )
        request.state.session_cookie_verdict = session_cookie_verdict
        host_header = request.headers.get("host", "")
        host_info = parse_forward_host(host_header)
        if host_info is None:
            bare_origin_response = await call_next(request)
            _renew_signed_session_cookie(
                bare_origin_response, session_cookie_verdict, auth_store, use_http2, domain=None
            )
            return bare_origin_response
        response = await _handle_workspace_forward_http(
            request=request,
            host_info=host_info,
            auth_store=auth_store,
            resolver=resolver,
            tunnel_manager=tunnel_manager,
            http_client=app.state.http_client,
            ssh_http_clients=app.state.ssh_http_clients,
            ssh_http_clients_lock=app.state.ssh_http_clients_lock,
            listen_port=listen_port,
            allow_host_loopback=allow_host_loopback,
            envelope_writer=envelope_writer,
            use_http2=use_http2,
            stall_notice_seconds=stall_notice_seconds,
            tunnel_warning_limiter=tunnel_warning_limiter,
            unresolved_warning_limiter=unresolved_warning_limiter,
            answered_envelope_limiter=answered_envelope_limiter,
            request_headers_reader=request_headers_reader,
            stream_manager=stream_manager,
        )
        _renew_signed_session_cookie(
            response, session_cookie_verdict, auth_store, use_http2, domain=str(host_info.workspace_domain)
        )
        # The proxy owns embedding policy for every workspace origin: APPEND a
        # frame-ancestors CSP header (never modify what the service sent --
        # multiple CSP headers compose by intersection). Like the session
        # renewal above, this only adds a response header.
        response.headers.append(
            "content-security-policy",
            build_frame_ancestors_policy(
                host_info=host_info,
                listen_port=listen_port,
                use_http2=use_http2,
                embedder_origins=embedder_origins,
            ),
        )
        if (
            is_default_service_origin_isolated
            and ORIGIN_AGENT_CLUSTER_HEADER not in response.headers
            and _is_default_service_origin(resolver, host_info)
        ):
            response.headers[ORIGIN_AGENT_CLUSTER_HEADER] = ORIGIN_KEYED_AGENT_CLUSTER
        return response

    @app.get("/login")
    def _login(one_time_code: str, request: Request) -> Response:
        return _handle_login(
            one_time_code=one_time_code,
            request=request,
            env=env,
        )

    @app.get("/authenticate")
    def _authenticate(one_time_code: str) -> Response:
        return _handle_authenticate(
            one_time_code=one_time_code,
            auth_store=auth_store,
            env=env,
            use_http2=use_http2,
        )

    @app.get("/")
    def _index(request: Request) -> Response:
        return _handle_debug_index(
            request=request,
            resolver=resolver,
            env=env,
            listen_port=listen_port,
        )

    @app.get(BROWSER_BRIDGE_PATH)
    def _browser_bridge(request: Request) -> Response:
        return _handle_browser_bridge(
            request=request,
            auth_store=auth_store,
            browser_bridge_token=browser_bridge_token,
            use_http2=use_http2,
        )

    @app.get("/goto/{coordinate}/")
    @app.get("/goto/{coordinate}")
    def _goto(coordinate: str, request: Request) -> Response:
        return _handle_goto_workspace(
            coordinate=coordinate,
            request=request,
            auth_store=auth_store,
            listen_port=listen_port,
            use_http2=use_http2,
            resolver=resolver,
        )

    @app.websocket("/{path:path}")
    async def _subdomain_ws(websocket: WebSocket, path: str) -> None:
        del path
        host_header = websocket.headers.get("host", "")
        host_info = parse_forward_host(host_header)
        if host_info is None:
            await websocket.close(code=4004, reason="Unknown host")
            return
        await _handle_workspace_forward_websocket(
            websocket=websocket,
            host_info=host_info,
            auth_store=auth_store,
            resolver=resolver,
            tunnel_manager=tunnel_manager,
            preauth_cookie_value=preauth_cookie_value,
            allow_host_loopback=allow_host_loopback,
            envelope_writer=envelope_writer,
            unresolved_warning_limiter=unresolved_warning_limiter,
            answered_envelope_limiter=answered_envelope_limiter,
            request_headers_reader=request_headers_reader,
            stream_manager=stream_manager,
        )

    return app
