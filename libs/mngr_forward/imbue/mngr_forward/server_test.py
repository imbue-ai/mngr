"""Tests for the FastAPI app: bare-origin and subdomain routing, auth, and forwarding.

These drive the app in process with ``starlette.testclient.TestClient``. Where a
path needs real network I/O, the test stands up a backend on loopback rather than
reaching outside the test process.
"""

import asyncio
import gzip
import io
import json
import logging
import os
import socket as socket_module
import ssl
import struct
import tempfile
import threading
import time
from collections.abc import AsyncGenerator
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import MutableMapping
from contextlib import asynccontextmanager
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from enum import auto
from pathlib import Path
from types import MethodType
from typing import Any
from typing import Final
from urllib.parse import parse_qs
from urllib.parse import urlsplit
from uuid import uuid4

import h2.config
import h2.connection
import h2.errors
import h2.events
import httpx2
import pytest
from fastapi import FastAPI
from hypercorn.protocol.h2 import H2Protocol
from hypercorn.protocol.http_stream import HTTPStream
from itsdangerous import TimestampSigner
from itsdangerous import URLSafeTimedSerializer
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from starlette.requests import Request
from starlette.responses import Response
from starlette.testclient import TestClient
from starlette.types import Message
from starlette.types import Receive
from starlette.types import Scope
from starlette.types import Send
from starlette.websockets import WebSocketDisconnect
from websockets import Subprotocol
from websockets.sync.server import ServerConnection
from websockets.sync.server import serve as ws_serve

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentInstanceKey
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.polling import wait_for
from imbue.mngr_forward.abandoned_streams import _ResponseProgress
from imbue.mngr_forward.auth import FileAuthStore
from imbue.mngr_forward.cli import _BoundedSSLShutdownEventLoop
from imbue.mngr_forward.cli import _bind_listen_socket
from imbue.mngr_forward.cli import _build_hypercorn_config
from imbue.mngr_forward.cli import _run_serve_loop
from imbue.mngr_forward.cookie import _COOKIE_MAX_AGE_SECONDS
from imbue.mngr_forward.cookie import _COOKIE_SALT
from imbue.mngr_forward.cookie import _SESSION_PAYLOAD
from imbue.mngr_forward.cookie import _SUBDOMAIN_AUTH_SALT
from imbue.mngr_forward.cookie import create_session_cookie
from imbue.mngr_forward.cookie import create_subdomain_auth_token
from imbue.mngr_forward.cookie import verify_session_cookie
from imbue.mngr_forward.data_types import ForwardServiceStrategy
from imbue.mngr_forward.data_types import ProxyAnswerReason
from imbue.mngr_forward.embedding import EmbedderOrigin
from imbue.mngr_forward.envelope import EnvelopeWriter
from imbue.mngr_forward.errors import MngrForwardError
from imbue.mngr_forward.primitives import CookieSigningKey
from imbue.mngr_forward.primitives import MNGR_FORWARD_SESSION_COOKIE_NAME
from imbue.mngr_forward.primitives import OneTimeCode
from imbue.mngr_forward.proxy_pages import PROXY_REASON_HEADER
from imbue.mngr_forward.proxy_pages import REQUEST_SENT_HEADER
from imbue.mngr_forward.request_headers import NO_REQUEST_HEADERS
from imbue.mngr_forward.request_headers import RequestHeadersFileReader
from imbue.mngr_forward.resolver import ForwardResolver
from imbue.mngr_forward.server import ForwardRepeatRateLimiter
from imbue.mngr_forward.server import _MAX_TRACKED_RATE_LIMIT_KEYS
from imbue.mngr_forward.server import _PROXY_BACKSTOP_TIMEOUT_SECONDS
from imbue.mngr_forward.server import _PROXY_CONNECT_TIMEOUT_SECONDS
from imbue.mngr_forward.server import _PROXY_POOL_LIMITS
from imbue.mngr_forward.server import _PROXY_TIMEOUT
from imbue.mngr_forward.server import _RELAY_BUFFER_BYTES
from imbue.mngr_forward.server import _SSE_READ_TIMEOUT_SECONDS
from imbue.mngr_forward.server import _STALL_NOTICE_SECONDS
from imbue.mngr_forward.server import _StallGuardedStreamingResponse
from imbue.mngr_forward.server import _TUNNEL_POOL_LIMITS
from imbue.mngr_forward.server import _WS_CLOSE_REASON_LOOPBACK_REFUSED
from imbue.mngr_forward.server import _forward_workspace_http
from imbue.mngr_forward.server import _get_tunnel_http_client
from imbue.mngr_forward.server import _is_local_dial_refusal
from imbue.mngr_forward.server import _is_loopback_url
from imbue.mngr_forward.server import _never_refused
from imbue.mngr_forward.server import _sanitize_next_url
from imbue.mngr_forward.server import _select_ws_receive_payload
from imbue.mngr_forward.server import _was_request_sent
from imbue.mngr_forward.server import create_forward_app
from imbue.mngr_forward.ssh_tunnel import RemoteSSHInfo
from imbue.mngr_forward.ssh_tunnel import SSHTunnelError
from imbue.mngr_forward.ssh_tunnel import SSHTunnelManager
from imbue.mngr_forward.ssh_tunnel import SSHTunnelPhase
from imbue.mngr_forward.ssh_tunnel import _create_short_path_tmpdir
from imbue.mngr_forward.ssh_tunnel import _create_tunnel_listener
from imbue.mngr_forward.stream_manager import ForwardStreamManager
from imbue.mngr_forward.testing import TEST_AGENT_ID_2
from imbue.mngr_forward.testing import TEST_HOST_ID_1
from imbue.mngr_forward.testing import make_in_memory_test_ca
from imbue.mngr_forward.tls import LocalCertificateAuthority

# The workspace host every test agent runs on, and the shared test agent id:
# requests route by the ``agent-<hex>.localhost`` Host header (the canonical
# origin coordinate), and the resolver maps it back to the agent instance.
_TEST_HOST_ID = "host-" + "0123456789abcdef0123456789abcdef"
# A deliberately different hex payload from the host id, so the legacy-origin
# redirect assertions prove a real resolver lookup rather than a prefix swap.
_TEST_AGENT_ID = "agent-" + "feedfacefeedfacefeedfacefeedface"
# A well-formed coordinate that is deliberately *not* a registered agent:
# ``/goto/`` mints a token for any syntactically valid coordinate, so these
# tests need an id the resolver has never heard of.
_UNREGISTERED_HOST_ID: Final = TEST_HOST_ID_1
# The port the proxy is told to listen on, and so the port its origins carry.
_LISTEN_PORT: Final = 18421


class _UnreadBodyMockTransport(httpx2.MockTransport):
    """A ``MockTransport`` whose responses arrive with their bodies unread, as a network transport's do.

    ``httpx2.Response(content=...)`` reads its own body when it is built, which
    no response from the network has done, and the proxy relays the raw body
    that only an unread response still offers. A response built over a stream
    is unread already and comes back as the handler built it.
    """

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await super().handle_async_request(request)
        if not response.is_stream_consumed:
            return response
        return httpx2.Response(response.status_code, headers=response.headers, stream=response.stream)


def _make_test_instance_key() -> AgentInstanceKey:
    """The shared test agent's instance key (the resolver is instance-keyed)."""
    return AgentInstanceKey.build(AgentId(_TEST_AGENT_ID), HostId(_TEST_HOST_ID))


def _register_default_service(resolver: ForwardResolver, service_url: str) -> AgentInstanceKey:
    """Register the shared test agent with one backend on its default service."""
    instance_key = _make_test_instance_key()
    resolver.add_known_agent(instance_key)
    resolver.update_services(instance_key, {"system_interface": service_url}, {})
    return instance_key


def _is_waiting_page(body: str) -> bool:
    """Whether ``body`` is the proxy's own loading page (the 503 a browser is shown)."""
    return "mngr-forward-page-config" in body and '"status": 503' in body


def _agent_origin(
    *labels: str,
    coordinate: str = _TEST_AGENT_ID,
    scheme: str = "http",
    port: int = _LISTEN_PORT,
) -> str:
    """The origin the proxy serves an agent on, under any leading service labels."""
    return f"{scheme}://{''.join(f'{label}.' for label in labels)}{coordinate}.localhost:{port}"


def _make_forward_app(
    data_directory: Path,
    *,
    tunnel_manager: SSHTunnelManager | None = None,
    envelope_output: io.StringIO | None = None,
    listen_port: int = _LISTEN_PORT,
    preauth_cookie_value: str | None = None,
    allow_host_loopback: bool = False,
    use_http2: bool = False,
    browser_bridge_token: str | None = None,
    embedder_origins: tuple[EmbedderOrigin, ...] = (),
    is_default_service_origin_isolated: bool = False,
    stall_notice_seconds: float = _STALL_NOTICE_SECONDS,
    request_headers_reader: RequestHeadersFileReader | None = None,
    is_stream_manager_attached: bool = False,
) -> tuple[FastAPI, FileAuthStore, ForwardResolver]:
    """Build a forward app on this module's shared test wiring.

    The returned resolver knows no agents yet; callers seed it, which the app
    sees because it holds the resolver rather than a copy of its contents. With
    ``is_stream_manager_attached`` the app gets a (never started) stream manager
    over that resolver, as the CLI wires one whenever it observes discovery.
    """
    auth_store = FileAuthStore(data_directory=data_directory)
    resolver = ForwardResolver(strategy=ForwardServiceStrategy(service_name="system_interface"))
    stream_manager = (
        ForwardStreamManager(resolver=resolver, envelope_writer=EnvelopeWriter(output=io.StringIO()))
        if is_stream_manager_attached
        else None
    )
    app = create_forward_app(
        auth_store=auth_store,
        resolver=resolver,
        tunnel_manager=SSHTunnelManager() if tunnel_manager is None else tunnel_manager,
        envelope_writer=EnvelopeWriter(output=io.StringIO() if envelope_output is None else envelope_output),
        listen_host="127.0.0.1",
        listen_port=listen_port,
        preauth_cookie_value=preauth_cookie_value,
        allow_host_loopback=allow_host_loopback,
        use_http2=use_http2,
        browser_bridge_token=browser_bridge_token,
        embedder_origins=embedder_origins,
        is_default_service_origin_isolated=is_default_service_origin_isolated,
        stall_notice_seconds=stall_notice_seconds,
        request_headers_reader=request_headers_reader,
        stream_manager=stream_manager,
    )
    return app, auth_store, resolver


@pytest.fixture
def app_setup(tmp_path: Path) -> Iterator[tuple[TestClient, FileAuthStore, ForwardResolver]]:
    app, auth_store, resolver = _make_forward_app(tmp_path)
    with TestClient(app, follow_redirects=False) as client:
        yield client, auth_store, resolver


@pytest.fixture
def http2_app_setup(tmp_path: Path) -> Iterator[tuple[TestClient, FileAuthStore, ForwardResolver]]:
    """Like ``app_setup`` but with ``use_http2=True``, so client-facing URLs become
    ``https``/``wss`` and the session cookie is marked ``Secure``."""
    app, auth_store, resolver = _make_forward_app(tmp_path, use_http2=True)
    with TestClient(app, follow_redirects=False) as client:
        yield client, auth_store, resolver


@pytest.mark.witnesses("authentication.signed-out-home")
@pytest.mark.witnesses(
    "no-data-without-session",
    partial="witnesses only that a signed-out bare-origin request observes no agent data (which agents the proxy knows about); the 'any byte of any backend response' facet and the every-surface/interleaving quantifier stay open",
)
def test_bare_origin_unauthenticated_returns_login_page(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    client, _store, resolver = app_setup
    # Discover a resolved and an unresolved agent so we can prove the signed-out
    # home page reveals nothing about which agents exist -- neither reaches the
    # response.
    resolved_key = _register_default_service(resolver, "http://stub-backend")
    unresolved_key = AgentInstanceKey.build(
        AgentId("agent-" + "abcdefabcdefabcdefabcdefabcdef12"), HostId("host-" + "fedcba9876543210fedcba9876543210")
    )
    resolver.add_known_agent(unresolved_key)
    response = client.get("/")
    assert response.status_code == 200
    # A sign-in prompt that points the visitor at the login URL printed in the
    # proxy's terminal.
    assert "Sign in" in response.text
    assert "login URL printed in the terminal" in response.text
    # The page reveals nothing about which agents exist: no discovered agent (or
    # its host) leaks into the signed-out response.
    assert str(resolved_key.agent_id) not in response.text
    assert str(resolved_key.host_id) not in response.text
    assert str(unresolved_key.agent_id) not in response.text
    assert str(unresolved_key.host_id) not in response.text
    assert "Discovered agents" not in response.text


def test_login_url_redirect_renders_js_redirect_page(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    client, store, _resolver = app_setup
    code = OneTimeCode("test-code-12345")
    store.add_one_time_code(code=code)
    response = client.get(f"/login?one_time_code={code}")
    assert response.status_code == 200
    # The page is the JS-redirect shim; it must reference /authenticate.
    assert "/authenticate" in response.text


@pytest.mark.witnesses(
    "fetch-never-spends",
    partial="witnesses the login URL -- the only proxy URL that carries a code; the 'every URL is inert' quantifier stays open",
)
def test_fetch_of_login_url_does_not_spend_the_code(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """GETting the login URL renders an inert shim and never consumes the code.

    Spending the code requires executing the sign-in page's script (which hits
    /authenticate). A plain fetch -- even repeated -- must leave the code
    spendable, so software that follows the URL without running its scripts
    cannot consume the code on the user's behalf.
    """
    client, store, _resolver = app_setup
    code = OneTimeCode("fetch-inert-code-1")
    store.add_one_time_code(code=code)
    # Fetch the login URL repeatedly; none of these executes the redirect script.
    for _ in range(3):
        fetched = client.get(f"/login?one_time_code={code}")
        assert fetched.status_code == 200
    # The code was never spent: the authentication step still succeeds and
    # establishes a session.
    authenticated = client.get(f"/authenticate?one_time_code={code}")
    assert authenticated.status_code == 307
    assert MNGR_FORWARD_SESSION_COOKIE_NAME in authenticated.cookies


@pytest.mark.witnesses("authentication.authenticate-sets-session")
@pytest.mark.witnesses("spent-code-refused")
@pytest.mark.witnesses(
    "single-use-codes",
    partial="only the /authenticate re-presentation of a spent code at the HTTP surface, not every interleaving of requests or the /goto path",
)
def test_authenticate_consumes_otp_and_sets_cookie(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    client, store, _resolver = app_setup
    code = OneTimeCode("auth-test-code-1")
    store.add_one_time_code(code=code)
    response = client.get(f"/authenticate?one_time_code={code}")
    # A session cookie is set and the browser is redirected to the bare-origin home page "/".
    assert response.status_code == 307
    assert response.headers["location"] == "/"
    assert MNGR_FORWARD_SESSION_COOKIE_NAME in response.cookies
    # Code is single-use: re-presenting the now-spent code is refused (the step
    # leaves the exact status open) and establishes no session -- the refusal
    # must not hand out a session cookie. Presented by a browser holding no
    # session, so any cookie in the answer would be one the spent code bought.
    client.cookies.clear()
    response2 = client.get(f"/authenticate?one_time_code={code}")
    assert response2.status_code >= 400
    assert MNGR_FORWARD_SESSION_COOKIE_NAME not in response2.cookies
    assert "set-cookie" not in response2.headers


def test_authenticate_cookie_not_secure_without_http2(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """With the flag off the session cookie must NOT be Secure (plain http origin)."""
    client, store, _resolver = app_setup
    code = OneTimeCode("no-http2-cookie-1")
    store.add_one_time_code(code=code)
    response = client.get(f"/authenticate?one_time_code={code}")
    assert response.status_code == 307
    set_cookie = response.headers["set-cookie"]
    assert MNGR_FORWARD_SESSION_COOKIE_NAME in set_cookie
    assert "secure" not in set_cookie.lower()


def test_http2_authenticate_sets_secure_cookie(
    http2_app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """With ``use_http2`` on, the session cookie set by /authenticate is Secure."""
    client, store, _resolver = http2_app_setup
    code = OneTimeCode("http2-cookie-1")
    store.add_one_time_code(code=code)
    response = client.get(f"/authenticate?one_time_code={code}")
    assert response.status_code == 307
    set_cookie = response.headers["set-cookie"]
    assert MNGR_FORWARD_SESSION_COOKIE_NAME in set_cookie
    assert "secure" in set_cookie.lower()


def test_http2_goto_authenticated_redirects_to_https_subdomain(
    http2_app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """With ``use_http2`` on, the /goto bridge sends the browser to an https subdomain URL."""
    client, store, _resolver = http2_app_setup
    cookie = create_session_cookie(store.get_signing_key())
    response = client.get(
        f"/goto/{_UNREGISTERED_HOST_ID}/",
        cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"https://{_UNREGISTERED_HOST_ID}.localhost:18421/_subdomain_auth?token=")


def test_http2_subdomain_unauthenticated_html_redirects_to_https_goto(tmp_path: Path) -> None:
    """With ``use_http2`` on, a stale-cookie subdomain HTML load redirects to the https /goto bridge."""
    listen_port = 18421
    app, _auth_store, resolver = _make_forward_app(tmp_path, listen_port=listen_port, use_http2=True)
    _register_default_service(resolver, "http://stub-backend")
    with TestClient(app, base_url=_agent_origin(scheme="https", port=listen_port), follow_redirects=False) as client:
        response = client.get(
            "/",
            headers={
                "accept": "text/html",
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}=stale-cookie-from-previous-launch",
            },
        )
    assert response.status_code == 302
    assert response.headers["Location"] == f"https://localhost:{listen_port}/goto/{_TEST_AGENT_ID}/?next=%2F"


def test_http2_subdomain_auth_bridge_sets_secure_cookie(tmp_path: Path) -> None:
    """With ``use_http2`` on, the /_subdomain_auth bridge sets a Secure session cookie."""
    app, auth_store, _resolver = _make_forward_app(tmp_path, use_http2=True)
    token = create_subdomain_auth_token(
        signing_key=auth_store.get_signing_key(), origin_coordinate=_UNREGISTERED_HOST_ID
    )
    with TestClient(app, follow_redirects=False) as client:
        response = client.get(
            f"/_subdomain_auth?token={token}&next=/",
            headers={"host": f"{_UNREGISTERED_HOST_ID}.localhost:18421"},
        )
    assert response.status_code == 302
    set_cookie = response.headers["set-cookie"]
    assert MNGR_FORWARD_SESSION_COOKIE_NAME in set_cookie
    assert "secure" in set_cookie.lower()


@pytest.mark.parametrize(
    "route, one_time_code",
    [
        ("/authenticate", "never-issued"),
        # An empty or whitespace-only code must not reach OneTimeCode validation
        # as a 500; the refusal is the same clean 403 an unknown code gets.
        ("/authenticate", ""),
        ("/authenticate", "%20%20%20"),
        ("/login", ""),
    ],
    ids=("unknown", "empty", "whitespace", "empty-on-login"),
)
def test_unusable_one_time_code_is_refused_with_403(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
    route: str,
    one_time_code: str,
) -> None:
    client, _store, _resolver = app_setup
    response = client.get(f"{route}?one_time_code={one_time_code}")
    assert response.status_code == 403


@pytest.mark.witnesses("authentication.fresh-code")
def test_open_fresh_login_url_signs_in(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """Opening a fresh login URL drives the browser through the shim to a signed-in home page."""
    client, store, _resolver = app_setup
    code = OneTimeCode("fresh-login-code-1")
    store.add_one_time_code(code=code)
    # The user starts signed out: the bare-origin home page is the sign-in prompt.
    assert "Sign in" in client.get("/").text
    # Opening the login URL renders the shim whose script navigates to /authenticate.
    login_page = client.get(f"/login?one_time_code={code}")
    assert login_page.status_code == 200
    assert "/authenticate" in login_page.text
    # The script drives the browser to /authenticate, establishing the session and redirecting home.
    authenticated = client.get(f"/authenticate?one_time_code={code}")
    assert authenticated.status_code == 307
    assert authenticated.headers["location"] == "/"
    session_cookie = authenticated.cookies[MNGR_FORWARD_SESSION_COOKIE_NAME]
    # The browser lands signed in on "/": the home page now renders the signed-in view.
    home = client.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: session_cookie})
    assert home.status_code == 200
    assert "Discovered agents" in home.text


@pytest.mark.witnesses("authentication.login-page-inert")
@pytest.mark.witnesses(
    "fetch-never-spends",
    partial="only the login URL is shown inert under fetching, not every URL the proxy hands out",
)
def test_fetching_login_url_spends_no_code(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """Fetching the login URL without running its script sets no session and leaves the code unspent."""
    client, store, _resolver = app_setup
    code = OneTimeCode("inert-login-code-1")
    store.add_one_time_code(code=code)
    response = client.get(f"/login?one_time_code={code}")
    assert response.status_code == 200
    # No code is spent, and the user is still signed out: the fetch sets no session cookie...
    assert MNGR_FORWARD_SESSION_COOKIE_NAME not in response.cookies
    # ...and the home page still shows the sign-in prompt.
    assert "Sign in" in client.get("/").text
    # The code is still unspent: the authentication step can still consume it.
    authenticated = client.get(f"/authenticate?one_time_code={code}")
    assert authenticated.status_code == 307
    assert MNGR_FORWARD_SESSION_COOKIE_NAME in authenticated.cookies


@pytest.mark.witnesses("authentication.already-signed-in")
def test_login_url_while_signed_in_goes_home(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """Opening the login URL while already signed in redirects home without spending the code."""
    client, store, _resolver = app_setup
    code = OneTimeCode("already-signed-in-code-1")
    store.add_one_time_code(code=code)
    session_cookie = create_session_cookie(store.get_signing_key())
    response = client.get(
        f"/login?one_time_code={code}",
        cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: session_cookie},
    )
    # They are redirected to the bare-origin home page "/".
    assert response.status_code == 307
    assert response.headers["location"] == "/"
    # No code is spent: the still-valid code authenticates when finally presented to /authenticate.
    consumed = client.get(f"/authenticate?one_time_code={code}")
    assert consumed.status_code == 307
    assert MNGR_FORWARD_SESSION_COOKIE_NAME in consumed.cookies


@pytest.mark.witnesses("authentication.bad-code-refused")
@pytest.mark.witnesses(
    "single-use-codes",
    partial="only the spent-code refusal via /authenticate, not all interleavings or the /goto path",
)
@pytest.mark.parametrize("code_case", ["no code", "unknown code", "spent code"])
def test_bad_code_refused_without_session(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
    code_case: str,
) -> None:
    """A missing, unknown, or spent code is refused at /authenticate and establishes no session."""
    client, store, _resolver = app_setup
    if code_case == "no code":
        one_time_code = ""
    elif code_case == "unknown code":
        one_time_code = "never-was-issued"
    else:
        code = OneTimeCode("to-be-spent-code-1")
        store.add_one_time_code(code=code)
        first = client.get(f"/authenticate?one_time_code={code}")
        # The code was valid exactly once.
        assert first.status_code == 307
        # The replay comes from a browser holding no session, so any cookie in
        # the answer would be one the spent code bought.
        client.cookies.clear()
        one_time_code = str(code)
    response = client.get(f"/authenticate?one_time_code={one_time_code}")
    # Authentication is refused (the step leaves the exact status open) and no session is established.
    assert response.status_code >= 400
    assert MNGR_FORWARD_SESSION_COOKIE_NAME not in response.cookies


@pytest.mark.witnesses("authentication.lists-known-agents")
def test_bare_origin_authenticated_renders_debug_index(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    client, store, resolver = app_setup
    # Discover two resolved (reachable) agents so we can prove that every one is
    # listed by its agent id and links to its own origin through the goto bridge.
    first_key = _make_test_instance_key()
    second_key = AgentInstanceKey.build(
        AgentId("agent-" + "abcdefabcdefabcdefabcdefabcdef12"), HostId("host-" + "fedcba9876543210fedcba9876543210")
    )
    for instance_key in (first_key, second_key):
        resolver.add_known_agent(instance_key)
        resolver.update_services(instance_key, {"system_interface": "http://stub-backend"}, {})
    cookie = create_session_cookie(store.get_signing_key())
    response = client.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie})
    assert response.status_code == 200
    assert "Discovered agents" in response.text
    # Every discovered agent is listed by its agent id, and each reachable agent
    # links to its own origin through the goto bridge (``/goto/<coordinate>/``).
    for instance_key in (first_key, second_key):
        assert str(instance_key.agent_id) in response.text
        assert f"/goto/{instance_key.host_id}/" in response.text


@pytest.mark.witnesses("authentication.unresolved-still-listed")
def test_bare_origin_authenticated_marks_unresolved_agent(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """A discovered agent whose backend is not yet resolved is still listed, but
    visibly marked as not yet reachable."""
    client, store, resolver = app_setup
    # A known agent with no registered services never resolves, so the index
    # marks it as unresolved.
    instance_key = _make_test_instance_key()
    resolver.add_known_agent(instance_key)
    assert resolver.resolve(instance_key) is None
    cookie = create_session_cookie(store.get_signing_key())
    response = client.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie})
    assert response.status_code == 200
    # The agent is listed by its id...
    assert str(instance_key.agent_id) in response.text
    # ...but its row carries the "unresolved" mark that a reachable agent's does
    # not, so it is visibly marked as not yet reachable.
    assert 'class="unresolved"' in response.text


_SECONDS_PER_DAY: Final[int] = 24 * 60 * 60


def _backdated_signed_value(signing_key: CookieSigningKey, payload: str, salt: str, age_seconds: int) -> str:
    """``payload`` carrying this proxy's valid signature under ``salt``, stamped ``age_seconds`` in the past.

    Backdating the signer's timestamp drives an expiry window without
    controlling the wall clock or waiting.
    """

    class _BackdatedSigner(TimestampSigner):
        def get_timestamp(self) -> int:
            return int(time.time()) - age_seconds

    serializer = URLSafeTimedSerializer(secret_key=signing_key.get_secret_value(), salt=salt, signer=_BackdatedSigner)
    return serializer.dumps(payload)


def _backdated_session_cookie(signing_key: CookieSigningKey, age_seconds: int) -> str:
    return _backdated_signed_value(signing_key, _SESSION_PAYLOAD, _COOKIE_SALT, age_seconds)


@contextmanager
def _make_forward_app_on(data_directory: Path) -> Generator[tuple[TestClient, FileAuthStore], None, None]:
    """Build a proxy app whose signing key lives in ``data_directory``.

    Two calls with the same directory model a stop-and-restart from the same
    state directory (the persisted signing key is reused); two calls with
    different directories model two independent installations.
    """
    app, auth_store, _resolver = _make_forward_app(data_directory)
    with TestClient(app, follow_redirects=False) as client:
        yield client, auth_store


@pytest.mark.witnesses("authentication.survives-restart")
@pytest.mark.witnesses(
    "sessions-unforgeable",
    partial="only the accepted case (a key-signed cookie stays valid across a restart); the invalidation clauses are witnessed by the foreign/tampered/expired tests",
)
def test_session_survives_proxy_restart(tmp_path: Path) -> None:
    """A signed-in browser stays signed in after the proxy restarts from the same
    state directory, and does not have to sign in again."""
    state_dir = tmp_path / "state"
    # Sign in for real on the first proxy process, capturing the cookie the
    # browser would then hold.
    with _make_forward_app_on(state_dir) as (client_a, store_a):
        code = OneTimeCode("restart-code-1")
        store_a.add_one_time_code(code=code)
        auth_response = client_a.get(f"/authenticate?one_time_code={code}")
        assert auth_response.status_code == 307
        session_cookie = auth_response.cookies[MNGR_FORWARD_SESSION_COOKIE_NAME]
    # Stop and start again from the same state directory.
    with _make_forward_app_on(state_dir) as (client_b, _store_b):
        # The pre-restart cookie is presented as-is: no OTP is issued or consumed,
        # so the browser did not have to sign in again.
        response = client_b.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: session_cookie})
    assert response.status_code == 200
    assert "Discovered agents" in response.text
    assert "Sign in" not in response.text


@pytest.mark.witnesses("authentication.foreign-installation-rejected")
@pytest.mark.witnesses(
    "sessions-unforgeable",
    partial="only the cross-state-directory clause; the tamper and expiry clauses are witnessed elsewhere",
)
def test_session_from_foreign_state_directory_rejected(tmp_path: Path) -> None:
    """A cookie signed by a proxy started from a different state directory is
    treated as signed out here."""
    with (
        _make_forward_app_on(tmp_path / "this") as (this_proxy, _this_store),
        _make_forward_app_on(tmp_path / "foreign") as (_foreign_client, foreign_store),
    ):
        foreign_cookie = create_session_cookie(foreign_store.get_signing_key())
        response = this_proxy.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: foreign_cookie})
    assert response.status_code == 200
    assert "Sign in" in response.text
    assert "Discovered agents" not in response.text


@pytest.mark.witnesses("authentication.tampered-cookie-rejected")
@pytest.mark.witnesses(
    "sessions-unforgeable",
    partial="only the tamper clause (each single-byte alteration of one valid cookie); the cross-directory and expiry clauses are witnessed elsewhere",
)
def test_tampered_session_cookie_rejected(tmp_path: Path) -> None:
    """Altering any one byte of a valid session cookie makes it signed out."""
    with _make_forward_app_on(tmp_path) as (client, store):
        valid_cookie = create_session_cookie(store.get_signing_key())
        # Sanity: the untouched cookie is accepted (signed in).
        signed_in = client.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: valid_cookie})
        assert "Discovered agents" in signed_in.text
        # Every single-byte alteration must invalidate the cookie. The replacement
        # must differ in the high bits: the final base64 character of a segment
        # carries padding bits that decoding discards, so altering only those
        # yields the same decoded credential -- correctly accepted, not a tamper.
        for position, original in enumerate(valid_cookie):
            replacement = "Q" if original in "ABCD" else "A"
            tampered = valid_cookie[:position] + replacement + valid_cookie[position + 1 :]
            response = client.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: tampered})
            assert response.status_code == 200, f"position {position}"
            assert "Sign in" in response.text, f"position {position} was still accepted"
            assert "Discovered agents" not in response.text, f"position {position} was still accepted"


@pytest.mark.witnesses("authentication.expired-cookie-rejected")
@pytest.mark.witnesses(
    "sessions-unforgeable",
    partial="only the older-than-30-days clause; the tamper and cross-directory clauses are witnessed elsewhere",
)
def test_expired_session_cookie_rejected(tmp_path: Path) -> None:
    """A session cookie older than the 30-day window is treated as signed out,
    even though it carries this proxy's own valid signature."""
    with _make_forward_app_on(tmp_path) as (client, store):
        # Signed with this proxy's real key: the signature is valid, only the age disqualifies it.
        expired_cookie = _backdated_session_cookie(
            store.get_signing_key(), age_seconds=_COOKIE_MAX_AGE_SECONDS + _SECONDS_PER_DAY
        )
        response = client.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: expired_cookie})
    assert response.status_code == 200
    assert "Sign in" in response.text
    assert "Discovered agents" not in response.text


def _session_set_cookie_headers(response: httpx2.Response) -> list[str]:
    """The ``Set-Cookie`` headers on a response that set the proxy's own session cookie."""
    return [
        header
        for header in response.headers.get_list("set-cookie")
        if header.startswith(f"{MNGR_FORWARD_SESSION_COOKIE_NAME}=")
    ]


def _session_cookie_age_seconds(cookie_value: str, signing_key: CookieSigningKey) -> float:
    """How long ago a session cookie was signed, read from the timestamp it carries."""
    serializer = URLSafeTimedSerializer(secret_key=signing_key.get_secret_value())
    _payload, issued_at = serializer.loads(cookie_value, salt=_COOKIE_SALT, return_timestamp=True)
    return (datetime.now(timezone.utc) - issued_at).total_seconds()


def _backend_answering_with_its_own_cookie(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json={"ok": True}, headers={"set-cookie": "service_state=1; Path=/"})


@pytest.mark.witnesses(
    "authentication.renewed-in-use",
    partial="witnesses a background request on an agent origin; the bare origin is witnessed separately",
)
@pytest.mark.parametrize(
    ("use_http2", "expected_attributes", "absent_attributes"),
    [
        (False, ("samesite=lax",), ("secure", "partitioned")),
        (True, ("samesite=none", "secure", "partitioned"), ()),
    ],
)
def test_aged_session_cookie_on_an_agent_origin_is_answered_with_a_fresh_one(
    tmp_path: Path, use_http2: bool, expected_attributes: tuple[str, ...], absent_attributes: tuple[str, ...]
) -> None:
    """A non-HTML request 20 days into a session gets back a cookie good for another 30,
    scoped as the bridge scopes it, and the backend's own cookie passes through untouched."""
    app, auth_store, resolver = _make_forward_app(tmp_path, use_http2=use_http2)
    _register_default_service(resolver, "http://stub-backend")
    signing_key = auth_store.get_signing_key()
    aged_cookie = _backdated_session_cookie(signing_key, age_seconds=20 * _SECONDS_PER_DAY)

    origin = _agent_origin(scheme="https" if use_http2 else "http")
    with TestClient(app, base_url=origin, follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(
            transport=_UnreadBodyMockTransport(_backend_answering_with_its_own_cookie), follow_redirects=False
        )
        response = client.get(
            "/api/health",
            headers={"accept": "application/json"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: aged_cookie},
        )

    assert response.status_code == 200
    (renewed_header,) = _session_set_cookie_headers(response)
    renewed_value = _session_cookie_from_set_cookie(renewed_header)
    assert renewed_value != aged_cookie
    assert _session_cookie_age_seconds(renewed_value, signing_key) < 60
    renewed_attributes = renewed_header.lower()
    assert f"domain={_TEST_AGENT_ID}.localhost" in renewed_attributes
    assert "httponly" in renewed_attributes
    assert "max-age" not in renewed_attributes
    assert "expires" not in renewed_attributes
    for attribute in expected_attributes:
        assert attribute in renewed_attributes
    for attribute in absent_attributes:
        assert attribute not in renewed_attributes
    assert "service_state=1; Path=/" in response.headers.get_list("set-cookie")


@pytest.mark.witnesses(
    "authentication.renewed-in-use",
    partial="witnesses the bare origin; agent origins are witnessed separately",
)
def test_aged_session_cookie_on_the_bare_origin_is_answered_with_a_fresh_host_only_one(tmp_path: Path) -> None:
    with _make_forward_app_on(tmp_path) as (client, store):
        signing_key = store.get_signing_key()
        aged_cookie = _backdated_session_cookie(signing_key, age_seconds=20 * _SECONDS_PER_DAY)
        response = client.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: aged_cookie})

    assert "Discovered agents" in response.text
    (renewed_header,) = _session_set_cookie_headers(response)
    assert _session_cookie_age_seconds(_session_cookie_from_set_cookie(renewed_header), signing_key) < 60
    assert "domain=" not in renewed_header.lower()


@pytest.mark.witnesses("authentication.expired-not-renewed")
@pytest.mark.witnesses("authentication.preauth-not-replaced")
@pytest.mark.witnesses(
    "sessions-unforgeable",
    partial="only the clause that a signed cookie is issued in answer to a valid signed one, on an agent origin",
)
def test_only_a_valid_signed_session_cookie_is_answered_with_a_fresh_one(tmp_path: Path) -> None:
    preauth = "preauth-not-renewed"
    app, auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    _register_default_service(resolver, "http://stub-backend")
    expired_cookie = _backdated_session_cookie(
        auth_store.get_signing_key(), age_seconds=_COOKIE_MAX_AGE_SECONDS + _SECONDS_PER_DAY
    )

    def _ok(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"ok": True})

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(_ok), follow_redirects=False)
        json_headers = {"accept": "application/json"}
        without_cookie = client.get("/api/health", headers=json_headers)
        with_expired = client.get(
            "/api/health", headers=json_headers, cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: expired_cookie}
        )
        with_preauth = client.get(
            "/api/health", headers=json_headers, cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: preauth}
        )

    assert without_cookie.status_code == 403
    assert _session_set_cookie_headers(without_cookie) == []
    # Expiry cannot be outrun by presenting the expired cookie.
    assert with_expired.status_code == 403
    assert _session_set_cookie_headers(with_expired) == []
    # The preauth value never expires, so a signed cookie in its place would be a downgrade.
    assert with_preauth.status_code == 200
    assert _session_set_cookie_headers(with_preauth) == []


def test_subdomain_auth_bridge_with_a_session_already_held_sets_one_session_cookie(tmp_path: Path) -> None:
    app, auth_store, _resolver = _make_forward_app(tmp_path)
    signing_key = auth_store.get_signing_key()
    token = create_subdomain_auth_token(signing_key=signing_key, origin_coordinate=_UNREGISTERED_HOST_ID)
    with TestClient(app, follow_redirects=False) as client:
        response = client.get(
            f"/_subdomain_auth?token={token}&next=/",
            headers={"host": f"{_UNREGISTERED_HOST_ID}.localhost:18421"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: create_session_cookie(signing_key)},
        )
    assert response.status_code == 302
    assert len(_session_set_cookie_headers(response)) == 1


@pytest.mark.witnesses(
    "forwarding.default-service-redirect",
    partial="covers the redirect + path preservation; the 'non-HTML served unchanged' clause is in test_bare_origin_non_html_does_not_redirect",
)
def test_bare_origin_html_navigation_redirects_to_shell_label(tmp_path: Path) -> None:
    """An authenticated HTML navigation to the bare workspace origin 302s to the
    shell service's own label origin (keeping local grammar identical to a share)."""
    app, auth_store, resolver = _make_forward_app(tmp_path)
    instance_key = _make_test_instance_key()
    resolver.add_known_agent(instance_key)
    resolver.update_services(
        instance_key, {"system_interface": "http://stub-backend"}, {"system_interface-shell111": "system_interface"}
    )
    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        response = client.get(
            "/some/page?x=1",
            headers={"accept": "text/html"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
    assert response.status_code == 302
    assert (
        response.headers["location"]
        == f"http://system_interface-shell111.{_TEST_AGENT_ID}.localhost:18421/some/page?x=1"
    )


def test_bare_origin_non_html_does_not_redirect(tmp_path: Path) -> None:
    """A non-HTML request to the bare origin (e.g. the readiness probe) is served
    by the shell directly rather than redirected, so probes are unaffected."""
    app, auth_store, resolver = _make_forward_app(tmp_path)
    instance_key = _make_test_instance_key()
    resolver.add_known_agent(instance_key)
    resolver.update_services(
        instance_key, {"system_interface": "http://stub-backend"}, {"system_interface-shell111": "system_interface"}
    )

    async def _ok(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"ok": True})

    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(_ok), follow_redirects=False)
        response = client.get(
            "/api/health",
            headers={"accept": "application/json"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
    assert response.status_code == 200


@pytest.mark.witnesses("forwarding.agent-default-origin")
@pytest.mark.parametrize("host_suffix", ["localhost", "localhost:8421", "127.0.0.1:8421"])
def test_bare_agent_origin_resolves_to_the_default_service(tmp_path: Path, host_suffix: str) -> None:
    """Every accepted bare ``agent-<hex>`` Host form -- plain, with a port, and with
    ``127.0.0.1`` in place of ``localhost`` -- routes to that agent's default-service backend."""
    preauth = "preauth-default-origin"
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    _register_default_service(resolver, "http://stub-default-service")

    captured: list[httpx2.Request] = []

    def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, content=b"ok")

    with TestClient(app, follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(
            transport=_UnreadBodyMockTransport(_capture), follow_redirects=False
        )
        response = client.get(
            "/api/whatever",
            headers={
                "host": f"{_TEST_AGENT_ID}.{host_suffix}",
                "accept": "application/json",
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
            },
        )

    assert response.status_code == 200
    assert len(captured) == 1
    assert str(captured[0].url).startswith("http://stub-default-service/")


@pytest.mark.witnesses("forwarding.other-hosts-are-bare-origin")
@pytest.mark.parametrize(
    "host",
    ["localhost:8421", "agent-0f3c.localhost", "agent-nothex.localhost", "foo.localhost", "example.com"],
)
def test_non_agent_hosts_are_served_by_the_bare_origin(tmp_path: Path, host: str) -> None:
    """A host that is not a full ``agent-<32hex>`` origin -- the bare origin itself,
    an id of the wrong length, a non-hex id, or an unrelated host -- is served by the
    bare origin and nothing is forwarded to any backend."""
    app, auth_store, resolver = _make_forward_app(tmp_path)
    _register_default_service(resolver, "http://stub-backend")

    captured: list[httpx2.Request] = []

    def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, content=b"forwarded")

    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(
            transport=_UnreadBodyMockTransport(_capture), follow_redirects=False
        )
        response = client.get(
            "/",
            headers={"host": host, "accept": "text/html"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )

    # The debug index is served only by the bare origin, so its presence proves
    # the request was not routed onto an agent origin.
    assert response.status_code == 200
    assert "Discovered agents" in response.text
    assert captured == []


def _make_legacy_workspace_app(tmp_path: Path) -> tuple[FastAPI, FileAuthStore]:
    """An app whose agent has label-less (pre-origin-label) service registrations.

    Mirrors a workspace baked before origin labels existed: the shell and the
    ``terminal`` / ``browser`` services are registered by name only, so the
    shell serves on the bare origin and services resolve via the
    label-as-name fallback.
    """
    app, auth_store, resolver = _make_forward_app(tmp_path)
    instance_key = _make_test_instance_key()
    resolver.add_known_agent(instance_key)
    resolver.update_services(
        instance_key,
        {
            "system_interface": "http://stub-shell",
            "terminal": "http://stub-terminal",
            "browser": "http://stub-browser",
        },
        {},
    )
    return app, auth_store


def test_legacy_service_path_navigation_redirects_to_service_origin(tmp_path: Path) -> None:
    """A navigation to ``/service/<name>/`` on the shell's (bare) origin 307s to the
    service's own origin, preserving the query -- so old system_interface builds'
    service iframes skip their service-worker bootstrap entirely."""
    app, auth_store = _make_legacy_workspace_app(tmp_path)
    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        response = client.get(
            "/service/terminal/?arg=_&arg=session&arg=terminal-1",
            headers={"accept": "text/html", "sec-fetch-mode": "navigate"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
    assert response.status_code == 307
    assert (
        response.headers["location"]
        == f"http://terminal.{_TEST_AGENT_ID}.localhost:18421/?arg=_&arg=session&arg=terminal-1"
    )


def test_legacy_service_path_navigation_preserves_subpath(tmp_path: Path) -> None:
    """The path after the ``/service/<name>`` prefix survives the redirect verbatim."""
    app, auth_store = _make_legacy_workspace_app(tmp_path)
    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        response = client.get(
            "/service/browser/viewer/index.html?session=abc",
            headers={"accept": "text/html", "sec-fetch-mode": "navigate"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
    assert response.status_code == 307
    assert (
        response.headers["location"]
        == f"http://browser.{_TEST_AGENT_ID}.localhost:18421/viewer/index.html?session=abc"
    )


def test_legacy_service_path_unknown_service_passes_through_to_shell(tmp_path: Path) -> None:
    """A ``/service/<name>/`` navigation naming a service the agent has not
    registered is NOT redirected -- it forwards to the shell, whose own handler
    owns the unknown-service response."""
    app, auth_store = _make_legacy_workspace_app(tmp_path)

    def _shell_marker(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text="shell served this")

    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(
            transport=_UnreadBodyMockTransport(_shell_marker), follow_redirects=False
        )
        response = client.get(
            "/service/never-registered/",
            headers={"accept": "text/html", "sec-fetch-mode": "navigate"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
    assert response.status_code == 200
    assert response.text == "shell served this"


def test_legacy_service_path_non_navigation_passes_through_to_shell(tmp_path: Path) -> None:
    """Only navigations are redirected: a subresource fetch under ``/service/...``
    (no ``sec-fetch-mode: navigate``) forwards to the shell unchanged, so a
    cross-origin redirect can never break a same-origin XHR."""
    app, auth_store = _make_legacy_workspace_app(tmp_path)

    def _shell_marker(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text="shell served this")

    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(
            transport=_UnreadBodyMockTransport(_shell_marker), follow_redirects=False
        )
        response = client.get(
            "/service/terminal/__sw.js",
            headers={"accept": "*/*"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
    assert response.status_code == 200
    assert response.text == "shell served this"


def test_legacy_service_path_on_non_shell_origin_passes_through(tmp_path: Path) -> None:
    """A ``/service/...`` path on a NON-shell service origin is that service's own
    path space and must be proxied to it untouched."""
    app, auth_store = _make_legacy_workspace_app(tmp_path)

    def _terminal_marker(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text="terminal served this")

    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, base_url=_agent_origin("terminal"), follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(
            transport=_UnreadBodyMockTransport(_terminal_marker), follow_redirects=False
        )
        response = client.get(
            "/service/terminal/whatever",
            headers={"accept": "text/html", "sec-fetch-mode": "navigate"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
    assert response.status_code == 200
    assert response.text == "terminal served this"


@pytest.mark.witnesses("forwarding.request-headers-stamped")
def test_forwarded_request_gets_the_configured_headers_and_drops_inbound_copies(tmp_path: Path) -> None:
    """The proxy stamps the request-headers file's entry for the agent and never trusts an inbound copy.

    Every name the file mentions anywhere is stripped from the inbound request
    before the agent's own values are set, so a client (or a page one agent
    serves) cannot forge a header the file controls -- not even one only some
    other agent's entry sets.
    """
    instance_key = _make_test_instance_key()
    headers_path = tmp_path / "request_headers.json"
    headers_path.write_text(
        json.dumps(
            {
                "*": {"X-Example-Requester": "anyone"},
                str(instance_key.agent_id): {"X-Example-Requester": "alice", "X-Example-Tier": "gold"},
                str(AgentId.generate()): {"X-Example-Other-Agent": "elsewhere"},
            }
        )
    )
    app, auth_store, resolver = _make_forward_app(
        tmp_path, request_headers_reader=RequestHeadersFileReader(path=headers_path)
    )
    resolver.add_known_agent(instance_key)
    resolver.update_services(
        instance_key, {"system_interface": "http://stub-backend"}, {"system_interface-shell111": "system_interface"}
    )

    seen_headers: dict[str, str] = {}

    def _capture(request: httpx2.Request) -> httpx2.Response:
        seen_headers.clear()
        seen_headers.update(request.headers)
        return httpx2.Response(200, json={"ok": True})

    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(
            transport=_UnreadBodyMockTransport(_capture), follow_redirects=False
        )
        response = client.get(
            "/api/health",
            headers={
                "accept": "application/json",
                "X-Example-Requester": "forged",
                "X-Example-Other-Agent": "forged-too",
                "X-Client-Sniff": "passes-through",
            },
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
        assert response.status_code == 200
        assert seen_headers["x-example-requester"] == "alice"
        assert seen_headers["x-example-tier"] == "gold"
        # Named only by another agent's entry: stripped, not replaced.
        assert "x-example-other-agent" not in seen_headers
        # Headers the file does not mention pass through untouched.
        assert seen_headers["x-client-sniff"] == "passes-through"

        # The file is re-read when it changes: this agent's entry gone, the
        # very next request gets the default entry instead.
        headers_path.write_text(json.dumps({"*": {"X-Example-Requester": "anyone"}}))
        second = client.get(
            "/api/health", headers={"accept": "application/json"}, cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie}
        )
        assert second.status_code == 200
        assert seen_headers["x-example-requester"] == "anyone"
        assert "x-example-tier" not in seen_headers


def test_forwarded_request_headers_are_untouched_without_a_request_headers_file(tmp_path: Path) -> None:
    """With no file configured the proxy neither strips nor stamps anything beyond its own cookie handling."""
    app, auth_store, resolver = _make_forward_app(tmp_path)
    instance_key = _make_test_instance_key()
    resolver.add_known_agent(instance_key)
    resolver.update_services(
        instance_key, {"system_interface": "http://stub-backend"}, {"system_interface-shell111": "system_interface"}
    )

    seen_headers: dict[str, str] = {}

    def _capture(request: httpx2.Request) -> httpx2.Response:
        seen_headers.update(request.headers)
        return httpx2.Response(200, json={"ok": True})

    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(
            transport=_UnreadBodyMockTransport(_capture), follow_redirects=False
        )
        response = client.get(
            "/api/health",
            headers={"accept": "application/json", "X-Example-Requester": "client-supplied"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
    assert response.status_code == 200
    assert seen_headers["x-example-requester"] == "client-supplied"


# HTTP byte-forwarding fidelity (request/response passthrough)
#
# These drive a proxied request through the real forward handler against a
# ``MockTransport`` backend, so the assertions are on exactly the request the
# backend received and the response the client got back.


def _make_forwarding_app(
    tmp_path: Path,
    handler: Callable[[httpx2.Request], httpx2.Response],
    preauth: str,
) -> tuple[FastAPI, httpx2.AsyncClient]:
    """A forward app whose sole agent proxies to a ``MockTransport`` running ``handler``."""
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    _register_default_service(resolver, "http://stub-backend")
    mock_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(handler), follow_redirects=False)
    return app, mock_client


@pytest.mark.witnesses(
    "forwarding.request-preserved",
    partial="does not assert the session cookie is excluded from forwarded cookies (see test_subdomain_forward_strips_session_cookie_before_proxying_to_backend)",
)
def test_forwarded_request_preserves_method_path_query_body_and_host(tmp_path: Path) -> None:
    """The backend receives the same method, path, query string, and body, with a Host naming the backend."""
    preauth = "preauth-request-preserved"
    captured: list[httpx2.Request] = []

    def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json={"ok": True})

    app, mock_client = _make_forwarding_app(tmp_path, _capture, preauth)
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.request(
            "POST",
            "/some/deep/path?alpha=1&beta=two",
            headers={"accept": "application/json", "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
            content=b'{"payload":"body-bytes"}',
        )

    assert response.status_code == 200
    assert len(captured) == 1
    forwarded = captured[0]
    assert forwarded.method == "POST"
    assert forwarded.url.path == "/some/deep/path"
    assert forwarded.url.query == b"alpha=1&beta=two"
    assert forwarded.content == b'{"payload":"body-bytes"}'
    # The Host header names the backend, not the agent origin the client addressed.
    assert forwarded.headers["host"] == "stub-backend"
    assert f"{_TEST_AGENT_ID}.localhost" not in forwarded.headers["host"]


@pytest.mark.witnesses("forwarding.response-preserved")
def test_buffered_backend_response_returns_to_client_unchanged(tmp_path: Path) -> None:
    """A buffered response's status, remaining headers (duplicates included), and body pass back untouched."""
    preauth = "preauth-response-preserved"

    def _answer(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(
            201,
            headers=[
                ("x-backend-marker", "backend-value"),
                ("set-cookie", "first=1"),
                ("set-cookie", "second=2"),
            ],
            content=b"backend body bytes",
        )

    app, mock_client = _make_forwarding_app(tmp_path, _answer, preauth)
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/thing",
            headers={"accept": "application/json", "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
        )

    assert response.status_code == 201
    assert response.content == b"backend body bytes"
    assert response.headers["x-backend-marker"] == "backend-value"
    # Duplicate headers pass through intact: both Set-Cookie values reach the client.
    assert response.headers.get_list("set-cookie") == ["first=1", "second=2"]


# Over the relay buffer by a margin no chunking of the read can close, so the
# proxy has to commit to relaying before it has read the whole body.
_BODY_LONGER_THAN_THE_RELAY_BUFFER_BYTE_COUNT: Final[int] = _RELAY_BUFFER_BYTES + 300_017


def _file_server_answering_with(file_bytes: bytes) -> Callable[[httpx2.Request], httpx2.Response]:
    """A backend that answers as a file server does: ``HEAD`` declares the file's length with no body, ``GET`` sends it."""

    def _answer(request: httpx2.Request) -> httpx2.Response:
        if request.method == "HEAD":
            return httpx2.Response(
                200, headers=[("content-length", str(len(file_bytes))), ("content-type", "application/pdf")]
            )
        return httpx2.Response(200, headers=[("content-type", "application/pdf")], content=file_bytes)

    return _answer


@pytest.mark.witnesses("forwarding.head-length-preserved")
@pytest.mark.parametrize(
    "file_byte_count",
    [635, _BODY_LONGER_THAN_THE_RELAY_BUFFER_BYTE_COUNT],
    ids=["within-the-relay-buffer", "longer-than-the-relay-buffer"],
)
def test_head_answer_keeps_the_length_the_backend_declared(tmp_path: Path, file_byte_count: int) -> None:
    """A ``HEAD`` reaches the client with the backend's ``Content-Length``, the same length a ``GET`` reports."""
    preauth = "preauth-head-length"
    file_bytes = os.urandom(file_byte_count)
    app, mock_client = _make_forwarding_app(tmp_path, _file_server_answering_with(file_bytes), preauth)
    request_headers = {"accept": "*/*", "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"}
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        head_response = client.head("/files/report.pdf", headers=request_headers)
        get_response = client.get("/files/report.pdf", headers=request_headers)

    assert head_response.status_code == 200
    assert head_response.headers["content-length"] == str(file_byte_count)
    assert head_response.content == b""
    assert get_response.headers["content-length"] == head_response.headers["content-length"]
    assert get_response.content == file_bytes


@pytest.mark.witnesses("forwarding.head-length-preserved", partial="the encoded variant of a HEAD answer")
def test_head_answer_with_a_content_encoding_keeps_its_length_and_encoding(tmp_path: Path) -> None:
    """The proxy relays bodies as encoded, so an encoded ``HEAD`` answer's length still describes what a ``GET`` gets."""
    preauth = "preauth-head-encoded-length"

    def _answer_encoded_head(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, headers=[("content-length", "4821"), ("content-encoding", "gzip")])

    app, mock_client = _make_forwarding_app(tmp_path, _answer_encoded_head, preauth)
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.head(
            "/files/report.txt",
            headers={"accept": "*/*", "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
        )

    assert response.status_code == 200
    assert response.headers["content-length"] == "4821"
    assert response.headers["content-encoding"] == "gzip"


def _gzip_of_random_bytes(byte_count: int) -> bytes:
    """Random bytes, gzipped: incompressible, so the encoded body is about as long as the input."""
    return gzip.compress(os.urandom(byte_count))


@pytest.mark.witnesses("forwarding.response-preserved")
@pytest.mark.parametrize(
    "encoded_body",
    [_gzip_of_random_bytes(4096), _gzip_of_random_bytes(_BODY_LONGER_THAN_THE_RELAY_BUFFER_BYTE_COUNT)],
    ids=["within-the-relay-buffer", "longer-than-the-relay-buffer"],
)
def test_encoded_backend_answer_reaches_the_client_byte_for_byte(tmp_path: Path, encoded_body: bytes) -> None:
    """Status, framing headers, repeated headers, and the encoded body bytes all arrive as the backend sent them."""
    preauth = "preauth-encoded-fidelity"
    backend_headers = [
        ("content-type", "application/octet-stream"),
        ("content-encoding", "gzip"),
        ("content-length", str(len(encoded_body))),
        ("etag", '"v7-8c1f"'),
        ("set-cookie", "first=1"),
        ("set-cookie", "second=2"),
    ]

    def _answer(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(203, headers=backend_headers, content=encoded_body)

    app, mock_client = _make_forwarding_app(tmp_path, _answer, preauth)
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        with client.stream(
            "GET",
            "/files/archive.bin",
            headers={"accept": "*/*", "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
        ) as response:
            received_body = b"".join(response.iter_raw())

    assert response.status_code == 203
    assert received_body == encoded_body
    assert response.headers["content-encoding"] == "gzip"
    assert response.headers["content-length"] == str(len(encoded_body))
    assert response.headers["etag"] == '"v7-8c1f"'
    assert response.headers.get_list("set-cookie") == ["first=1", "second=2"]


@pytest.mark.witnesses("forwarding.response-preserved", partial="the partial-content (206) answer to a Range request")
def test_partial_content_answer_reaches_the_client_as_the_backend_sent_it(tmp_path: Path) -> None:
    """A 206 answer to a ``Range`` request keeps its status, range, length, and bytes."""
    preauth = "preauth-range-fidelity"
    file_bytes = os.urandom(635)
    received_ranges: list[str | None] = []

    def _answer_range(request: httpx2.Request) -> httpx2.Response:
        received_ranges.append(request.headers.get("range"))
        return httpx2.Response(
            206,
            headers=[("content-range", f"bytes 100-199/{len(file_bytes)}"), ("content-type", "application/pdf")],
            content=file_bytes[100:200],
        )

    app, mock_client = _make_forwarding_app(tmp_path, _answer_range, preauth)
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/files/report.pdf",
            headers={
                "accept": "*/*",
                "range": "bytes=100-199",
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
            },
        )

    assert received_ranges == ["bytes=100-199"]
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 100-199/635"
    assert response.headers["content-length"] == "100"
    assert response.content == file_bytes[100:200]


@pytest.mark.witnesses("forwarding.encodings-as-accepted")
def test_backend_is_asked_for_no_encoding_the_client_did_not_accept(tmp_path: Path) -> None:
    """A client that names no accepted encoding sends none through the proxy, so the backend's answer stays unencoded.

    The proxy relays the backend's bytes as encoded, so an encoding the proxy's
    own HTTP library offered on the client's behalf would reach a client that
    never asked for it.
    """
    preauth = "preauth-no-accept-encoding"
    captured: list[httpx2.Request] = []

    def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, content=b"plain")

    app, mock_client = _make_forwarding_app(tmp_path, _capture, preauth)
    app.state.http_client = mock_client
    app.state.ssh_http_clients = {}
    app.state.ssh_http_clients_lock = threading.Lock()
    _elapsed, _sent_types, sent_status = asyncio.run(
        _drive_request_through_asgi(
            app, "/api/plain", preauth, disconnect_after_seconds=_NEVER_ON_A_VIRTUAL_CLOCK_SECONDS
        )
    )

    assert sent_status == 200
    assert len(captured) == 1
    assert "accept-encoding" not in captured[0].headers


@pytest.mark.witnesses("forwarding.frame-ancestors-appended")
def test_forwarded_response_carries_backend_headers_plus_appended_frame_ancestors(tmp_path: Path) -> None:
    """A proxied response keeps the backend's own headers and gains an appended frame-ancestors CSP.

    The backend sets its own content-security-policy; the proxy appends its
    frame-ancestors policy as an additional CSP header rather than replacing it,
    so the two compose by intersection.
    """
    preauth = "preauth-frame-ancestors"

    def _answer(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(
            200,
            headers=[("x-backend-marker", "backend-value"), ("content-security-policy", "default-src 'self'")],
            content=b"ok",
        )

    app, mock_client = _make_forwarding_app(tmp_path, _answer, preauth)
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/page",
            headers={"accept": "application/json", "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
        )

    assert response.status_code == 200
    # The backend's own header passes through unchanged.
    assert response.headers["x-backend-marker"] == "backend-value"
    # The proxy APPENDS its frame-ancestors policy as an additional CSP header
    # (the two compose by intersection) rather than altering the backend's.
    policies = response.headers.get_list("content-security-policy")
    assert "default-src 'self'" in policies
    assert any("frame-ancestors" in policy for policy in policies)
    assert len(policies) == 2


@pytest.mark.witnesses("forwarding.redirects-not-followed")
def test_backend_redirect_is_forwarded_and_not_followed(tmp_path: Path) -> None:
    """A backend 3xx reaches the client as-is; the proxy never follows it to a second request."""
    preauth = "preauth-redirect"
    request_count = [0]

    def _redirect(request: httpx2.Request) -> httpx2.Response:
        del request
        request_count[0] += 1
        return httpx2.Response(302, headers=[("location", "https://elsewhere.example/landing")])

    app, mock_client = _make_forwarding_app(tmp_path, _redirect, preauth)
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/go",
            headers={"accept": "application/json", "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
        )

    # The client receives the backend's redirect itself, unchanged.
    assert response.status_code == 302
    assert response.headers["location"] == "https://elsewhere.example/landing"
    # The proxy does not follow it: exactly one backend request was made.
    assert request_count[0] == 1


@pytest.mark.witnesses("forwarding.backend-error-forwarded")
@pytest.mark.witnesses(
    "forwarding.errors-pass-through",
    partial="witnesses passthrough for a representative non-success status (418); the rule quantifies over all non-success statuses and bodies, which no finite test set closes",
)
def test_backend_error_status_and_body_reach_the_client_unchanged(tmp_path: Path) -> None:
    """A backend error response (its own status and body) is forwarded to the client exactly."""
    preauth = "preauth-error-passthrough"

    def _error(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(418, content=b"backend's own teapot page")

    app, mock_client = _make_forwarding_app(tmp_path, _error, preauth)
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/thing",
            headers={"accept": "application/json", "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
        )

    assert response.status_code == 418
    assert response.content == b"backend's own teapot page"


@pytest.mark.witnesses("authentication.bridge-signed-out")
def test_goto_unauthenticated_redirects_to_root(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    client, _store, _resolver = app_setup
    response = client.get("/goto/host-deadbeef/")
    assert response.status_code == 302
    assert response.headers["location"] == "/"


@pytest.mark.witnesses(
    "single-credential",
    partial="witnesses the bare-origin session minting a bridge token without user interaction; the redemption half and the every-agent reach are witnessed separately",
)
def test_goto_authenticated_redirects_to_subdomain_with_token(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    client, store, _resolver = app_setup
    cookie = create_session_cookie(store.get_signing_key())
    # Use a 32-hex id so the HostId() validator accepts it.
    response = client.get(
        f"/goto/{_UNREGISTERED_HOST_ID}/",
        cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"http://{_UNREGISTERED_HOST_ID}.localhost:18421/_subdomain_auth?token=")
    assert "next=%2F" in location


@pytest.mark.witnesses(
    "single-credential",
    partial="witnesses that one bare-origin session mints bridge tokens for distinct agents without re-auth; the 'current and future' quantifier over all agents stays open",
)
def test_one_session_reaches_multiple_agents_without_reauth(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """A single bare-origin sign-in carries onto every agent origin.

    The same session cookie mints a bridge token for two distinct agents with
    no interactive re-auth in between -- the user never handles a second,
    per-agent credential.
    """
    client, store, _resolver = app_setup
    cookie = create_session_cookie(store.get_signing_key())
    agent_a = "agent-" + "a" * 32
    agent_b = "agent-" + "b" * 32
    for agent_id in (agent_a, agent_b):
        response = client.get(f"/goto/{agent_id}/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie})
        assert response.status_code == 302, agent_id
        assert response.headers["location"].startswith(f"http://{agent_id}.localhost:18421/_subdomain_auth?token="), (
            agent_id
        )


@pytest.mark.witnesses("unsafe-next-ignored")
def test_goto_bridge_ignores_cross_origin_next_and_lands_on_root(tmp_path: Path) -> None:
    """Following the goto bridge with a cross-origin destination lands on "/".

    The signed-in user asks the bridge for an off-origin ``next``; the bridge
    carries only the sanitized destination onto the agent origin, and redeeming
    the minted token there lands the browser on "/" -- never off-origin.
    """
    app, auth_store, _resolver = _make_forward_app(tmp_path)
    cookie = create_session_cookie(auth_store.get_signing_key())
    agent_id = "agent-" + "a" * 32
    with TestClient(app, follow_redirects=False) as client:
        goto = client.get(
            f"/goto/{agent_id}/?next=//evil.com/path",
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
        assert goto.status_code == 302
        assert "evil.com" not in goto.headers["location"]
        bridge_location = urlsplit(goto.headers["location"])
        # The bridge already collapsed the cross-origin destination to "/".
        assert parse_qs(bridge_location.query)["next"] == ["/"]
        # Follow the bridge to the agent origin's token-redemption endpoint.
        redeemed = client.get(
            f"{bridge_location.path}?{bridge_location.query}",
            headers={"host": bridge_location.netloc},
        )
    assert redeemed.status_code == 302
    # The destination actually used is the default, not the cross-origin target.
    assert redeemed.headers["location"] == "/"


@pytest.mark.witnesses("authentication.bridge-unparseable-coordinate")
def test_goto_rejects_malformed_host_ids(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """Ids outside the strict host-<32hex> shape 404 instead of reaching the Location header.

    ``HostId`` alone accepts newline-suffixed / underscore / 0x-prefixed hex
    (``int(hex, 16)`` semantics), which would inject the raw bytes into the
    redirect hostname.
    """
    client, store, _resolver = app_setup
    cookie = create_session_cookie(store.get_signing_key())
    for bad_id in ("host-" + "a" * 31 + "%0A", "host-" + "a" * 30 + "_b", "host-0x" + "a" * 30, "host-deadbeef"):
        response = client.get(f"/goto/{bad_id}/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie})
        assert response.status_code == 404, bad_id


def test_goto_lowercases_uppercase_host_ids(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """An uppercase id redirects to the lowercased origin so the minted token verifies there."""
    client, store, _resolver = app_setup
    cookie = create_session_cookie(store.get_signing_key())
    upper_host_id = "host-" + "0" * 31 + "A"
    response = client.get(f"/goto/{upper_host_id}/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie})
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"http://{upper_host_id.lower()}.localhost:18421/_subdomain_auth?token=")


@pytest.mark.witnesses(
    "no-open-redirects",
    partial="witnesses the goto bridge call site; the full input space and every route are witnessed elsewhere",
)
def test_goto_rejects_protocol_relative_next(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """`/goto/<agent>/?next=//evil.com` must be sanitized to `/`, not propagated as-is."""
    client, store, _resolver = app_setup
    cookie = create_session_cookie(store.get_signing_key())
    response = client.get(
        f"/goto/{_UNREGISTERED_HOST_ID}/?next=//evil.com/path",
        cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == 302
    location = response.headers["location"]
    # The `next` query param must be the encoded form of "/" -- never a
    # protocol-relative URL the browser would interpret as cross-origin.
    assert "next=%2F&" in location or location.endswith("next=%2F")
    assert "evil.com" not in location


@pytest.mark.witnesses(
    "no-open-redirects",
    partial="witnesses the /_subdomain_auth bridge call site; the full input space and every route are witnessed elsewhere",
)
def test_subdomain_auth_bridge_rejects_protocol_relative_next(tmp_path: Path) -> None:
    """`/_subdomain_auth?next=//evil.com&token=<valid>` must Location: / not //evil.com.

    Uses ``TestClient`` as a context manager so the FastAPI lifespan runs and the
    subdomain-routing middleware can read ``app.state.http_client``.
    """
    app, auth_store, _resolver = _make_forward_app(tmp_path)
    token = create_subdomain_auth_token(
        signing_key=auth_store.get_signing_key(), origin_coordinate=_UNREGISTERED_HOST_ID
    )
    with TestClient(app, follow_redirects=False) as client:
        response = client.get(
            f"/_subdomain_auth?token={token}&next=//evil.com/path",
            headers={"host": f"{_UNREGISTERED_HOST_ID}.localhost:18421"},
        )
    assert response.status_code == 302
    assert response.headers["location"] == "/"


@pytest.mark.witnesses(
    "no-open-redirects",
    partial="enumerates the destination classification (leading slash, scheme, host, protocol-relative); the universal 'no open redirect on any route' claim stays open",
)
def test_sanitize_next_url() -> None:
    """Direct unit coverage of the helper used by both bridge call sites."""
    assert _sanitize_next_url("/") == "/"
    assert _sanitize_next_url("/foo/bar") == "/foo/bar"
    assert _sanitize_next_url("//evil.com") == "/"
    assert _sanitize_next_url("//evil.com/path") == "/"
    assert _sanitize_next_url("/\\evil.com") == "/"
    assert _sanitize_next_url("http://evil.com") == "/"
    assert _sanitize_next_url("evil.com") == "/"
    assert _sanitize_next_url("") == "/"


@pytest.mark.witnesses("authentication.preauth-accepted")
def test_preauth_cookie_short_circuit(tmp_path: Path) -> None:
    """A pre-shared cookie value is accepted without a signature check.

    Witnesses ``authentication.preauth-accepted``: a browser whose session
    cookie is exactly the preauth value is treated as signed in on the bare
    origin (the signed-in index, not the login page), and no one-time code is
    spent (a code registered beforehand is still consumable afterward, since
    the preauth path never touches the OTP store).
    """
    app, auth_store, _resolver = _make_forward_app(tmp_path, preauth_cookie_value="opaque-pre-shared-token")
    code = OneTimeCode("unspent-during-preauth")
    auth_store.add_one_time_code(code=code)
    client = TestClient(app, follow_redirects=False)
    response = client.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: "opaque-pre-shared-token"})
    assert response.status_code == 200
    assert "Discovered agents" in response.text
    # The code is still valid, so nothing consumed it during the preauth request.
    assert auth_store.validate_and_consume_code(code=code) is True


@pytest.mark.witnesses("authentication.preauth-near-miss")
def test_preauth_near_miss_is_signed_out(tmp_path: Path) -> None:
    """Witnesses ``authentication.preauth-near-miss``: with a preauth value
    configured, a bare-origin cookie that differs from it in any way and is not
    a signed token issued by this proxy falls back to signature verification
    and is treated as signed out (the login page, not the signed-in index).
    """
    app, _auth_store, _resolver = _make_forward_app(tmp_path, preauth_cookie_value="opaque-pre-shared-token")
    client = TestClient(app, follow_redirects=False)
    # One character off the preauth value, and not a signed session token.
    response = client.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: "opaque-pre-shared-token-almost"})
    assert response.status_code == 200
    assert "Sign in" in response.text
    assert "Discovered agents" not in response.text


def test_subdomain_unauthenticated_html_redirects_to_goto_bridge(tmp_path: Path) -> None:
    """A stale subdomain cookie must redirect to /goto/<id>/ on the bare
    origin, not the bare landing page.

    Background: the host app (Mind.app) regenerates its signing key on
    every restart, so any pre-existing per-subdomain session cookie
    fails verification after a quit/reopen. Previously the unauthenticated
    HTML response 302-redirected to ``localhost:<port>/``, dumping the
    user on the landing page even though their session was valid on the
    bare origin. The fix self-heals by sending the browser through the
    ``/goto/<agent_id>/`` bridge: the bare-origin session cookie still
    verifies, the bridge mints a fresh subdomain auth token, the
    subdomain handler then sets a fresh subdomain cookie, and the user
    lands in their workspace without an interactive re-auth.
    """
    listen_port = 18421
    app, _auth_store, resolver = _make_forward_app(tmp_path, listen_port=listen_port)
    _register_default_service(resolver, "http://stub-backend")
    with TestClient(app, base_url=_agent_origin(port=listen_port), follow_redirects=False) as client:
        response = client.get(
            "/",
            headers={
                "accept": "text/html",
                # Cookie value that fails signature verification (signed
                # by a different key) -- the post-restart scenario.
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}=stale-cookie-from-previous-launch",
            },
        )

    assert response.status_code == 302
    assert response.headers["Location"] == f"http://localhost:{listen_port}/goto/{_TEST_AGENT_ID}/?next=%2F"


@pytest.mark.witnesses("unauthenticated-agent-non-html")
@pytest.mark.witnesses(
    "no-data-without-session",
    partial="witnesses the non-HTML agent-origin surface; not every surface or interleaving",
)
def test_subdomain_unauthenticated_non_html_returns_403(tmp_path: Path) -> None:
    """Stale cookie on a non-HTML request still returns 403 (no goto redirect).

    The /goto/ self-heal applies only to navigational HTML loads; an
    XHR / API call carrying a stale cookie has no browser to follow
    the redirect and should get a clean 403 instead. The refusal happens
    before any backend is dialed, so the agent's registered backend is never
    contacted.
    """
    app, _auth_store, resolver = _make_forward_app(tmp_path)
    _register_default_service(resolver, "http://stub-backend")

    contacted: list[httpx2.Request] = []

    def _record_contact(request: httpx2.Request) -> httpx2.Response:
        contacted.append(request)
        return httpx2.Response(200, json={"ok": True})

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(
            transport=_UnreadBodyMockTransport(_record_contact), follow_redirects=False
        )
        response = client.get(
            "/api/something",
            headers={
                "accept": "application/json",
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}=stale",
            },
        )

    assert response.status_code == 403
    # 403, not a redirect: the response carries no Location.
    assert "location" not in response.headers
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.text == "Not authenticated"
    # No backend is contacted -- the refusal precedes any resolution/forwarding.
    assert contacted == []


@pytest.mark.witnesses("authentication.preauth-on-agent-origins")
@pytest.mark.witnesses(
    "forwarding.request-preserved",
    partial="covers only that the session cookie is not among the forwarded cookies; method/path/query/body/Host preservation is witnessed by test_forwarded_request_preserves_method_path_query_body_and_host",
)
@pytest.mark.witnesses("only-session-cookie-stripped")
@pytest.mark.witnesses(
    "credential-not-forwarded",
    partial="witnesses the HTTP forward path with a co-present cookie; not every request or method",
)
def test_subdomain_forward_strips_session_cookie_before_proxying_to_backend(tmp_path: Path) -> None:
    """The plugin must NEVER forward its own session cookie to the agent's
    system_interface.

    Also witnesses ``authentication.preauth-on-agent-origins``: the request
    carries the exact preauth value as its session cookie on an agent origin
    and is treated as signed in there -- it is forwarded to the backend rather
    than refused (a signed-out agent-origin request never reaches a backend).

    The cookie value is the plugin's auth credential -- a backend that sees
    it could replay it against ``localhost:<plugin_port>`` and reach every
    other agent's subdomain (cookie auth is not bound per-agent). The
    forwarder explicitly strips ``mngr_forward_session=...`` from the
    outbound ``Cookie`` header; this regression test locks that in.
    """
    preauth = "opaque-preauth-cookie-value"
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    _register_default_service(resolver, "http://stub-backend")

    captured: list[httpx2.Request] = []

    async def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json={"ok": True})

    mock_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(_capture), follow_redirects=False)

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        # Replace the lifespan-created http_client with one whose transport we
        # control. Local agents (``ssh_info is None``) use ``app.state.http_client``
        # directly -- no SSH tunnel client to override.
        app.state.http_client = mock_client
        response = client.get(
            "/api/whatever",
            headers={
                # Two cookies on the same Cookie header: the plugin session
                # (must be stripped) and an unrelated one (must pass through).
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}; downstream_pref=keep-me",
            },
        )

    assert response.status_code == 200
    assert len(captured) == 1, f"expected exactly one forwarded request, got {len(captured)}"
    forwarded_cookie = captured[0].headers.get("cookie", "")
    assert MNGR_FORWARD_SESSION_COOKIE_NAME not in forwarded_cookie, (
        f"plugin session cookie leaked to backend in Cookie header: {forwarded_cookie!r}"
    )
    assert "downstream_pref=keep-me" in forwarded_cookie, (
        f"unrelated cookie was unexpectedly stripped: {forwarded_cookie!r}"
    )


@pytest.mark.witnesses("only-session-cookie-stripped")
@pytest.mark.witnesses(
    "credential-not-forwarded",
    partial="witnesses the HTTP forward path when the session cookie is the sole cookie; not every request or method",
)
def test_subdomain_forward_strips_session_cookie_when_only_session_cookie_present(
    tmp_path: Path,
) -> None:
    """When the plugin's session cookie is the *only* cookie on the request,
    the outbound request must end up with no Cookie header at all (not an
    empty-string Cookie that some backends might still parse).
    """
    preauth = "opaque-preauth-cookie-value"
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    _register_default_service(resolver, "http://stub-backend")

    captured: list[httpx2.Request] = []

    async def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json={"ok": True})

    mock_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(_capture), follow_redirects=False)

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/whatever",
            headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
        )

    assert response.status_code == 200
    assert len(captured) == 1
    assert "cookie" not in captured[0].headers, (
        f"Cookie header should be absent when only the session cookie was present, "
        f"got: {captured[0].headers.get('cookie')!r}"
    )


def test_is_loopback_url() -> None:
    """Direct unit coverage of the helper used by both forward handlers."""
    assert _is_loopback_url("http://localhost:8000")
    assert _is_loopback_url("http://localhost")
    assert _is_loopback_url("http://LOCALHOST:8000")
    assert _is_loopback_url("http://127.0.0.1:8000")
    assert _is_loopback_url("http://127.7.7.7:1234")
    assert _is_loopback_url("http://[::1]:8000")
    assert _is_loopback_url("http://0.0.0.0:8000")
    assert not _is_loopback_url("http://stub-backend:8000")
    assert not _is_loopback_url("http://10.0.0.5:8000")
    assert not _is_loopback_url("http://example.com")


@pytest.mark.parametrize(
    "loopback_url",
    [
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://[::1]:8000",
    ],
)
@pytest.mark.witnesses("forwarding.loopback-refused")
@pytest.mark.witnesses(
    "forwarding.never-serves-host-loopback",
    partial="witnesses the HTTP request surface only; the rule quantifies over every request and connection",
)
def test_subdomain_forward_routes_loopback_without_tunnel_to_recovery(
    tmp_path: Path,
    loopback_url: str,
) -> None:
    """A loopback registered URL with no SSH tunnel must route to recovery, not raw 502.

    This is what a stopped container looks like once discovery drops its SSH
    info. The handler still refuses to dial host loopback (security: PR 1482),
    but rather than returning raw 502 text it emits a ``CONNECT_ERROR``
    backend-failure envelope and serves the styled loader -- the same
    treatment as an SSH-tunnel setup failure -- so a consumer can drive its
    own recovery UI instead of the user seeing a raw error.
    """
    envelope_output = io.StringIO()
    preauth = "opaque-preauth-cookie-value"
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        envelope_output=envelope_output,
        preauth_cookie_value=preauth,
    )
    _register_default_service(resolver, loopback_url)

    captured: list[httpx2.Request] = []

    async def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json={"ok": True})

    mock_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(_capture), follow_redirects=False)

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/whatever",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "text/html,application/xhtml+xml",
            },
        )

    # HTML callers get the styled auto-refreshing loader, not raw 502 text.
    assert response.status_code == 503
    assert _is_waiting_page(response.text)
    assert captured == [], "request must NOT be forwarded to anything when loopback fallback is refused"
    # The failure envelope is what lets a consumer drive its recovery flow.
    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1
    payload = json.loads(lines[0])["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == "CONNECT_ERROR"


def test_subdomain_forward_allows_loopback_fallback_when_opted_in(tmp_path: Path) -> None:
    """``allow_host_loopback=True`` (the legacy DEV-mode escape hatch) restores the old fallback path."""
    preauth = "opaque-preauth-cookie-value"
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth, allow_host_loopback=True)
    _register_default_service(resolver, "http://127.0.0.1:8000")

    captured: list[httpx2.Request] = []

    async def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json={"ok": True})

    mock_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(_capture), follow_redirects=False)

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/whatever",
            headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
        )

    assert response.status_code == 200
    assert len(captured) == 1


def test_subdomain_forward_returns_retry_page_on_backend_connect_error(tmp_path: Path) -> None:
    """When the backend refuses the connection (system_interface still booting), HTML callers
    must get the auto-refresh retry page rather than a hard 502."""
    preauth = "opaque-preauth-cookie-value"
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    # Non-loopback URL so we don't trip the loopback-refusal path; the
    # retry-page behaviour is independent of that check.
    _register_default_service(resolver, "http://stub-backend")

    async def _refuse(request: httpx2.Request) -> httpx2.Response:
        del request
        raise httpx2.ConnectError("backend not yet listening")

    mock_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(_refuse), follow_redirects=False)

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        html_response = client.get(
            "/",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "text/html,application/xhtml+xml",
            },
        )
        json_response = client.get(
            "/api/something",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "application/json",
            },
        )

    # HTML navigations get the auto-refresh retry page so the user lands on
    # something useful instead of a hard 502.
    assert html_response.status_code == 503
    assert _is_waiting_page(html_response.text)
    # The loader re-attempts the workspace by polling in the background and
    # reloading once it answers (rather than a focus-stealing meta refresh).
    assert "fetch(" in html_response.text
    assert "location.reload" in html_response.text
    # Non-HTML callers get a plain 503 they can interpret programmatically.
    assert json_response.status_code == 503


@pytest.mark.parametrize(
    "condition, accepts_html",
    [
        ("not_yet_known", True),
        ("not_yet_known", False),
        ("cannot_be_reached", True),
        ("cannot_be_reached", False),
    ],
)
@pytest.mark.witnesses("forwarding.unavailable-503")
def test_unavailable_backend_answers_503_shaped_for_the_caller(
    tmp_path: Path, condition: str, accepts_html: bool
) -> None:
    """Before any response header arrives, a not-yet-known backend and one that
    cannot be reached are indistinguishable to the client: each is a clean 503,
    the styled loading page for a browser and a plain body with no redirect for
    a programmatic caller.

    Witnesses forwarding.unavailable-503 across all four example rows.
    """
    preauth = "preauth-503-shape"
    accept = "text/html,application/xhtml+xml" if accepts_html else "application/json"
    cookie = f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"

    if condition == "cannot_be_reached":
        # A known agent whose (registered) backend the proxy cannot reach: the
        # dial raises ConnectError before any response header arrives.
        instance_key = _make_test_instance_key()
        app, _captured, _env_out, mock_client = _make_forward_app_with_capture(
            tmp_path, instance_key, preauth, raise_error=httpx2.ConnectError
        )
        with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
            app.state.http_client = mock_client
            response = client.get("/", headers={"cookie": cookie, "accept": accept})
    else:
        # A known agent whose backend is not yet known: the requested service
        # origin has no registered backend, so the resolver returns nothing.
        app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
        instance_key = _register_default_service(resolver, "http://stub-default-service")
        with TestClient(app, base_url=_agent_origin("notyet"), follow_redirects=False) as client:
            response = client.get("/", headers={"cookie": cookie, "accept": accept})

    assert response.status_code == 503
    if accepts_html:
        assert _is_waiting_page(response.text)
    else:
        # A plain body, and no redirect: 503 is not a 3xx and carries no Location.
        assert not _is_waiting_page(response.text)
        assert "location" not in {header_name.lower() for header_name in response.headers}


@pytest.mark.witnesses(
    "forwarding.loading-page-self-heals",
    partial="asserts the page's self-healing poll+reload script and that the reload target answers; a real browser executing that script is out of the in-process HTTP surface",
)
def test_loading_page_self_heals_once_the_backend_answers(tmp_path: Path) -> None:
    """The loading page waits and enters the agent on its own once the backend answers.

    Witnesses forwarding.loading-page-self-heals at the HTTP surface: the served
    503 page carries a script that polls the origin in the background (fetch) and
    reloads itself (location.reload) when the backend answers -- the user never
    reloads manually -- and the URL that script reloads returns the workspace
    itself once the backend starts answering.
    """
    preauth = "preauth-self-heal"
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    _register_default_service(resolver, "http://stub-backend")

    is_backend_up = threading.Event()

    async def _backend(request: httpx2.Request) -> httpx2.Response:
        del request
        if not is_backend_up.is_set():
            raise httpx2.ConnectError("backend still starting")
        return httpx2.Response(200, text="workspace is up")

    mock_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(_backend), follow_redirects=False)
    cookie = f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"
    html_headers = {"cookie": cookie, "accept": "text/html,application/xhtml+xml"}

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        loading = client.get("/", headers=html_headers)
        # The page notices on its own and reloads itself when the backend answers.
        assert loading.status_code == 503
        assert _is_waiting_page(loading.text)
        assert "fetch(" in loading.text
        assert "location.reload" in loading.text

        # When that agent's backend starts answering, the URL the loader reloads
        # returns the workspace, so the page lands the user in the agent.
        is_backend_up.set()
        healed = client.get("/", headers=html_headers)
        assert healed.status_code == 200
        assert "workspace is up" in healed.text


# system_interface_backend_failure envelope + recovery redirect tests


def _make_forward_app_with_capture(
    tmp_path: Path,
    instance_key: AgentInstanceKey,
    preauth: str,
    *,
    backend_status: int = 200,
    raise_error: type[Exception] | None = None,
    backend_delay_seconds: float = 0.0,
    stall_notice_seconds: float = _STALL_NOTICE_SECONDS,
) -> tuple[FastAPI, list[httpx2.Request], io.StringIO, httpx2.AsyncClient]:
    capture: list[httpx2.Request] = []
    envelope_output = io.StringIO()
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        envelope_output=envelope_output,
        preauth_cookie_value=preauth,
        stall_notice_seconds=stall_notice_seconds,
    )
    resolver.add_known_agent(instance_key)
    resolver.update_services(instance_key, {"system_interface": "http://stub-backend"}, {})

    async def _capture(request: httpx2.Request) -> httpx2.Response:
        capture.append(request)
        if backend_delay_seconds > 0:
            await asyncio.sleep(backend_delay_seconds)
        if raise_error is not None:
            raise raise_error("simulated failure")
        return httpx2.Response(backend_status, content=b"hi")

    # Given production's timeout, so a captured request carries that rather
    # than httpx2's default. ``MockTransport`` never enforces one, so this
    # changes nothing for the tests that only look at status codes and
    # envelopes. The pool ceiling ``_managed_lifespan`` also sets is not
    # mirrored: httpx2 ignores ``limits`` when handed an explicit transport.
    mock_client = httpx2.AsyncClient(
        transport=_UnreadBodyMockTransport(_capture), follow_redirects=False, timeout=_PROXY_TIMEOUT
    )
    return app, capture, envelope_output, mock_client


def _envelope_lines(envelope_output: io.StringIO) -> list[str]:
    return [line for line in envelope_output.getvalue().splitlines() if line.strip()]


@pytest.mark.parametrize(
    "method, path, backend_status, preauth",
    [
        ("GET", "/api/state", 503, "preauth-cookie-1"),
        # The plugin does not interpret which status codes matter: it forwards
        # the response unchanged and surfaces the status for the consumer.
        ("GET", "/api/agents/agent-deadbeef/screen", 404, "preauth-cookie-404"),
        # Method-agnostic; it previously skipped non-GET 404s.
        ("POST", "/api/agents/agent-deadbeef/message", 404, "preauth-cookie-404-post"),
        # Application-layer 5xx too; it previously suppressed non-infrastructure
        # 500s, and now leaves that policy to the consumer.
        ("GET", "/api/state", 500, "preauth-cookie-500"),
    ],
    ids=("5xx", "404", "404-on-post", "application-500"),
)
def test_subdomain_forward_emits_error_response_for_any_non_2xx(
    tmp_path: Path, method: str, path: str, backend_status: int, preauth: str
) -> None:
    """Every non-2xx backend response emits exactly one ``ERROR_RESPONSE`` envelope carrying its status."""
    instance_key = _make_test_instance_key()
    app, _captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        backend_status=backend_status,
    )

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.request(
            method,
            path,
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "application/json",
            },
        )

    assert response.status_code == backend_status
    lines = _envelope_lines(env_out)
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope["stream"] == "forward"
    assert envelope["agent_id"] == str(instance_key.agent_id)
    payload = envelope["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == "ERROR_RESPONSE"
    assert payload["status_code"] == backend_status


def test_subdomain_forward_reports_a_shell_2xx_as_answered_once_per_interval(tmp_path: Path) -> None:
    """A shell backend that answers is reported as such -- once, however many requests it answers in the interval.

    A consumer whose own probes cannot reach the shell has no other way to learn
    that the machine is answering the renderer through this same proxy. The
    report is rate-limited here because the shell answers several requests a
    second under a live page, and one observation per interval says all there
    is to say. It is never a failure envelope.
    """
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-ok"
    app, _captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        backend_status=200,
    )

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        headers = {"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "application/json"}
        first_response = client.get("/api/state", headers=headers)
        second_response = client.get("/api/state", headers=headers)

    assert (first_response.status_code, second_response.status_code) == (200, 200)
    lines = _envelope_lines(env_out)
    assert len(lines) == 1, lines
    envelope = json.loads(lines[0])
    assert envelope["stream"] == "forward"
    assert envelope["agent_id"] == str(instance_key.agent_id)
    assert envelope["payload"]["type"] == "system_interface_backend_answered"
    assert envelope["payload"]["status_code"] == 200


def test_subdomain_forward_does_not_report_an_answer_from_a_non_shell_service(tmp_path: Path) -> None:
    """Only the shell's answers are evidence a readiness probe would have produced; another service's are not."""
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-chat"
    app, _captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        backend_status=200,
    )
    app.state.resolver.update_services(
        instance_key,
        {"system_interface": "http://stub-backend", "chat": "http://stub-backend"},
        {"chat-abc123": "chat"},
    )

    with TestClient(app, base_url=_agent_origin("chat-abc123"), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/state",
            headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "application/json"},
        )

    assert response.status_code == 200
    assert _envelope_lines(env_out) == []


def test_subdomain_forward_reports_a_shell_event_stream_that_opened_as_answered(tmp_path: Path) -> None:
    """The streaming path reports the shell answering too: an SSE stream the backend opened is a 2xx it served."""
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-sse-ok"
    app, _captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        backend_status=200,
    )

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        with client.stream(
            "GET",
            "/api/events",
            headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "text/event-stream"},
        ) as response:
            body = response.read()

    assert response.status_code == 200
    assert body == b"hi"
    lines = _envelope_lines(env_out)
    assert len(lines) == 1, lines
    payload = json.loads(lines[0])["payload"]
    assert payload["type"] == "system_interface_backend_answered"
    assert payload["status_code"] == 200


def test_subdomain_forward_emits_system_interface_backend_failure_on_sse_startup_disconnect(tmp_path: Path) -> None:
    """``RemoteProtocolError`` on an SSE-startup ``send()`` must emit ``CONNECT_ERROR``.

    Regression test: previously, an SSE-style request (``Accept: text/event-stream``)
    whose backend died between SSH-tunnel accept and channel-open would surface
    ``httpx2.RemoteProtocolError`` from ``http_client.send(..., stream=True)``.
    That exception was not caught by the SSE branch (only ``ConnectError``
    and ``TimeoutException`` were), so it bubbled up through starlette as a
    500 and no failure envelope was emitted -- meaning a consumer had no
    signal to drive recovery.
    """
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-sse-startup"
    app, _captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        raise_error=httpx2.RemoteProtocolError,
    )

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/events",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "text/event-stream",
            },
        )

    assert response.status_code == 503
    lines = _envelope_lines(env_out)
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope["stream"] == "forward"
    assert envelope["agent_id"] == str(instance_key.agent_id)
    payload = envelope["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == "CONNECT_ERROR"


def test_subdomain_forward_returns_plain_503_for_non_html_on_connect_failure(tmp_path: Path) -> None:
    """Non-HTML callers (API clients) get the plain 503 with no location header."""
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-json"
    app, _captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        raise_error=httpx2.ConnectError,
    )

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/state",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "application/json",
            },
        )

    assert response.status_code == 503
    assert "location" not in {k.lower() for k in response.headers}


@pytest.mark.witnesses(
    "forwarding.wedged-backend-504",
    partial="the SSE-startup variant of a backend that accepts but never answers; the buffered variant is witnessed separately",
)
def test_subdomain_forward_emits_system_interface_backend_failure_on_sse_startup_timeout(tmp_path: Path) -> None:
    """``TimeoutException`` on an SSE-startup ``send()`` must emit ``CONNECT_ERROR``.

    Regression test: a wedged-but-listening backend produces a
    ``httpx2.TimeoutException`` (not ``ConnectError``) when ``send(..., stream=True)``
    waits for response headers that never arrive. Without an envelope a
    consumer would have no signal that a hung-in-user-code backend is
    failing.
    """
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-sse-timeout"
    app, _captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        raise_error=httpx2.ConnectTimeout,
    )

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/events",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "text/event-stream",
            },
        )

    assert response.status_code == 504
    lines = _envelope_lines(env_out)
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope["stream"] == "forward"
    assert envelope["agent_id"] == str(instance_key.agent_id)
    payload = envelope["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == "CONNECT_ERROR"


@pytest.mark.witnesses("forwarding.wedged-backend-504")
def test_subdomain_forward_emits_system_interface_backend_failure_on_non_sse_timeout(tmp_path: Path) -> None:
    """``TimeoutException`` on a non-SSE backend request must emit ``CONNECT_ERROR``.

    Regression test: covers the non-streaming path counterpart to the
    SSE-startup timeout case. Both paths previously returned a 504 with
    no failure envelope, so the chrome health SSE never saw a tick toward
    STUCK for hung backends.
    """
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-json-timeout"
    app, _captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        raise_error=httpx2.ConnectTimeout,
    )

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/state",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "application/json",
            },
        )

    assert response.status_code == 504
    lines = _envelope_lines(env_out)
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope["stream"] == "forward"
    assert envelope["agent_id"] == str(instance_key.agent_id)
    payload = envelope["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == "CONNECT_ERROR"


def test_sse_backend_requests_keep_a_tighter_read_budget_than_buffered_ones(tmp_path: Path) -> None:
    """SSE pins its own read budget instead of riding along on the buffered backstop.

    The buffered path's backstop is long enough that a silent backend is not
    evidence of anything, which is the point -- a user app endpoint may
    legitimately take that long. An SSE producer may not: it is expected to
    heartbeat, so a silent stream is the fastest signal a wedged backend gives.
    Only the per-request override on the SSE ``build_request`` keeps the two
    apart, and losing it fails nothing else: the other SSE timeout test raises
    its ``ReadTimeout`` from the transport, so it passes under any budget.
    """
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-read-budget"
    app, captured, _env_out, mock_client = _make_forward_app_with_capture(tmp_path, instance_key, preauth)

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        cookie = f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"
        sse_response = client.get("/api/events", headers={"cookie": cookie, "accept": "text/event-stream"})
        buffered_response = client.get("/api/state", headers={"cookie": cookie, "accept": "application/json"})

    assert sse_response.status_code == 200
    assert buffered_response.status_code == 200
    sse_request, buffered_request = captured
    assert sse_request.extensions["timeout"]["read"] == _SSE_READ_TIMEOUT_SECONDS
    assert buffered_request.extensions["timeout"]["read"] == _PROXY_BACKSTOP_TIMEOUT_SECONDS


def test_subdomain_forward_reports_a_stalled_backend_without_abandoning_the_request(tmp_path: Path) -> None:
    """A backend slower than the stall window emits ``STALLED`` but still delivers its response.

    The stall notice exists so a consumer can start probing a possibly-wedged
    workspace. It must not double as a request deadline: an endpoint that
    legitimately takes longer than the window has to survive, and a window that
    cancelled at its own expiry would kill it.
    """
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-stall"
    app, _captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        backend_delay_seconds=0.5,
        stall_notice_seconds=0.05,
    )

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/slow",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "application/json",
            },
        )

    assert response.status_code == 200
    assert response.content == b"hi"
    payloads = [json.loads(line)["payload"] for line in _envelope_lines(env_out)]
    failures = [payload for payload in payloads if payload["type"] == "system_interface_backend_failure"]
    assert len(failures) == 1
    assert failures[0]["reason"] == "STALLED"
    assert failures[0]["status_code"] is None
    # A stall is not a failure: the answer that eventually came is reported as one.
    assert [payload["type"] for payload in payloads if payload not in failures] == [
        "system_interface_backend_answered"
    ]


# Longer than any virtual clock in this file is advanced to, so a client
# disconnect scheduled this far out never arrives.
_NEVER_ON_A_VIRTUAL_CLOCK_SECONDS: Final[float] = 3600.0


class _VirtualClockEventLoop(asyncio.SelectorEventLoop):
    """A selector loop whose clock only advances when a test tells it to.

    The stall timer is armed with ``loop.call_later``, so its deadline is read
    off this clock. Freezing it lets a request run to completion -- and disarm
    the timer -- before the deadline is ever reached; advancing it past the
    deadline afterwards is what checks the disarm. A real timer short enough to
    wait out would instead race the request against CI scheduling jitter.
    """

    def __init__(self) -> None:
        super().__init__()
        self._now_seconds = 0.0

    def time(self) -> float:
        return self._now_seconds

    def advance(self, seconds: float) -> None:
        self._now_seconds += seconds


def test_subdomain_forward_emits_no_stall_envelope_when_the_backend_answers_in_time(tmp_path: Path) -> None:
    """A backend that answers inside the stall window must not enroll the agent for probing.

    Guards the cancel half of the timer: leaving it armed would emit a
    ``STALLED`` envelope for every healthy request and keep every workspace
    permanently enrolled as a probe suspect. Driven on a hand-advanced clock
    (see ``_VirtualClockEventLoop``) so the check is deterministic.
    """
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-no-stall"
    stall_notice_seconds = 0.05
    app, _captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        backend_delay_seconds=0.0,
        stall_notice_seconds=stall_notice_seconds,
    )
    app.state.http_client = mock_client
    app.state.ssh_http_clients = {}
    app.state.ssh_http_clients_lock = threading.Lock()

    loop = _VirtualClockEventLoop()
    try:
        _elapsed, _sent_types, sent_status = loop.run_until_complete(
            _drive_request_through_asgi(
                app, "/api/quick", preauth, disconnect_after_seconds=_NEVER_ON_A_VIRTUAL_CLOCK_SECONDS
            )
        )
        # The request has returned, so the handler has disarmed the timer. Move
        # past the deadline it was armed for and let the loop run whatever is
        # due: a timer left armed fires here, a disarmed one stays silent.
        loop.advance(stall_notice_seconds + 1.0)
        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()

    assert sent_status == 200
    assert [json.loads(line)["payload"]["type"] for line in _envelope_lines(env_out)] == [
        "system_interface_backend_answered"
    ], "the stall timer outlived the request it was armed for"


def _make_forward_request_scope(path: str, preauth: str, accept_header: bytes = b"application/json") -> dict[str, Any]:
    """Build the ASGI scope for one authenticated request to an agent's forward origin."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.1"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", f"{_TEST_AGENT_ID}.localhost:{_LISTEN_PORT}".encode("utf-8")),
            (b"cookie", f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}".encode("utf-8")),
            (b"accept", accept_header),
        ],
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", _LISTEN_PORT),
    }


async def _drive_request_through_asgi(
    app: FastAPI,
    path: str,
    preauth: str,
    disconnect_after_seconds: float,
    accept_header: bytes = b"application/json",
) -> tuple[float, list[str], int | None]:
    """Run one request through ``app``'s ASGI interface, the client giving up after a delay.

    ``TestClient`` cannot express a mid-flight disconnect: its receive channel
    only yields ``http.disconnect`` once the response is complete, which is
    exactly the ordering the disconnect tests are about. The disconnect is
    scheduled on the event loop's own clock, so a delay that clock never reaches
    is a client that never gives up at all. Returns how long the app took, the
    message types it sent back, and the status it started the response with
    (``None`` if it never started one).
    """
    sent_types: list[str] = []
    sent_status: int | None = None
    is_body_delivered = False

    async def _receive() -> Message:
        nonlocal is_body_delivered
        if not is_body_delivered:
            is_body_delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.sleep(disconnect_after_seconds)
        return {"type": "http.disconnect"}

    async def _send(message: Message) -> None:
        nonlocal sent_status
        sent_types.append(str(message["type"]))
        if message["type"] == "http.response.start":
            sent_status = int(message["status"])

    scope = _make_forward_request_scope(path, preauth, accept_header)
    started_at = time.monotonic()
    await app(scope, _receive, _send)
    return time.monotonic() - started_at, sent_types, sent_status


@pytest.mark.parametrize(
    "path, accept_header, preauth",
    [
        # Buffered: the handler never reads the receive channel, so the
        # disconnect goes unnoticed and the request runs on to the backstop.
        ("/api/state", b"application/json", "preauth-cookie-disconnect"),
        # SSE: starlette guards the body once the streaming response exists
        # (hypercorn advertises ASGI spec 2.1, so ``StreamingResponse.__call__``
        # races ``listen_for_disconnect``), but nothing guarded the window
        # before it -- opening the backend stream -- so a client that left
        # during the handoff held its pooled connection until the read budget.
        ("/api/events", b"text/event-stream", "preauth-cookie-sse-disconnect"),
    ],
    ids=("buffered", "sse-handoff"),
)
def test_subdomain_forward_abandons_the_backend_when_the_client_gives_up(
    tmp_path: Path, path: str, accept_header: bytes, preauth: str
) -> None:
    """A client that disconnects releases the backend request instead of pinning it.

    minds' health probe allows a workspace 2 seconds and then hangs up, but the
    plugin-side handler outlives that timeout. Left running to the backstop,
    those abandoned probes accumulate at roughly one every four seconds against
    the proxy's connection pool, and for a remote agent each one also pins an
    SSH channel and its relay thread.
    """
    instance_key = _make_test_instance_key()
    app, captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        # Far longer than the disconnect, so finishing early can only mean the
        # request was abandoned rather than awaited.
        backend_delay_seconds=5.0,
    )
    app.state.http_client = mock_client
    app.state.ssh_http_clients = {}
    app.state.ssh_http_clients_lock = threading.Lock()

    elapsed_seconds, sent_types, sent_status = asyncio.run(
        _drive_request_through_asgi(app, path, preauth, disconnect_after_seconds=0.05, accept_header=accept_header)
    )

    assert elapsed_seconds < 2.0, "the handler waited for the backend instead of abandoning the request"
    assert sent_types == ["http.response.start", "http.response.body"]
    # 499, not the 504 a genuinely-timed-out backend gets: nothing answered
    # wrongly here, the client stopped listening. The status is only there to
    # end the ASGI exchange, but it must not claim success or blame the backend.
    assert sent_status == 499
    assert len(captured) == 1, "the backend request should have been started before being abandoned"
    # A client hanging up says nothing about the backend's health.
    assert _envelope_lines(env_out) == []


class _FailingTunnelManager(SSHTunnelManager):
    """SSHTunnelManager whose tunnel setup always fails, simulating a stopped container.

    A stopped agent container still has a resolver entry (stop is not destroy),
    so the forward handler resolves a target with ssh_info and then fails when
    opening the SSH tunnel -- exactly the path a stopped container exercises.
    ``phase`` picks which side of the tunnel the failure is attributed to; the
    forward reads it to decide whether the agent's host is implicated at all.
    """

    phase: SSHTunnelPhase = Field(
        default=SSHTunnelPhase.HOST_CONNECT, description="Phase to tag the simulated failure with"
    )

    def get_tunnel_socket_path(self, ssh_info: RemoteSSHInfo, remote_host: str, remote_port: int) -> Path:
        raise SSHTunnelError(f"Unable to connect to port {remote_port} on {remote_host}", self.phase)


@pytest.mark.parametrize(
    "phase, expected_reason",
    [
        # The tunnel was dialed and the host did not answer -- a stopped
        # container, a host that went away. Evidence about the workspace.
        (SSHTunnelPhase.HOST_CONNECT, "CONNECT_ERROR"),
        # This device could not build its own end (no known_hosts to pin
        # against, a socket that would not bind). Every one is raised against
        # this device's own filesystem or socket table, so nothing here is
        # evidence about the workspace at all.
        (SSHTunnelPhase.LOCAL_SETUP, "TUNNEL_SETUP_FAILED"),
    ],
)
def test_subdomain_forward_emits_failure_on_ssh_tunnel_setup_error(
    tmp_path: Path, phase: SSHTunnelPhase, expected_reason: str
) -> None:
    """An SSH-tunnel setup failure must emit a failure envelope naming which side failed, and serve the loader.

    Regression test: previously this path returned a raw 502 with no failure
    envelope, so a consumer had no signal to drive recovery -- the user just
    saw raw "SSH tunnel failed" text. The reason is split by phase because both
    failures raise the same exception type here, and reading a local trust-material
    failure as CONNECT_ERROR is what makes minds blame (and "restart") a
    workspace that was answering all along.
    """
    envelope_output = io.StringIO()
    preauth = "preauth-cookie-tunnel-fail"
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        tunnel_manager=_FailingTunnelManager(phase=phase),
        envelope_output=envelope_output,
        preauth_cookie_value=preauth,
    )
    # Non-loopback URL + ssh_info so the handler takes the SSH-tunnel path.
    instance_key = _register_default_service(resolver, "http://stub-backend:8000")
    resolver.update_ssh_info(
        instance_key,
        RemoteSSHInfo(user="root", host="stub-host", port=22, key_path=tmp_path / "fake_key"),
    )

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        html_response = client.get(
            "/",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "text/html,application/xhtml+xml",
            },
        )

    # HTML callers get the styled auto-refreshing loader, not raw 502 text.
    assert html_response.status_code == 503
    assert _is_waiting_page(html_response.text)
    # The failure envelope is what lets a consumer drive its recovery flow.
    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope["stream"] == "forward"
    assert envelope["agent_id"] == str(instance_key.agent_id)
    payload = envelope["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == expected_reason
    # The verbatim text is what the recovery card shows the user; a category
    # name alone leaves a broken install undiagnosable from the app.
    assert "Unable to connect to port 8000 on stub-backend" in payload["detail"]


@pytest.mark.witnesses("forwarding.ws-backend-unavailable")
@pytest.mark.witnesses(
    "forwarding.ws-refused-at-handshake",
    partial=(
        "witnesses the unreachable-backend refusal cause (closed before accept, so the client sees a "
        "failed upgrade rather than an accepted socket); the 'carries no reason on the WebSocket layer' "
        "clause is RFC/browser-level and not observable through the in-process ASGI test client"
    ),
)
@pytest.mark.parametrize(
    "phase, expected_reason",
    [
        (SSHTunnelPhase.HOST_CONNECT, "CONNECT_ERROR"),
        (SSHTunnelPhase.LOCAL_SETUP, "TUNNEL_SETUP_FAILED"),
    ],
)
def test_subdomain_forward_websocket_emits_failure_on_ssh_tunnel_setup_error(
    tmp_path: Path, phase: SSHTunnelPhase, expected_reason: str
) -> None:
    """A websocket whose SSH-tunnel setup fails must emit the same phase-split reason as the HTTP path.

    The websocket analogue of
    ``test_subdomain_forward_emits_failure_on_ssh_tunnel_setup_error``: a
    stopped container still has a resolver entry, so the handler resolves a
    target with ssh_info and then fails opening the tunnel, closing the socket
    before ``accept()``.

    Regression test: the websocket forward path used to close the socket
    without emitting a failure envelope, unlike the HTTP path. An agent whose
    only live channel is a websocket -- an already-loaded SPA after its system
    interface dies -- would then leave minds blind to the dead backend: the
    agent was never enrolled as a probe suspect, so it never reached STUCK and
    the chrome never redirected to the recovery page.
    """
    envelope_output = io.StringIO()
    preauth = "preauth-cookie-ws-tunnel-fail"
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        tunnel_manager=_FailingTunnelManager(phase=phase),
        envelope_output=envelope_output,
        preauth_cookie_value=preauth,
    )
    # Non-loopback URL + ssh_info so the handler takes the SSH-tunnel path,
    # where the failing tunnel manager raises during tunnel setup.
    instance_key = _register_default_service(resolver, "http://stub-backend:8000")
    resolver.update_ssh_info(
        instance_key,
        RemoteSSHInfo(user="root", host="stub-host", port=22, key_path=tmp_path / "fake_key"),
    )

    with TestClient(app, base_url=_agent_origin()) as client:
        # ``websocket_connect`` ignores ``base_url`` and builds the URL against
        # ``ws://testserver``, so the agent subdomain must be in the URL itself
        # for the handler to route on the right host header. The handler closes
        # the socket before accepting, which the test client surfaces as a
        # WebSocketDisconnect on connect.
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                f"ws://{_TEST_AGENT_ID}.localhost:18421/api/ws",
                headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
            ):
                pass

    # The failure envelope is what lets minds enroll the agent as a probe
    # suspect and drive its recovery flow.
    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope["stream"] == "forward"
    assert envelope["agent_id"] == str(instance_key.agent_id)
    payload = envelope["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == expected_reason


@pytest.mark.witnesses(
    "forwarding.never-serves-host-loopback",
    partial="witnesses the WebSocket connection surface only; the rule quantifies over every request and connection",
)
def test_subdomain_forward_websocket_refuses_loopback_without_tunnel(tmp_path: Path) -> None:
    """A websocket to a loopback backend with no SSH tunnel must be refused, not dialed on the proxy's host.

    The WebSocket analogue of
    ``test_subdomain_forward_routes_loopback_without_tunnel_to_recovery``: a
    loopback registered URL with no tunnel is what a stopped container looks
    like once discovery drops its SSH info, and dialing the proxy's own
    loopback there would serve whatever happens to be listening locally. The
    handler refuses to dial, closes the socket with the retry code, and emits a
    ``CONNECT_ERROR`` backend-failure envelope.
    """
    envelope_output = io.StringIO()
    preauth = "preauth-cookie-ws-loopback-refused"
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        envelope_output=envelope_output,
        preauth_cookie_value=preauth,
    )
    # Loopback URL with no ssh_info: the handler resolves a loopback target with
    # no tunnel, so it takes the loopback-refusal path rather than dialing.
    _register_default_service(resolver, "http://127.0.0.1:8000")

    with TestClient(app, base_url=_agent_origin()) as client:
        # The handler closes the socket before accepting, which the test client
        # surfaces as a WebSocketDisconnect on connect.
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(
                f"ws://{_TEST_AGENT_ID}.localhost:18421/api/ws",
                headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
            ):
                pass

    # 1013 (try again later) plus the loopback-refused reason: the backend is
    # treated as unavailable, and the refusal is the loopback path specifically
    # rather than some other close.
    assert exc_info.value.code == 1013
    assert exc_info.value.reason == _WS_CLOSE_REASON_LOOPBACK_REFUSED
    # The failure envelope is what lets a consumer drive its recovery flow.
    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1
    payload = json.loads(lines[0])["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == "CONNECT_ERROR"


class _AcceptThenCloseTunnelManager(SSHTunnelManager):
    """Tunnel manager whose socket accepts a connection and immediately closes it.

    This is what a forward tunnel does to an in-flight connection either way an
    open can fail: ``_open_and_relay`` closes the accepted socket without ever
    speaking HTTP. The ``websockets`` client reports that as ``InvalidMessage``,
    not as an ``OSError``.

    Which failure it was is invisible in the socket, which is the whole reason
    the tunnel layer counts refusals separately. When ``is_refusal_recorded``
    is on, the accept loop records a refusal against the tunnel key the forward
    asked for -- exactly as ``_open_and_relay`` does when sshd answers and
    refuses the inner port -- before closing, so the two cases stay
    byte-identical on the wire and differ only in that count.
    """

    is_refusal_recorded: bool = Field(
        default=False, description="Whether each accepted connection counts as a refused channel open"
    )

    _socket_tmpdir: tempfile.TemporaryDirectory[str] = PrivateAttr()
    _socket_path: Path = PrivateAttr()
    _server: socket_module.socket = PrivateAttr()
    _stop: threading.Event = PrivateAttr(default_factory=threading.Event)
    _thread: threading.Thread = PrivateAttr()
    _requested_tunnel_key: str | None = PrivateAttr(default=None)

    def model_post_init(self, __context: object) -> None:
        # Not pytest's tmp_path: on macOS that lives under /var/folders/... and
        # overflows AF_UNIX's sun_path on its own, so the socket is placed by
        # the same rule the manager under test uses for its own.
        self._socket_tmpdir = _create_short_path_tmpdir("mngr-fwd-ws-test-")
        self._socket_path = Path(self._socket_tmpdir.name) / "accept-then-close.sock"
        self._server = _create_tunnel_listener(self._socket_path)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            requested_tunnel_key = self._requested_tunnel_key
            if self.is_refusal_recorded and requested_tunnel_key is not None:
                self._record_backend_refusal(requested_tunnel_key)
            conn.close()

    def get_tunnel_socket_path(self, ssh_info: RemoteSSHInfo, remote_host: str, remote_port: int) -> Path:
        self._requested_tunnel_key = f"{ssh_info.host}:{ssh_info.port}->{remote_host}:{remote_port}"
        return self._socket_path

    def cleanup(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5.0)
        self._server.close()
        self._socket_tmpdir.cleanup()
        super().cleanup()


@pytest.mark.parametrize(
    "is_refusal_recorded, expected_reason",
    [
        # The tunnel retired itself under the handshake (its SSH transport
        # stopped answering): nothing was learned about the inner port.
        (False, "CONNECT_ERROR"),
        # sshd answered and refused the channel to the inner port: the host is
        # reachable and its server is not listening.
        (True, "BACKEND_NOT_LISTENING"),
    ],
)
def test_websocket_emits_failure_when_backend_closes_during_handshake(
    tmp_path: Path, is_refusal_recorded: bool, expected_reason: str
) -> None:
    """A backend that closes mid-handshake must emit a failure envelope, not escape as an ASGI error.

    Regression test for the same class of bug as
    ``test_websocket_forward_emits_failure_on_ssh_tunnel_setup_error``, reached
    by a different exception. There the tunnel fails to open; here it opens and
    then dies under the handshake, which is what happens when the tunnel retires
    itself after its SSH transport stops answering (a laptop resumed from sleep).

    ``websockets`` reports that as ``InvalidMessage`` (with an ``EOFError``
    as its ``__cause__``), which descends from ``WebSocketException`` rather
    than ``OSError``, so it used to slip past the handler's ``except`` and
    escape into the ASGI framework. The cost was the same one that test
    describes -- no envelope, so minds never enrolled the agent as a probe
    suspect -- plus the client never received the 1011 close that tells it to
    reconnect promptly.
    """
    envelope_output = io.StringIO()
    preauth = "preauth-cookie-ws-handshake-eof"
    tunnel_manager = _AcceptThenCloseTunnelManager(is_refusal_recorded=is_refusal_recorded)
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        tunnel_manager=tunnel_manager,
        envelope_output=envelope_output,
        listen_port=18422,
        preauth_cookie_value=preauth,
    )
    # Non-loopback URL + ssh_info so the handler takes the SSH-tunnel path.
    instance_key = _register_default_service(resolver, "http://stub-backend:8000")
    resolver.update_ssh_info(
        instance_key,
        RemoteSSHInfo(user="root", host="stub-host", port=22, key_path=tmp_path / "fake_key"),
    )

    try:
        with TestClient(app, base_url=_agent_origin(port=18422)) as client:
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(
                    f"ws://{_TEST_AGENT_ID}.localhost:18422/api/ws",
                    headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
                ):
                    pass
    finally:
        tunnel_manager.cleanup()

    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope["agent_id"] == str(instance_key.agent_id)
    payload = envelope["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == expected_reason


@pytest.mark.parametrize(
    "is_refusal_recorded, expected_reason",
    [
        (False, "CONNECT_ERROR"),
        (True, "BACKEND_NOT_LISTENING"),
    ],
)
def test_http_forward_reports_a_refused_channel_as_the_backend_not_listening(
    tmp_path: Path, is_refusal_recorded: bool, expected_reason: str
) -> None:
    """A refused ``direct-tcpip`` open must be tellable from a host that could not be reached.

    Both reach the proxy as the tunnel socket closing under an in-flight
    request, so the exception is identical (``RemoteProtocolError``); only the
    refusal the tunnel layer recorded separates them. The distinction is the
    passive replacement for the deleted in-container LISTEN scan: it says the
    container is up and its server is not, at every retry rather than once.
    """
    envelope_output = io.StringIO()
    preauth = "preauth-cookie-http-refused-channel"
    tunnel_manager = _AcceptThenCloseTunnelManager(is_refusal_recorded=is_refusal_recorded)
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        tunnel_manager=tunnel_manager,
        envelope_output=envelope_output,
        listen_port=18423,
        preauth_cookie_value=preauth,
    )
    # Non-loopback URL + ssh_info so the handler takes the SSH-tunnel path.
    instance_key = _register_default_service(resolver, "http://stub-backend:8000")
    resolver.update_ssh_info(
        instance_key,
        RemoteSSHInfo(user="root", host="stub-host", port=22, key_path=tmp_path / "fake_key"),
    )

    try:
        with TestClient(app, base_url=_agent_origin(port=18423), follow_redirects=False) as client:
            response = client.get(
                "/api/state",
                headers={
                    "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                    "accept": "application/json",
                },
            )
    finally:
        tunnel_manager.cleanup()

    assert response.status_code == 503
    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1
    payload = json.loads(lines[0])["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == expected_reason


@contextmanager
def _refusing_tunnel_socket() -> Generator[Path, None, None]:
    """A tunnel socket path that refuses every connection before it is accepted.

    The socket file stays in place after its listener closes, so a dial gets
    ``ECONNREFUSED`` on both macOS and Linux -- the same refusal macOS gives a
    connection that finds a live listener's queue full.
    """
    with _create_short_path_tmpdir("mngr-fwd-refuse-test-") as tmpdir:
        socket_path = Path(tmpdir) / "refusing.sock"
        _create_tunnel_listener(socket_path).close()
        yield socket_path


def _make_refusing_tunnel_app(
    tmp_path: Path, socket_path: Path, preauth: str, listen_port: int
) -> tuple[FastAPI, io.StringIO]:
    envelope_output = io.StringIO()
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        tunnel_manager=_FixedSocketTunnelManager(reported_socket_path=socket_path),
        envelope_output=envelope_output,
        listen_port=listen_port,
        preauth_cookie_value=preauth,
    )
    instance_key = _register_default_service(resolver, "http://stub-backend:8000")
    resolver.update_ssh_info(
        instance_key,
        RemoteSSHInfo(user="root", host="stub-host", port=22, key_path=tmp_path / "fake_key"),
    )
    return app, envelope_output


@pytest.mark.parametrize(
    "is_socket_file_present, expected_answer_reason, expected_failure_reason",
    [
        # Refused outright: this device turned the connection away.
        (True, ProxyAnswerReason.LOCAL_TUNNEL_REFUSED, "LOCAL_TUNNEL_REFUSED"),
        # No socket file: the tunnel retired under the dial, which happens when
        # its SSH transport failed, so the host stays implicated.
        (False, ProxyAnswerReason.NOT_ANSWERING, "CONNECT_ERROR"),
    ],
)
def test_http_forward_classifies_a_failed_local_tunnel_dial_by_whether_the_socket_refused(
    tmp_path: Path,
    is_socket_file_present: bool,
    expected_answer_reason: ProxyAnswerReason,
    expected_failure_reason: str,
) -> None:
    """A dial this device's own tunnel socket refused says nothing about the agent's host.

    The host's refusal of the inner port reaches the proxy as the socket
    accepting and then closing, so a tunneled dial refused before it was
    accepted is this device's: macOS refuses one that finds the queue full.
    """
    preauth = "preauth-cookie-http-local-refusal"
    with _refusing_tunnel_socket() as socket_path:
        if not is_socket_file_present:
            socket_path.unlink()
        app, envelope_output = _make_refusing_tunnel_app(tmp_path, socket_path, preauth, listen_port=18425)
        with TestClient(app, base_url=_agent_origin(port=18425), follow_redirects=False) as client:
            response = client.get(
                "/api/state",
                headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "application/json"},
            )

    assert response.status_code == 503
    assert response.headers[PROXY_REASON_HEADER] == expected_answer_reason.value
    assert response.headers[REQUEST_SENT_HEADER] == "no"
    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1
    payload = json.loads(lines[0])["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == expected_failure_reason


def test_websocket_reports_a_refused_local_tunnel_dial_as_this_devices_failure(tmp_path: Path) -> None:
    """The WebSocket path reads a refused local tunnel dial the same way the HTTP path does."""
    preauth = "preauth-cookie-ws-local-refusal"
    with _refusing_tunnel_socket() as socket_path:
        app, envelope_output = _make_refusing_tunnel_app(tmp_path, socket_path, preauth, listen_port=18426)
        with TestClient(app, base_url=_agent_origin(port=18426)) as client:
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(
                    f"ws://{_TEST_AGENT_ID}.localhost:18426/api/ws",
                    headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
                ):
                    pass

    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1
    payload = json.loads(lines[0])["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == "LOCAL_TUNNEL_REFUSED"


def test_local_dial_refusal_check_terminates_on_a_chain_that_loops_through_a_cause() -> None:
    """Re-raising an exception while handling one raised from it links the two both ways."""
    with pytest.raises(ConnectionResetError) as exc_info:
        try:
            raise ConnectionResetError("reset")
        except ConnectionResetError as reset:
            try:
                raise httpx2.ConnectError("dial failed") from reset
            except httpx2.ConnectError:
                raise reset from None
    reset_error = exc_info.value
    assert reset_error.__context__ is not None and reset_error.__context__.__cause__ is reset_error

    assert _is_local_dial_refusal(reset_error) is False


# How long the failing backend below waits for the proxy to connect, and the
# ceiling on how long it holds a stalled body open. Generous for the accept,
# which only ever elapses when the request never arrives -- i.e. the test is
# already failing -- and the serving thread is a daemon that must not outlive
# the test either way.
_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS: Final[float] = 10.0

# A ``content-length`` deliberately larger than the bytes actually sent, so the
# body is unmistakably incomplete when the connection dies or stalls under it.
_TRUNCATED_BODY_HEAD = b"HTTP/1.1 200 OK\r\ncontent-length: 64\r\n\r\npartial"


class _BackendFailureMode(UpperCaseStrEnum):
    """How the stub backend below fails the one connection it serves.

    The two resets are what make their tests say the same thing on every
    platform. A peer that merely closes is a clean EOF on macOS and, when it
    still holds the unread request, an RST on Linux -- so an ordinary close
    reaches httpx2 as ``RemoteProtocolError`` on one and ``ReadError`` on the
    other. Draining the request first and closing under ``SO_LINGER`` with a
    zero timeout produces the RST (and so the ``ReadError``) on both.

    ``STALL_AFTER_HEADERS`` answers and then simply stops, which httpx2 reports
    as a ``ReadTimeout`` from under the body -- the same exception a backend
    that never sent headers raises, so only the phase separates the two.
    """

    RESET_BEFORE_HEADERS = auto()
    RESET_AFTER_HEADERS = auto()
    STALL_AFTER_HEADERS = auto()


def _arm_reset_on_close(conn: socket_module.socket) -> None:
    """Make this socket's close send an RST rather than a FIN."""
    conn.setsockopt(socket_module.SOL_SOCKET, socket_module.SO_LINGER, struct.pack("ii", 1, 0))


def _drain_request(conn: socket_module.socket) -> None:
    """Read one whole HTTP/1.1 request, its ``Content-Length`` body included.

    A request body can arrive in a later segment than the head. Left unread, a
    reset discards the backend's own answer on the proxy's side before the
    proxy reads it, so a reset meant to come after the headers would read as
    one before them.
    """
    received = b""
    while b"\r\n\r\n" not in received:
        chunk = conn.recv(65536)
        if not chunk:
            return
        received += chunk
    head, _, body = received.partition(b"\r\n\r\n")
    content_length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            content_length = int(value.strip())
    while len(body) < content_length:
        chunk = conn.recv(65536)
        if not chunk:
            return
        body += chunk


@contextmanager
def _failing_backend(mode: _BackendFailureMode) -> Generator[int, None, None]:
    """Serve one loopback connection that fails in ``mode``, yielding the port to point a backend URL at."""
    server = socket_module.socket(socket_module.AF_INET, socket_module.SOCK_STREAM)
    server.setsockopt(socket_module.SOL_SOCKET, socket_module.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    server.settimeout(_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS)
    port = int(server.getsockname()[1])
    is_released = threading.Event()

    def _serve() -> None:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        with conn:
            # Drain the request so a reset below is this backend's own choice
            # rather than a side effect of closing on unread data.
            _drain_request(conn)
            match mode:
                case _BackendFailureMode.RESET_BEFORE_HEADERS:
                    _arm_reset_on_close(conn)
                case _BackendFailureMode.RESET_AFTER_HEADERS:
                    conn.sendall(_TRUNCATED_BODY_HEAD)
                    _arm_reset_on_close(conn)
                case _BackendFailureMode.STALL_AFTER_HEADERS:
                    conn.sendall(_TRUNCATED_BODY_HEAD)
                    # Hold the rest of the body back so the proxy's own read
                    # budget is what ends the request. Released on teardown.
                    is_released.wait(_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        is_released.set()
        # Joined past the accept timeout before the listener is closed: a test
        # body that failed before issuing its request leaves the thread blocked
        # in ``accept``, and closing the socket out from under it is the wrong
        # way round even when the thread is a daemon that would survive it.
        thread.join(timeout=_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS + 1.0)
        server.close()


def _make_loopback_backend_app(tmp_path: Path, port: int, preauth: str) -> tuple[FastAPI, io.StringIO]:
    """Build a forward app whose backend is a loopback port, so no tunnel is involved."""
    envelope_output = io.StringIO()
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        envelope_output=envelope_output,
        listen_port=18424,
        preauth_cookie_value=preauth,
        # The backend is a real socket on this machine, which is exactly what
        # the proxy otherwise refuses to dial.
        allow_host_loopback=True,
    )
    _register_default_service(resolver, f"http://127.0.0.1:{port}")
    return app, envelope_output


def test_http_forward_reports_a_reset_before_the_headers_as_a_connect_failure(tmp_path: Path) -> None:
    """A backend that resets before answering never answered, whichever exception carries it.

    The reset reaches httpx2 as ``ReadError``, which reads like a mid-response
    failure and is not one: nothing was delivered, so this is the same
    unreachable-backend signal the recovery UI acts on. This is the case a
    refused ``direct-tcpip`` open produces on Linux, where the tunnel closes the
    accepted socket with the request still unread.
    """
    preauth = "preauth-cookie-reset-before-headers"
    with _failing_backend(_BackendFailureMode.RESET_BEFORE_HEADERS) as port:
        app, envelope_output = _make_loopback_backend_app(tmp_path, port, preauth)
        with TestClient(app, base_url=_agent_origin(port=18424), follow_redirects=False) as client:
            response = client.get(
                "/api/state",
                headers={
                    "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                    "accept": "application/json",
                },
            )

    assert response.status_code == 503
    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1
    payload = json.loads(lines[0])["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == "CONNECT_ERROR"
    # httpx2 leaves a ``ReadError`` with no message at all, so the class name is
    # what reaches the consumer instead of an empty string.
    assert payload["detail"] == "ReadError"


@pytest.mark.witnesses("forwarding.mid-response-loss-502")
def test_http_forward_reports_a_reset_after_the_headers_as_a_lost_body(tmp_path: Path) -> None:
    """A backend that answers and then dies mid-body is still a mid-response failure.

    The other side of the split: the headers arrived, so the backend was
    reachable and answering, and calling this unreachable would send a consumer
    into recovery for a workspace that is up.
    """
    preauth = "preauth-cookie-reset-after-headers"
    with _failing_backend(_BackendFailureMode.RESET_AFTER_HEADERS) as port:
        app, envelope_output = _make_loopback_backend_app(tmp_path, port, preauth)
        with TestClient(app, base_url=_agent_origin(port=18424), follow_redirects=False) as client:
            response = client.get(
                "/api/state",
                headers={
                    "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                    "accept": "application/json",
                },
            )

    assert response.status_code == 502
    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1
    payload = json.loads(lines[0])["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == "SSE_EOF"


# Read budget for the stalling-body test, standing in for production's 600s
# backstop. What that test pins is which phase the timeout lands in, not how
# long it takes to fire, and it must stay well under the 30s STALLED advisory
# so the stall does not add a second envelope.
_STALLED_BODY_READ_TIMEOUT_SECONDS: Final[float] = 2.0


@pytest.mark.witnesses(
    "forwarding.mid-response-loss-502",
    partial="the read-timeout-under-the-body variant of a lost response; the connection-reset variant is witnessed separately",
)
def test_http_forward_reports_a_body_that_stalls_after_its_headers_as_a_lost_body(tmp_path: Path) -> None:
    """A read timeout under the body is a mid-response failure, not an unreachable backend.

    The timeout counterpart of the reset split above. httpx2 raises the same
    ``ReadTimeout`` either side of the headers, so without the phase to separate
    them a body that stalls once the backend has answered is reported as a
    backend that never answered -- evidence against a workspace that
    demonstrably did. The SSE path already reads a mid-stream
    ``TimeoutException`` as ``SSE_EOF``.
    """
    preauth = "preauth-cookie-stalled-body"
    with _failing_backend(_BackendFailureMode.STALL_AFTER_HEADERS) as port:
        app, envelope_output = _make_loopback_backend_app(tmp_path, port, preauth)
        with TestClient(app, base_url=_agent_origin(port=18424), follow_redirects=False) as client:
            app.state.http_client.timeout = httpx2.Timeout(
                connect=_PROXY_CONNECT_TIMEOUT_SECONDS,
                pool=_PROXY_CONNECT_TIMEOUT_SECONDS,
                read=_STALLED_BODY_READ_TIMEOUT_SECONDS,
                write=_PROXY_BACKSTOP_TIMEOUT_SECONDS,
            )
            response = client.get(
                "/api/state",
                headers={
                    "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                    "accept": "application/json",
                },
            )

    assert response.status_code == 502
    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1
    payload = json.loads(lines[0])["payload"]
    assert payload["type"] == "system_interface_backend_failure"
    assert payload["reason"] == "SSE_EOF"
    # A ``ReadTimeout`` is message-less too, so the same fallback applies.
    assert payload["detail"] == "ReadTimeout"


@contextmanager
def _sse_backend_dropping_midstream(chunk_count: int) -> Generator[int, None, None]:
    """Serve one SSE connection that streams ``chunk_count`` chunks, then drops.

    The 200 response head and headers are delivered, then a few chunked SSE
    events, and then the connection is reset without the terminating zero-length
    chunk -- a backend lost partway through an event stream. Yields the loopback
    port to point a backend URL at.
    """
    server = socket_module.socket(socket_module.AF_INET, socket_module.SOCK_STREAM)
    server.setsockopt(socket_module.SOL_SOCKET, socket_module.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    server.settimeout(_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS)
    port = int(server.getsockname()[1])

    def _serve() -> None:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        with conn:
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")
            for _ in range(chunk_count):
                conn.sendall(b"%x\r\n%s\r\n" % (len(_SSE_KEEPALIVE_CHUNK), _SSE_KEEPALIVE_CHUNK))
            # Drop mid-stream: reset without the terminating ``0\r\n\r\n`` chunk,
            # so the proxy's read of the backend body fails partway through.
            _arm_reset_on_close(conn)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        thread.join(timeout=_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS + 1.0)
        server.close()


@pytest.mark.witnesses("forwarding.stream-ends")
def test_event_stream_ends_when_the_backend_connection_is_lost_midstream(tmp_path: Path) -> None:
    """An event stream that loses its backend simply ends.

    The status and headers have already been delivered as a 200, so a mid-stream
    loss cannot be revised into an error status; the client receives the events
    sent before the loss and the stream then ends.
    """
    preauth = "preauth-stream-ends"
    with _sse_backend_dropping_midstream(chunk_count=3) as port:
        app, _envelope_output = _make_loopback_backend_app(tmp_path, port, preauth)
        with TestClient(app, base_url=_agent_origin(port=18424), follow_redirects=False) as client:
            with client.stream(
                "GET",
                "/api/events",
                headers={
                    "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                    "accept": "text/event-stream",
                },
            ) as response:
                # The stream is live: status and headers were delivered before the loss.
                assert response.status_code == 200
                # Iterating to exhaustion returns rather than hanging or erroring:
                # the stream ends once the backend connection is lost. Reaching the
                # end of this loop is the observation; what the stream carried before
                # the loss is timing-dependent and outside the unit's claim.
                for _ in response.iter_bytes():
                    pass


# Relayed answers. A backend answer longer than the relay buffer goes to the
# client as it arrives. The backend below sends its body in two parts and holds
# the second back until the test releases it, so a proxy that waited for the
# whole body before answering never delivers the first part, and the bounded
# wait for it fails instead of hanging.

# Bounds every wait on a relay below; elapses only when the relay is broken.
_RELAY_TEST_WAIT_SECONDS: Final[float] = 5.0

# Short enough to commit at once against a declared length longer than the
# relay buffer, and far short of filling the buffer.
_SHORT_FIRST_PART_BYTE_COUNT: Final[int] = 4099

# How often the two-part backend looks for the proxy having closed its connection.
_TWO_PART_BACKEND_POLL_SECONDS: Final[float] = 0.05


def _chunked(payload: bytes) -> bytes:
    """``payload`` framed as one HTTP/1.1 chunk."""
    return b"%x\r\n%s\r\n" % (len(payload), payload)


class _TwoPartBackendAnswer(FrozenModel):
    """What a two-part backend sends: its head and first part at once, the rest only once released."""

    head: bytes = Field(description="Status line and headers, through the blank line")
    first_part: bytes = Field(description="The first body bytes, as framed on the wire")
    rest: bytes = Field(description="The remaining body bytes, as framed on the wire")


def _two_part_backend_answer(
    first_payload: bytes, rest_payload: bytes, is_length_declared: bool
) -> _TwoPartBackendAnswer:
    """Frame a two-part body under a declared ``Content-Length``, or chunked without one."""
    if is_length_declared:
        total_byte_count = len(first_payload) + len(rest_payload)
        return _TwoPartBackendAnswer(
            head=b"HTTP/1.1 200 OK\r\ncontent-type: application/octet-stream\r\ncontent-length: %d\r\n\r\n"
            % total_byte_count,
            first_part=first_payload,
            rest=rest_payload,
        )
    return _TwoPartBackendAnswer(
        head=b"HTTP/1.1 200 OK\r\ncontent-type: application/octet-stream\r\ntransfer-encoding: chunked\r\n\r\n",
        first_part=_chunked(first_payload),
        rest=_chunked(rest_payload) + b"0\r\n\r\n",
    )


@contextmanager
def _backend_lost_partway_through_its_body(head_and_first_part: bytes) -> Generator[int, None, None]:
    """Serve one loopback connection that sends ``head_and_first_part`` and then closes, yielding the port."""
    server = socket_module.socket(socket_module.AF_INET, socket_module.SOCK_STREAM)
    server.setsockopt(socket_module.SOL_SOCKET, socket_module.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    server.settimeout(_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS)
    port = int(server.getsockname()[1])

    def _serve() -> None:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        with conn:
            _drain_request(conn)
            conn.sendall(head_and_first_part)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        thread.join(timeout=_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS + 1.0)
        server.close()


def _is_accepting_connections(port: int) -> bool:
    try:
        socket_module.create_connection(("127.0.0.1", port), timeout=1.0).close()
    except OSError:
        return False
    return True


class _Http2ProtocolRecorder(MutableModel):
    """Serves an app while noting the hypercorn HTTP/2 connection behind each request, so a test can read the server's side."""

    # The app and hypercorn's connections are not pydantic-native.
    model_config = ConfigDict(arbitrary_types_allowed=True)

    app: FastAPI = Field(frozen=True, description="The app being served")
    protocols: list[H2Protocol] = Field(default_factory=list, description="Each HTTP/2 connection seen, once")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        protocol = _http2_protocol_behind(send)
        if protocol is not None and protocol not in self.protocols:
            self.protocols.append(protocol)
        await self.app(scope, receive, send)


def _http2_protocol_behind(send: Send) -> H2Protocol | None:
    """The hypercorn HTTP/2 connection a request's ``send`` writes to, seen through the resetter's own wrapper."""
    server_send = send.send if isinstance(send, _ResponseProgress) else send
    stream = server_send.__self__ if isinstance(server_send, MethodType) else None
    if not isinstance(stream, HTTPStream) or not isinstance(stream.send, MethodType):
        return None
    protocol = stream.send.__self__
    return protocol if isinstance(protocol, H2Protocol) else None


@contextmanager
def _serving_on_a_real_socket(
    app: FastAPI | _Http2ProtocolRecorder, error_logger: logging.Logger, ca: LocalCertificateAuthority | None
) -> Generator[int, None, None]:
    """Serve ``app`` through the production serve loop on a daemon thread, yielding its port.

    Plain HTTP/1.1 without ``ca``; with one, TLS offering HTTP/2, as ``--use-http2`` serves.
    """
    listen_socket = _bind_listen_socket("127.0.0.1", 0)
    listen_port = int(listen_socket.getsockname()[1])
    config = _build_hypercorn_config(listen_socket, ca=ca)
    config.errorlog = error_logger
    is_stopping = threading.Event()

    async def _stop_trigger() -> None:
        while not is_stopping.is_set():
            await asyncio.sleep(0.05)

    server_thread = threading.Thread(
        target=_run_serve_loop,
        args=(app, config, _BoundedSSLShutdownEventLoop, _stop_trigger),
        name="forward-relay-loss-test-server",
        daemon=True,
    )
    server_thread.start()
    try:
        wait_for(
            condition=lambda: _is_accepting_connections(listen_port),
            timeout=_RELAY_TEST_WAIT_SECONDS,
            poll_interval=0.05,
            error_message="the forward app never started listening",
        )
        yield listen_port
    finally:
        is_stopping.set()
        server_thread.join(timeout=_RELAY_TEST_WAIT_SECONDS)
        listen_socket.close()


class _TwoPartBackend(FrozenModel):
    """A running backend that sends its head and first part at once, and the rest only once released."""

    # ``threading.Event`` is not pydantic-native.
    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    port: int = Field(description="Loopback port the backend listens on")
    is_rest_released: threading.Event = Field(description="Set to let the backend send the rest of its body")
    is_closed_by_proxy: threading.Event = Field(description="Set once the proxy closes the connection first")


def _wait_for_release_or_proxy_close(conn: socket_module.socket, backend: _TwoPartBackend) -> bool:
    """Wait until the rest is released (True) or the proxy closes the connection (False), within the test's bound."""
    conn.settimeout(_TWO_PART_BACKEND_POLL_SECONDS)
    deadline = time.monotonic() + _RELAY_TEST_WAIT_SECONDS
    while time.monotonic() < deadline:
        if backend.is_rest_released.is_set():
            return True
        try:
            is_closed = conn.recv(1) == b""
        except TimeoutError:
            continue
        except ConnectionResetError:
            is_closed = True
        if is_closed:
            backend.is_closed_by_proxy.set()
            return False
    return False


@contextmanager
def _running_two_part_backend(answer: _TwoPartBackendAnswer) -> Generator[_TwoPartBackend, None, None]:
    """Serve one loopback connection with ``answer``, holding the rest back until it is released."""
    server = socket_module.socket(socket_module.AF_INET, socket_module.SOCK_STREAM)
    server.setsockopt(socket_module.SOL_SOCKET, socket_module.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    server.settimeout(_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS)
    backend = _TwoPartBackend(
        port=int(server.getsockname()[1]), is_rest_released=threading.Event(), is_closed_by_proxy=threading.Event()
    )

    def _serve() -> None:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        with conn:
            _drain_request(conn)
            conn.sendall(answer.head + answer.first_part)
            if not _wait_for_release_or_proxy_close(conn, backend):
                return
            try:
                conn.sendall(answer.rest)
            except OSError as e:
                logger.trace("Two-part test backend lost the proxy while sending the rest: {}", e)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        yield backend
    finally:
        backend.is_rest_released.set()
        thread.join(timeout=_RELAY_TEST_WAIT_SECONDS + _STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS)
        server.close()


class _TwoPartRelayRig(FrozenModel):
    """A forward app served on a real socket, whose agent's backend is a running two-part backend."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    proxy_port: int = Field(description="Loopback port the forward app is served on")
    backend: _TwoPartBackend = Field(description="The agent's backend")
    session_cookie: str = Field(description="A signed session cookie the app accepts")
    envelope_output: io.StringIO = Field(description="Where the app writes its envelopes")

    def request_url(self) -> str:
        return f"http://127.0.0.1:{self.proxy_port}/files/archive.bin"

    def request_headers(self) -> dict[str, str]:
        return {
            "host": f"{_TEST_AGENT_ID}.localhost:{_LISTEN_PORT}",
            "accept": "*/*",
            "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={self.session_cookie}",
        }


@contextmanager
def _forward_app_over_two_part_backend(
    tmp_path: Path, answer: _TwoPartBackendAnswer
) -> Generator[_TwoPartRelayRig, None, None]:
    envelope_output = io.StringIO()
    app, auth_store, resolver = _make_forward_app(tmp_path, envelope_output=envelope_output, allow_host_loopback=True)
    with _running_two_part_backend(answer) as backend:
        _register_default_service(resolver, f"http://127.0.0.1:{backend.port}")
        with _serving_on_a_real_socket(
            app, logging.getLogger(f"forward-relay-test-{uuid4().hex}"), ca=None
        ) as proxy_port:
            yield _TwoPartRelayRig(
                proxy_port=proxy_port,
                backend=backend,
                # Signed rather than a preauth value, so the answer also carries the renewed one.
                session_cookie=create_session_cookie(signing_key=auth_store.get_signing_key()),
                envelope_output=envelope_output,
            )


def _read_at_least(raw_chunks: Iterator[bytes], byte_count: int) -> bytes:
    """Read chunks until at least ``byte_count`` bytes have arrived."""
    received = bytearray()
    while len(received) < byte_count:
        received.extend(next(raw_chunks))
    return bytes(received)


@pytest.mark.witnesses("forwarding.response-relayed")
@pytest.mark.parametrize(
    "is_length_declared, first_part_byte_count",
    [(True, _SHORT_FIRST_PART_BYTE_COUNT), (False, _BODY_LONGER_THAN_THE_RELAY_BUFFER_BYTE_COUNT)],
    ids=["length-declared-longer-than-the-buffer", "chunked-past-the-buffer"],
)
def test_long_backend_answer_reaches_the_client_before_the_backend_has_sent_all_of_it(
    tmp_path: Path, is_length_declared: bool, first_part_byte_count: int
) -> None:
    """The client receives the first part of a long body while the backend is still holding the rest back."""
    first_payload = os.urandom(first_part_byte_count)
    rest_payload = os.urandom(_RELAY_BUFFER_BYTES + 77_003)
    answer = _two_part_backend_answer(first_payload, rest_payload, is_length_declared)
    with _forward_app_over_two_part_backend(tmp_path, answer) as rig:
        with httpx2.Client(timeout=_RELAY_TEST_WAIT_SECONDS) as client:
            with client.stream("GET", rig.request_url(), headers=rig.request_headers()) as response:
                raw_chunks = response.iter_raw()
                received_before_rest = _read_at_least(raw_chunks, len(first_payload))
                rig.backend.is_rest_released.set()
                received_body = received_before_rest + b"".join(raw_chunks)

    assert response.status_code == 200
    assert received_before_rest == first_payload
    assert received_body == first_payload + rest_payload
    expected_length = str(len(first_payload) + len(rest_payload)) if is_length_declared else None
    assert response.headers.get("content-length") == expected_length


@pytest.mark.witnesses("forwarding.frame-ancestors-appended", partial="a relayed answer")
@pytest.mark.witnesses("authentication.renewed-in-use", partial="a relayed answer on an agent origin")
def test_relayed_answer_starts_with_the_proxys_own_headers(tmp_path: Path) -> None:
    """The framing policy and the renewed session cookie arrive with a relayed answer's first bytes."""
    answer = _two_part_backend_answer(
        os.urandom(_SHORT_FIRST_PART_BYTE_COUNT), os.urandom(_RELAY_BUFFER_BYTES + 1), is_length_declared=True
    )
    with _forward_app_over_two_part_backend(tmp_path, answer) as rig:
        with httpx2.Client(timeout=_RELAY_TEST_WAIT_SECONDS) as client:
            with client.stream("GET", rig.request_url(), headers=rig.request_headers()) as response:
                headers_before_rest = response.headers
                rig.backend.is_rest_released.set()
                response.read()

    policies = headers_before_rest.get_list("content-security-policy")
    assert len(policies) == 1
    assert "frame-ancestors" in policies[0]
    session_cookie_prefix = f"{MNGR_FORWARD_SESSION_COOKIE_NAME}="
    assert [value for value in headers_before_rest.get_list("set-cookie") if value.startswith(session_cookie_prefix)]


def test_client_that_leaves_partway_through_a_relayed_answer_lets_go_of_the_backend(tmp_path: Path) -> None:
    """A client that leaves mid-relay closes the proxy's connection to the backend instead of pinning it."""
    first_payload = os.urandom(_SHORT_FIRST_PART_BYTE_COUNT)
    answer = _two_part_backend_answer(first_payload, os.urandom(_RELAY_BUFFER_BYTES + 1), is_length_declared=True)
    with _forward_app_over_two_part_backend(tmp_path, answer) as rig:
        with httpx2.Client(timeout=_RELAY_TEST_WAIT_SECONDS) as client:
            with client.stream("GET", rig.request_url(), headers=rig.request_headers()) as response:
                received_before_leaving = _read_at_least(response.iter_raw(), len(first_payload))
        is_backend_let_go = rig.backend.is_closed_by_proxy.wait(_RELAY_TEST_WAIT_SECONDS)

    assert received_before_leaving == first_payload
    assert is_backend_let_go, "the proxy kept its connection to the backend after the client left"
    # A client that left says nothing about the backend's health.
    payload_types = [json.loads(line)["payload"]["type"] for line in _envelope_lines(rig.envelope_output)]
    assert "system_interface_backend_failure" not in payload_types


@pytest.mark.witnesses("forwarding.relayed-response-loss")
@pytest.mark.parametrize("is_length_declared", [True, False], ids=["length-declared", "chunked"])
def test_relayed_answer_that_loses_its_backend_fails_the_clients_transfer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, is_length_declared: bool
) -> None:
    """Once a relay has begun its status cannot become a 502, so the client's transfer is cut short instead.

    Driven over a real socket because what the client observes -- a
    connection closed short of the declared length, or before the final
    chunk -- is the ASGI server's doing, not the app's.
    """
    preauth = "preauth-relayed-answer-loss"
    first_payload = os.urandom(_BODY_LONGER_THAN_THE_RELAY_BUFFER_BYTE_COUNT)
    # The rest never arrives; only its length is declared.
    answer = _two_part_backend_answer(first_payload, os.urandom(1_000_003), is_length_declared)
    error_logger = logging.getLogger(f"forward-relay-loss-test-{uuid4().hex}")
    caplog.set_level(logging.DEBUG, logger=error_logger.name)
    loguru_errors: list[str] = []
    loguru_sink_id = logger.add(loguru_errors.append, level="ERROR")
    try:
        with _backend_lost_partway_through_its_body(answer.head + answer.first_part) as backend_port:
            app, envelope_output = _make_loopback_backend_app(tmp_path, backend_port, preauth)
            with _serving_on_a_real_socket(app, error_logger, ca=None) as proxy_port:
                with httpx2.Client(timeout=_RELAY_TEST_WAIT_SECONDS) as client:
                    with client.stream(
                        "GET",
                        f"http://127.0.0.1:{proxy_port}/files/archive.bin",
                        headers={
                            "host": f"{_TEST_AGENT_ID}.localhost:18424",
                            "accept": "*/*",
                            "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                        },
                    ) as response:
                        received_body = bytearray()
                        with pytest.raises(httpx2.RemoteProtocolError):
                            for chunk in response.iter_raw():
                                received_body.extend(chunk)
    finally:
        logger.remove(loguru_sink_id)

    assert response.status_code == 200
    assert bytes(received_body) == first_payload
    failures = [
        json.loads(line)["payload"]
        for line in _envelope_lines(envelope_output)
        if json.loads(line)["payload"]["type"] == "system_interface_backend_failure"
    ]
    assert [failure["reason"] for failure in failures] == ["SSE_EOF"]
    server_errors = [
        record
        for record in caplog.records
        if record.name == error_logger.name and (record.exc_info is not None or record.levelno >= logging.ERROR)
    ]
    assert server_errors == []
    assert loguru_errors == []


class _RawHttp2Client(MutableModel):
    """One HTTP/2 connection driven frame by frame, recording what arrives on each stream."""

    # The TLS socket and the h2 state machine are not pydantic-native.
    model_config = ConfigDict(arbitrary_types_allowed=True)

    tls_socket: ssl.SSLSocket = Field(frozen=True, description="The TLS connection, with HTTP/2 negotiated")
    connection: h2.connection.H2Connection = Field(frozen=True, description="The client side of the HTTP/2 connection")
    status_by_stream_id: dict[int, bytes] = Field(default_factory=dict, description="Response status per stream")
    body_chunks_by_stream_id: dict[int, list[bytes]] = Field(
        default_factory=dict, description="Body bytes received per stream, in arrival order"
    )
    ended_stream_ids: set[int] = Field(default_factory=set, description="Streams the server ended")
    reset_code_by_stream_id: dict[int, int] = Field(
        default_factory=dict, description="Error code of each stream the server reset"
    )
    is_connection_terminated: bool = Field(default=False, description="Whether the server sent GOAWAY")

    def request(self, authority: str, session_cookie: str) -> int:
        stream_id = self.connection.get_next_available_stream_id()
        self.connection.send_headers(
            stream_id,
            [
                (":method", "GET"),
                (":path", "/files/archive.bin"),
                (":scheme", "https"),
                (":authority", authority),
                ("accept", "*/*"),
                ("cookie", f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={session_cookie}"),
            ],
            end_stream=True,
        )
        self.tls_socket.sendall(self.connection.data_to_send())
        self.body_chunks_by_stream_id[stream_id] = []
        return stream_id

    def received_body(self, stream_id: int) -> bytes:
        return b"".join(self.body_chunks_by_stream_id[stream_id])

    def is_stream_over(self, stream_id: int) -> bool:
        return stream_id in self.ended_stream_ids or stream_id in self.reset_code_by_stream_id

    def read_until(self, condition: Callable[[], bool], awaited: str) -> None:
        """Read frames, acknowledging their data, until ``condition`` holds; fails once the relay wait runs out."""
        deadline = time.monotonic() + _RELAY_TEST_WAIT_SECONDS
        while not condition():
            remaining_seconds = deadline - time.monotonic()
            assert remaining_seconds > 0, f"timed out waiting for {awaited}"
            self.tls_socket.settimeout(remaining_seconds)
            data = self.tls_socket.recv(65536)
            assert data, f"the server closed the connection while waiting for {awaited}"
            for event in self.connection.receive_data(data):
                self._record(event)
            self.tls_socket.sendall(self.connection.data_to_send())

    def _record(self, event: h2.events.Event) -> None:
        match event:
            case h2.events.ResponseReceived():
                self.status_by_stream_id[event.stream_id] = dict(event.headers)[b":status"]
            case h2.events.DataReceived():
                self.body_chunks_by_stream_id[event.stream_id].append(event.data)
                self.connection.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
            case h2.events.StreamEnded():
                self.ended_stream_ids.add(event.stream_id)
            case h2.events.StreamReset():
                self.reset_code_by_stream_id[event.stream_id] = event.error_code
            case h2.events.ConnectionTerminated():
                self.is_connection_terminated = True
            case _:
                pass


@contextmanager
def _connected_http2_client(port: int) -> Generator[_RawHttp2Client, None, None]:
    """Open a TLS connection that negotiates HTTP/2 to a loopback server, certificate checks off."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.set_alpn_protocols(["h2"])
    raw_socket = socket_module.create_connection(("127.0.0.1", port), timeout=_RELAY_TEST_WAIT_SECONDS)
    with context.wrap_socket(raw_socket, server_hostname="localhost") as tls_socket:
        assert tls_socket.selected_alpn_protocol() == "h2"
        connection = h2.connection.H2Connection(config=h2.config.H2Configuration(client_side=True))
        connection.initiate_connection()
        tls_socket.sendall(connection.data_to_send())
        yield _RawHttp2Client(tls_socket=tls_socket, connection=connection)


@pytest.mark.witnesses(
    "forwarding.relayed-response-loss", partial="over HTTP/2, where the cut is a reset of the one stream"
)
def test_relayed_answer_that_loses_its_backend_over_http2_resets_only_its_own_stream(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Over HTTP/2 the relay's stream is reset at once, and the connection's other streams carry on.

    The other stream is a relay its backend holds open, which keeps the
    connection busy the way a chat's event stream does. On a busy connection
    a stream that is never reset stays open for as long as the connection
    does, so the lost relay would never end.
    """
    preauth = "preauth-relayed-answer-loss-over-http2"
    held_first_payload = os.urandom(_SHORT_FIRST_PART_BYTE_COUNT)
    held_rest_payload = os.urandom(_RELAY_BUFFER_BYTES + 1)
    held_answer = _two_part_backend_answer(held_first_payload, held_rest_payload, is_length_declared=True)
    lost_first_payload = os.urandom(_BODY_LONGER_THAN_THE_RELAY_BUFFER_BYTE_COUNT)
    # The rest never arrives; only its length is declared.
    lost_answer = _two_part_backend_answer(lost_first_payload, os.urandom(1_000_003), is_length_declared=True)
    error_logger = logging.getLogger(f"forward-relay-reset-test-{uuid4().hex}")
    caplog.set_level(logging.DEBUG, logger=error_logger.name)
    envelope_output = io.StringIO()
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        envelope_output=envelope_output,
        preauth_cookie_value=preauth,
        allow_host_loopback=True,
        use_http2=True,
    )
    loguru_errors: list[str] = []
    loguru_sink_id = logger.add(loguru_errors.append, level="ERROR")
    try:
        with (
            _running_two_part_backend(held_answer) as held_backend,
            _backend_lost_partway_through_its_body(lost_answer.head + lost_answer.first_part) as lost_backend_port,
        ):
            instance_key = _make_test_instance_key()
            resolver.add_known_agent(instance_key)
            resolver.update_services(
                instance_key,
                {
                    "system_interface": f"http://127.0.0.1:{lost_backend_port}",
                    "files": f"http://127.0.0.1:{held_backend.port}",
                },
                {},
            )
            recorder = _Http2ProtocolRecorder(app=app)
            with _serving_on_a_real_socket(recorder, error_logger, ca=make_in_memory_test_ca()) as proxy_port:
                with _connected_http2_client(proxy_port) as client:
                    held_stream_id = client.request(f"files.{_TEST_AGENT_ID}.localhost:{_LISTEN_PORT}", preauth)
                    client.read_until(
                        lambda: len(client.received_body(held_stream_id)) >= len(held_first_payload),
                        "the first part of the held relay",
                    )
                    lost_stream_id = client.request(f"{_TEST_AGENT_ID}.localhost:{_LISTEN_PORT}", preauth)
                    client.read_until(lambda: client.is_stream_over(lost_stream_id), "the lost relay's stream to end")
                    held_backend.is_rest_released.set()
                    client.read_until(lambda: client.is_stream_over(held_stream_id), "the held relay's stream to end")
                    wait_for(
                        condition=lambda: all(
                            lost_stream_id not in protocol.stream_buffers for protocol in recorder.protocols
                        ),
                        timeout=_RELAY_TEST_WAIT_SECONDS,
                        poll_interval=0.01,
                        error_message="the server kept its buffer for the reset stream",
                    )
    finally:
        logger.remove(loguru_sink_id)

    assert client.status_by_stream_id[lost_stream_id] == b"200"
    assert client.reset_code_by_stream_id.get(lost_stream_id) == h2.errors.ErrorCodes.INTERNAL_ERROR
    assert lost_stream_id not in client.ended_stream_ids
    # A reset discards what the server had buffered for the stream but not yet written.
    assert lost_first_payload.startswith(client.received_body(lost_stream_id))
    assert held_stream_id in client.ended_stream_ids
    assert held_stream_id not in client.reset_code_by_stream_id
    assert client.received_body(held_stream_id) == held_first_payload + held_rest_payload
    assert not client.is_connection_terminated
    assert len(recorder.protocols) == 1
    failures = [
        json.loads(line)["payload"]
        for line in _envelope_lines(envelope_output)
        if json.loads(line)["payload"]["type"] == "system_interface_backend_failure"
    ]
    assert [failure["reason"] for failure in failures] == ["SSE_EOF"]
    server_errors = [
        record
        for record in caplog.records
        if record.name == error_logger.name and (record.exc_info is not None or record.levelno >= logging.ERROR)
    ]
    assert server_errors == []
    assert loguru_errors == []


def test_backend_whose_headers_arrive_in_time_raises_no_stall_however_long_its_body_takes(tmp_path: Path) -> None:
    """The ``STALLED`` notice is about a backend that has not answered; one sending a slow body has answered.

    Driven on a hand-advanced clock (see ``_VirtualClockEventLoop``): the clock
    passes the stall deadline while the backend holds its body back, which
    fires a notice left armed past the headers.
    """
    preauth = "preauth-slow-body-no-stall"
    stall_notice_seconds = 0.05
    envelope_output = io.StringIO()
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        envelope_output=envelope_output,
        preauth_cookie_value=preauth,
        stall_notice_seconds=stall_notice_seconds,
    )
    _register_default_service(resolver, "http://stub-backend")
    is_body_requested = asyncio.Event()
    is_body_released = asyncio.Event()

    async def _slow_body() -> AsyncGenerator[bytes, None]:
        is_body_requested.set()
        await is_body_released.wait()
        yield b"a body that took its time"

    def _answer_at_once_with_a_slow_body(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, content=_slow_body())

    app.state.http_client = httpx2.AsyncClient(
        transport=_UnreadBodyMockTransport(_answer_at_once_with_a_slow_body), follow_redirects=False
    )
    app.state.ssh_http_clients = {}
    app.state.ssh_http_clients_lock = threading.Lock()
    loop = _VirtualClockEventLoop()

    async def _scenario() -> int | None:
        request_task = asyncio.create_task(
            _drive_request_through_asgi(
                app, "/files/slow.bin", preauth, disconnect_after_seconds=_NEVER_ON_A_VIRTUAL_CLOCK_SECONDS
            )
        )
        await is_body_requested.wait()
        loop.advance(stall_notice_seconds + 1.0)
        # Two turns of the loop, so a notice that came due runs before the body is released.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        is_body_released.set()
        _elapsed, _sent_types, sent_status = await request_task
        return sent_status

    try:
        sent_status = loop.run_until_complete(_scenario())
    finally:
        loop.close()

    assert sent_status == 200
    assert [json.loads(line)["payload"]["type"] for line in _envelope_lines(envelope_output)] == [
        "system_interface_backend_answered"
    ]


@pytest.mark.witnesses("forwarding.service-origin")
@pytest.mark.parametrize("host_suffix", ["localhost", "localhost:8421"])
def test_service_origin_routes_to_named_service_backend(tmp_path: Path, host_suffix: str) -> None:
    """A ``<service>.agent-<hex>.localhost`` origin -- with or without a port -- forwards to
    that service's registered URL."""
    instance_key = _make_test_instance_key()
    preauth = "preauth-service-origin"
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    resolver.add_known_agent(instance_key)
    resolver.update_services(
        instance_key,
        {"system_interface": "http://stub-shell", "terminal": "http://stub-terminal"},
        {},
    )

    captured: list[httpx2.Request] = []

    def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, content=b"ok")

    with TestClient(app, follow_redirects=False) as client:
        app.state.http_client = httpx2.AsyncClient(
            transport=_UnreadBodyMockTransport(_capture), follow_redirects=False
        )
        response = client.get(
            "/ws-info",
            headers={
                "host": f"terminal.{_TEST_AGENT_ID}.{host_suffix}",
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
            },
        )

    assert response.status_code == 200
    assert len(captured) == 1
    assert str(captured[0].url).startswith("http://stub-terminal/")


@pytest.mark.witnesses("forwarding.deeper-labels-same-service")
def test_deep_service_origin_routes_to_owning_service(tmp_path: Path) -> None:
    """Deeper labels (``sub.svc.agent-<hex>.localhost``) route to the same service."""
    instance_key = _make_test_instance_key()
    preauth = "preauth-deep-origin"
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    resolver.add_known_agent(instance_key)
    resolver.update_services(instance_key, {"svc": "http://stub-svc"}, {})

    captured: list[httpx2.Request] = []

    def _capture(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, content=b"ok")

    mock_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(_capture), follow_redirects=False)

    with TestClient(app, base_url=_agent_origin("deep", "svc"), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/asset.js",
            headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
        )

    assert response.status_code == 200
    assert len(captured) == 1
    assert str(captured[0].url).startswith("http://stub-svc/")


def test_service_origin_unregistered_service_serves_loading_page(tmp_path: Path) -> None:
    """An unknown-but-plausible service label serves the auto-retrying loader, not a 404."""
    preauth = "preauth-unregistered"
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    _register_default_service(resolver, "http://stub-shell")

    with TestClient(app, base_url=_agent_origin("notyet"), follow_redirects=False) as client:
        response = client.get(
            "/",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "text/html",
            },
        )

    assert response.status_code == 503
    assert _is_waiting_page(response.text)


def test_goto_with_service_param_redirects_to_service_origin(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """The /goto/ bridge carries the service label chain so the bounce lands on the exact origin."""
    client, store, _resolver = app_setup
    cookie = create_session_cookie(store.get_signing_key())
    response = client.get(
        f"/goto/{_UNREGISTERED_HOST_ID}/?service=deep.svc&next=/panel",
        cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"http://deep.svc.{_UNREGISTERED_HOST_ID}.localhost:18421/_subdomain_auth?token=")
    assert "next=%2Fpanel" in location


def test_goto_accepts_looser_sub_origin_labels_before_the_service(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """Deeper labels are the service's own sub-origin space, routed with the hostname-label charset.

    Only the last label is a service name; a sub-origin like ``a--b`` (valid
    per FORWARD_SUBDOMAIN_PATTERN, invalid as a ServiceLabel) must bounce back
    to its own origin instead of 404ing mid-login.
    """
    client, store, _resolver = app_setup
    cookie = create_session_cookie(store.get_signing_key())
    response = client.get(
        f"/goto/{_UNREGISTERED_HOST_ID}/?service=a--b.svc",
        cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == 302
    assert response.headers["location"].startswith(
        f"http://a--b.svc.{_UNREGISTERED_HOST_ID}.localhost:18421/_subdomain_auth?token="
    )


def test_goto_still_rejects_a_malformed_service_name_even_with_valid_sub_origins(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    # The LAST label is the service name and keeps the strict ServiceLabel rule.
    client, store, _resolver = app_setup
    cookie = create_session_cookie(store.get_signing_key())
    for bad_chain in ("sub.a--b", "sub..svc", "UP.svc"):
        response = client.get(
            f"/goto/{_UNREGISTERED_HOST_ID}/?service={bad_chain}",
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
        assert response.status_code == 404, bad_chain


def test_goto_rejects_invalid_service_labels(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """Crafted ``service`` values that are not valid labels must 404, not redirect."""
    client, store, _resolver = app_setup
    cookie = create_session_cookie(store.get_signing_key())
    response = client.get(
        f"/goto/{_UNREGISTERED_HOST_ID}/?service=EVIL",
        cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == 404


@pytest.mark.witnesses(
    "single-credential",
    partial="witnesses that redeeming a bridge token sets one domain-scoped cookie covering the default service and every service origin, without a second credential; the minting half is witnessed separately",
)
def test_subdomain_auth_bridge_sets_workspace_domain_cookie(tmp_path: Path) -> None:
    """The bridge cookie is domain-scoped so one hop covers the shell and every service origin."""
    app, auth_store, _resolver = _make_forward_app(tmp_path)
    token = create_subdomain_auth_token(
        signing_key=auth_store.get_signing_key(), origin_coordinate=_UNREGISTERED_HOST_ID
    )
    with TestClient(app, follow_redirects=False) as client:
        response = client.get(
            f"/_subdomain_auth?token={token}&next=/",
            headers={"host": f"svc.{_UNREGISTERED_HOST_ID}.localhost:18421"},
        )
    assert response.status_code == 302
    set_cookie = response.headers["set-cookie"].lower()
    assert f"domain={_UNREGISTERED_HOST_ID}.localhost" in set_cookie


def test_select_ws_receive_payload_selects_by_value_not_key() -> None:
    """A binary frame must yield its bytes, not the co-present ``text: None``.

    hypercorn emits every ``websocket.receive`` event with BOTH ``text`` and
    ``bytes`` keys, setting the unused one to ``None`` (uvicorn omitted it). A
    key-presence check would pick ``text=None`` on a binary frame and forward
    ``None``, which raises ``TypeError`` in the ``websockets`` client and kills
    the terminal / state sockets the workspace SPA relies on. Selecting by value
    fixes it; an event with neither payload yields ``None`` (caller skips it).
    """
    assert _select_ws_receive_payload({"type": "websocket.receive", "bytes": None, "text": "hello"}) == "hello"
    # The regression case: a binary frame carries text=None alongside its bytes.
    assert _select_ws_receive_payload({"type": "websocket.receive", "bytes": b"world", "text": None}) == b"world"
    assert _select_ws_receive_payload({"type": "websocket.receive", "bytes": None, "text": None}) is None


@pytest.mark.witnesses("forwarding.ws-backend-drop-closes-client")
@pytest.mark.witnesses(
    "forwarding.ws-relay",
    partial=(
        "witnesses only the backend-closes direction of the 'when either side closes, the other side "
        "is closed too' clause; path/query, subprotocol negotiation, and text/binary relay are "
        "witnessed by test_ws_relay_forwards_path_query_subprotocol_and_messages_both_ways"
    ),
)
def test_ws_forward_closes_client_leg_when_backend_closes(tmp_path: Path) -> None:
    """When the backend WS closes, the client leg must be closed too.

    Regression test for the half-open wedge behind the chat-desync incidents:
    the forwarder used to ``gather`` both relay tasks, so after a backend death
    the client->backend task kept blocking on a send-quiet client (the system
    interface's ``/api/ws`` sends nothing after registration) and the client
    socket stayed open forever. The browser never observed a close, never
    reconnected, and silently stopped receiving all real-time updates while
    the server saw zero clients (agent layout ops failed with 412).
    """

    def backend_handler(connection: ServerConnection) -> None:
        connection.send("hello-from-backend")
        # Returning closes the backend side of the connection.

    backend_server = ws_serve(backend_handler, "127.0.0.1", 0)
    backend_port = backend_server.socket.getsockname()[1]
    server_thread = threading.Thread(target=backend_server.serve_forever, daemon=True)
    server_thread.start()
    try:
        preauth = "preauth-cookie-ws-backend-close"
        app, _auth_store, resolver = _make_forward_app(
            tmp_path, preauth_cookie_value=preauth, allow_host_loopback=True
        )
        _register_default_service(resolver, f"http://127.0.0.1:{backend_port}")

        with TestClient(app, base_url=_agent_origin()) as client:
            with client.websocket_connect(
                f"ws://{_TEST_AGENT_ID}.localhost:18421/api/ws",
                headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
            ) as websocket_session:
                assert websocket_session.receive_text() == "hello-from-backend"
                # The client never sends: the close must reach it anyway. Run
                # the receive on a bounded thread so a regression (client leg
                # left half-open) fails fast instead of hanging the suite.
                outcomes: list[str] = []
                close_codes: list[int] = []

                def _receive_until_close() -> None:
                    try:
                        websocket_session.receive_text()
                        outcomes.append("unexpected-message")
                    except WebSocketDisconnect as disconnect:
                        outcomes.append("disconnect")
                        close_codes.append(disconnect.code)

                receiver = threading.Thread(target=_receive_until_close, daemon=True)
                receiver.start()
                receiver.join(timeout=10)
                assert outcomes == ["disconnect"], (
                    f"client leg did not observe the backend close (outcomes={outcomes})"
                )
                # The client must be able to read *why*: the relay accepted this
                # socket, so the backend drop surfaces as a real 1011 close frame.
                assert close_codes == [1011]
    finally:
        backend_server.shutdown()


@pytest.mark.witnesses(
    "forwarding.ws-no-client-headers",
    partial=(
        "witnesses that a representative custom client header and a client-supplied copy of a configured "
        "header do not reach the backend, and that the configured headers are stamped; does not enumerate "
        "every possible client header (open-world)"
    ),
)
def test_ws_forward_stamps_the_configured_headers_on_the_backend_handshake(tmp_path: Path) -> None:
    """The WS forward must stamp the request-headers file's entry and never forward a client-supplied copy.

    The WebSocket analogue of
    ``test_forwarded_request_gets_the_configured_headers_and_drops_inbound_copies``:
    the backend handshake must carry the agent's configured values regardless of
    any header the client sends -- client headers are not forwarded on this path.
    """
    captured: dict[str, str | None] = {}

    def backend_handler(connection: ServerConnection) -> None:
        # The handshake request is always present inside the handler; assert it
        # so the header reads are not against ``Request | None``.
        assert connection.request is not None
        captured["requester"] = connection.request.headers.get("X-Example-Requester")
        captured["sniff"] = connection.request.headers.get("x-client-sniff")
        connection.send("hello-from-backend")

    backend_server = ws_serve(backend_handler, "127.0.0.1", 0)
    backend_port = backend_server.socket.getsockname()[1]
    server_thread = threading.Thread(target=backend_server.serve_forever, daemon=True)
    server_thread.start()
    try:
        preauth = "preauth-cookie-ws-request-headers"
        headers_path = tmp_path / "request_headers.json"
        headers_path.write_text(json.dumps({_TEST_AGENT_ID: {"X-Example-Requester": "alice"}}))
        app, _auth_store, resolver = _make_forward_app(
            tmp_path,
            preauth_cookie_value=preauth,
            allow_host_loopback=True,
            request_headers_reader=RequestHeadersFileReader(path=headers_path),
        )
        _register_default_service(resolver, f"http://127.0.0.1:{backend_port}")

        with TestClient(app, base_url=_agent_origin()) as client:
            with client.websocket_connect(
                f"ws://{_TEST_AGENT_ID}.localhost:18421/api/ws",
                headers={
                    "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                    "X-Example-Requester": "forged",
                    "x-client-sniff": "should-not-arrive",
                },
            ) as websocket_session:
                # Receiving the backend's message guarantees its handler ran and
                # captured the handshake headers (capture precedes the send).
                assert websocket_session.receive_text() == "hello-from-backend"
        assert captured["requester"] == "alice"
        # An arbitrary client header does not survive onto the backend handshake.
        assert captured["sniff"] is None
    finally:
        backend_server.shutdown()


@pytest.mark.witnesses("forwarding.ws-relay")
@pytest.mark.witnesses(
    "credential-not-forwarded",
    partial="witnesses the WebSocket handshake path (which forwards no client headers at all); the HTTP path and the every-request quantifier are witnessed/open elsewhere",
)
def test_ws_relay_forwards_path_query_subprotocol_and_messages_both_ways(tmp_path: Path) -> None:
    """An authenticated WebSocket is connected through to the backend and relayed both ways.

    Witnesses every observable relay claim of ``forwarding.ws-relay`` except the
    backend-closes direction of the close-propagation clause (that side is
    ``test_ws_forward_closes_client_leg_when_backend_closes``):

    - the backend connection is at the same path and query as the client opened,
    - the subprotocol accepted to the client is the one the backend negotiated
      from the offer,
    - text and binary messages are relayed unchanged in both directions, and
    - closing the client leg closes the backend leg too.
    """
    backend_closed = threading.Event()
    forwarded_cookie_headers: list[str] = []

    def backend_handler(connection: ServerConnection) -> None:
        assert connection.request is not None
        # Capture the handshake's Cookie header(s) so the test can assert the
        # proxy's session credential never reaches the backend.
        forwarded_cookie_headers.extend(connection.request.headers.get_all("Cookie"))
        # Echo the request target back first so the client can assert the
        # backend was reached at the same path and query, then mirror every
        # message (preserving text vs binary) to prove both-directions relay.
        connection.send(connection.request.path)
        try:
            for message in connection:
                connection.send(message)
        finally:
            backend_closed.set()

    backend_server = ws_serve(backend_handler, "127.0.0.1", 0, subprotocols=[Subprotocol("chat")])
    backend_port = backend_server.socket.getsockname()[1]
    server_thread = threading.Thread(target=backend_server.serve_forever, daemon=True)
    server_thread.start()
    try:
        preauth = "preauth-cookie-ws-relay"
        app, _auth_store, resolver = _make_forward_app(
            tmp_path, preauth_cookie_value=preauth, allow_host_loopback=True
        )
        _register_default_service(resolver, f"http://127.0.0.1:{backend_port}")

        with TestClient(app, base_url=_agent_origin()) as client:
            with client.websocket_connect(
                f"ws://{_TEST_AGENT_ID}.localhost:18421/api/ws?foo=bar&baz=1",
                subprotocols=["chat", "superchat"],
                headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
            ) as session:
                # The backend negotiated "chat" from the offer; that is the one accepted to the client.
                assert session.accepted_subprotocol == "chat"
                # Same path and query reached the backend.
                assert session.receive_text() == "/api/ws?foo=bar&baz=1"
                # Text relayed unchanged, client -> backend -> client.
                session.send_text("ping")
                assert session.receive_text() == "ping"
                # Binary relayed unchanged, client -> backend -> client.
                session.send_bytes(b"\x00\x01\x02")
                assert session.receive_bytes() == b"\x00\x01\x02"
            # credential-not-forwarded: the client authenticated with the session
            # cookie, but the backend handshake carries no mngr_forward session
            # cookie -- code behind the agent origin never sees the credential.
            assert all(MNGR_FORWARD_SESSION_COOKIE_NAME not in header for header in forwarded_cookie_headers)
            # Closing the client leg (on context exit) closes the backend leg too.
            assert backend_closed.wait(timeout=10)
    finally:
        backend_server.shutdown()


def test_ws_forward_reports_only_a_shell_socket_the_backend_accepted_as_answered(tmp_path: Path) -> None:
    """A shell websocket the backend accepted is reported as answered; another service's socket is not.

    The websocket half of ``system_interface_backend_answered``. A renderer
    holding a shell socket open is often all the evidence there is that a
    machine is answering, since it makes no further HTTP request while it
    streams -- and it is exactly the case a consumer whose own probes cannot
    reach the shell has to learn from. There is no status to report for an
    accepted socket, so the payload carries ``null``.
    """

    def backend_handler(connection: ServerConnection) -> None:
        connection.send("hello")

    backend_server = ws_serve(backend_handler, "127.0.0.1", 0)
    backend_port = backend_server.socket.getsockname()[1]
    threading.Thread(target=backend_server.serve_forever, daemon=True).start()
    try:
        preauth = "preauth-cookie-ws-answered"
        envelope_output = io.StringIO()
        app, _auth_store, resolver = _make_forward_app(
            tmp_path, preauth_cookie_value=preauth, allow_host_loopback=True, envelope_output=envelope_output
        )
        backend_url = f"http://127.0.0.1:{backend_port}"
        instance_key = _register_default_service(resolver, backend_url)
        resolver.update_services(
            instance_key, {"system_interface": backend_url, "chat": backend_url}, {"chat-abc123": "chat"}
        )
        headers = {"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"}

        # The non-shell socket goes first: the answered envelope is rate-limited
        # per agent, so a leg after the shell's would be suppressed whether the
        # service guard held or not.
        with TestClient(app, base_url=_agent_origin("chat-abc123")) as client:
            with client.websocket_connect(
                f"ws://chat-abc123.{_TEST_AGENT_ID}.localhost:18421/api/ws", headers=headers
            ) as session:
                assert session.receive_text() == "hello"
        assert _envelope_lines(envelope_output) == []

        with TestClient(app, base_url=_agent_origin()) as client:
            with client.websocket_connect(f"ws://{_TEST_AGENT_ID}.localhost:18421/api/ws", headers=headers) as session:
                assert session.receive_text() == "hello"
    finally:
        backend_server.shutdown()

    lines = _envelope_lines(envelope_output)
    assert len(lines) == 1, lines
    envelope = json.loads(lines[0])
    assert envelope["agent_id"] == str(instance_key.agent_id)
    assert envelope["payload"]["type"] == "system_interface_backend_answered"
    assert envelope["payload"]["status_code"] is None


@pytest.mark.witnesses("forwarding.ws-unknown-host")
@pytest.mark.witnesses(
    "forwarding.ws-refused-at-handshake",
    partial=(
        "witnesses the non-agent-host refusal cause (refused on connect); the 'carries no reason on the "
        "WebSocket layer' clause is RFC/browser-level and not observable through the in-process ASGI "
        "test client"
    ),
)
def test_ws_to_non_agent_host_is_refused(tmp_path: Path) -> None:
    """A WebSocket opened with a host that is not an agent origin is refused at the handshake."""
    app, _auth_store, _resolver = _make_forward_app(tmp_path)
    with TestClient(app) as client:
        # ``notanagent.localhost`` is a well-formed host that is not an agent
        # origin (no ``agent-<hex>`` coordinate), so the handshake never gets
        # past routing; the test client surfaces the pre-accept close as a
        # WebSocketDisconnect raised on connect.
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("ws://notanagent.localhost:18421/api/ws"):
                pass


@pytest.mark.witnesses("forwarding.ws-not-authenticated")
@pytest.mark.witnesses(
    "forwarding.ws-refused-at-handshake",
    partial=(
        "witnesses the no-valid-session refusal cause (refused on connect, before any backend contact); "
        "the 'carries no reason on the WebSocket layer' clause is RFC/browser-level and not observable "
        "through the in-process ASGI test client"
    ),
)
def test_ws_without_session_is_refused_before_backend_contact(tmp_path: Path) -> None:
    """A WebSocket without a valid session is refused, and the backend is never contacted."""
    backend_contacted = threading.Event()

    def backend_handler(connection: ServerConnection) -> None:
        backend_contacted.set()

    backend_server = ws_serve(backend_handler, "127.0.0.1", 0)
    backend_port = backend_server.socket.getsockname()[1]
    server_thread = threading.Thread(target=backend_server.serve_forever, daemon=True)
    server_thread.start()
    try:
        preauth = "preauth-cookie-ws-noauth"
        app, _auth_store, resolver = _make_forward_app(
            tmp_path, preauth_cookie_value=preauth, allow_host_loopback=True
        )
        # A live, reachable backend: were the refusal to happen after resolving,
        # this handler would run -- so its silence proves the refusal preceded
        # any backend contact.
        _register_default_service(resolver, f"http://127.0.0.1:{backend_port}")

        with TestClient(app, base_url=_agent_origin()) as client:
            # No session cookie is sent, so the handshake is refused on connect.
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(f"ws://{_TEST_AGENT_ID}.localhost:18421/api/ws"):
                    pass
        # The backend must never have been dialed.
        assert not backend_contacted.wait(timeout=1.0)
    finally:
        backend_server.shutdown()


def test_http2_authenticate_cookie_is_none_and_partitioned(
    http2_app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """On the TLS path the session cookie must be sendable from a cross-site iframe.

    The minds chrome embeds workspace origins cross-site, so anything short of
    ``SameSite=None; Secure; Partitioned`` means the embedded workspace's
    requests silently omit the cookie and auth fails.
    """
    client, store, _resolver = http2_app_setup
    code = OneTimeCode("http2-partitioned-1")
    store.add_one_time_code(code=code)
    response = client.get(f"/authenticate?one_time_code={code}")
    set_cookie = response.headers["set-cookie"].lower()
    assert "samesite=none" in set_cookie
    assert "secure" in set_cookie
    assert "partitioned" in set_cookie


def test_plain_http_authenticate_cookie_stays_lax(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """SameSite=None requires Secure, so the plain-HTTP path keeps Lax (no embedding)."""
    client, store, _resolver = app_setup
    code = OneTimeCode("plain-lax-1")
    store.add_one_time_code(code=code)
    response = client.get(f"/authenticate?one_time_code={code}")
    set_cookie = response.headers["set-cookie"].lower()
    assert "samesite=lax" in set_cookie
    assert "partitioned" not in set_cookie


def test_http2_subdomain_auth_bridge_cookie_is_none_and_partitioned(tmp_path: Path) -> None:
    app, auth_store, _resolver = _make_forward_app(tmp_path, use_http2=True)
    token = create_subdomain_auth_token(
        signing_key=auth_store.get_signing_key(), origin_coordinate=_UNREGISTERED_HOST_ID
    )
    with TestClient(app, follow_redirects=False) as client:
        response = client.get(
            f"/_subdomain_auth?token={token}&next=/",
            headers={"host": f"{_UNREGISTERED_HOST_ID}.localhost:18421"},
        )
    set_cookie = response.headers["set-cookie"].lower()
    assert "samesite=none" in set_cookie
    assert "partitioned" in set_cookie
    assert f"domain={_UNREGISTERED_HOST_ID}.localhost" in set_cookie


@contextmanager
def _make_browser_bridge_app(
    tmp_path: Path, browser_bridge_token: str | None
) -> Generator[tuple[TestClient, FileAuthStore], None, None]:
    app, auth_store, _resolver = _make_forward_app(tmp_path, use_http2=True, browser_bridge_token=browser_bridge_token)
    with TestClient(app, follow_redirects=False) as client:
        yield client, auth_store


@pytest.mark.witnesses("authentication.browser-bridge-absent")
def test_browser_bridge_is_404_when_no_token_configured(tmp_path: Path) -> None:
    """Witnesses ``authentication.browser-bridge-absent``: with no browser-bridge
    token configured, the browser-bridge route does not exist (HTTP 404)."""
    with _make_browser_bridge_app(tmp_path, browser_bridge_token=None) as (client, _store):
        response = client.get("/_bridge?token=anything&next=/")
    assert response.status_code == 404


@pytest.mark.witnesses("authentication.browser-bridge-forged")
def test_browser_bridge_rejects_wrong_token(tmp_path: Path) -> None:
    """Witnesses ``authentication.browser-bridge-forged``: a token presented to
    the browser-bridge route that does not match the configured one is refused
    with HTTP 403 and establishes no session (no Set-Cookie)."""
    with _make_browser_bridge_app(tmp_path, browser_bridge_token="right-token") as (client, _store):
        response = client.get("/_bridge?token=wrong-token&next=/")
        assert response.status_code == 403
        assert "set-cookie" not in response.headers
        # A missing token is rejected the same way (never treated as a match).
        assert client.get("/_bridge").status_code == 403
        # A non-ASCII token is a clean 403, not a 500 (compare_digest raises
        # TypeError on non-ASCII str; the compare must happen on bytes).
        assert client.get("/_bridge?token=%C3%A9&next=/").status_code == 403


@pytest.mark.witnesses("authentication.browser-bridge-token")
@pytest.mark.witnesses(
    "no-open-redirects",
    partial="witnesses the /_bridge call site; the full input space and every route are witnessed elsewhere",
)
def test_browser_bridge_sets_cookie_and_redirects_to_sanitized_next(tmp_path: Path) -> None:
    """The bridge is the browser twin of Electron's preauth cookie injection.

    Witnesses ``authentication.browser-bridge-token``: presenting the exact
    spawn-time token mints a bare-origin session (the minted cookie actually
    signs a subsequent bare-origin request in), spends no one-time code, and
    redirects to a same-origin destination; an off-origin ``next`` collapses
    to ``/`` so the bridge cannot be used as an open redirector.
    """
    with _make_browser_bridge_app(tmp_path, browser_bridge_token="right-token") as (client, store):
        code = OneTimeCode("unspent-during-bridge")
        store.add_one_time_code(code=code)
        response = client.get("/_bridge?token=right-token&next=/goto/host-00000000000000000000000000000000/")
        assert response.status_code == 302
        # A same-origin (root-relative) destination.
        assert response.headers["location"] == "/goto/host-00000000000000000000000000000000/"
        set_cookie = response.headers["set-cookie"].lower()
        assert MNGR_FORWARD_SESSION_COOKIE_NAME in set_cookie
        assert "samesite=none" in set_cookie
        # The minted cookie really signs the browser in on the bare origin: a
        # follow-up request carrying it lands on the signed-in index, not login.
        minted = response.cookies.get(MNGR_FORWARD_SESSION_COOKIE_NAME)
        assert minted is not None
        index = client.get("/", cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: minted})
        assert index.status_code == 200
        assert "Discovered agents" in index.text
        # The bridge consumed no one-time code: a code registered beforehand is
        # still valid afterward.
        assert store.validate_and_consume_code(code=code) is True
        evil = client.get("/_bridge?token=right-token&next=//evil.com/")
        assert evil.headers["location"] == "/"


@pytest.mark.parametrize(
    "embedder_origins, expected_extra_sources",
    [
        ((), ""),
        ((EmbedderOrigin("http://localhost:8420"),), " http://localhost:8420"),
    ],
    ids=("default-deny", "with-embedder"),
)
def test_workspace_responses_carry_the_frame_ancestors_policy(
    tmp_path: Path,
    embedder_origins: tuple[EmbedderOrigin, ...],
    expected_extra_sources: str,
) -> None:
    """Every proxied workspace-origin response gets the appended frame-ancestors CSP.

    The unauthenticated redirect is proxy-generated, but it flows through the
    same middleware seam as real proxied responses, so asserting on it proves
    the injection point without a live backend.
    """
    app, _auth_store, _resolver = _make_forward_app(tmp_path, use_http2=True, embedder_origins=embedder_origins)
    with TestClient(app, base_url=_agent_origin(scheme="https"), follow_redirects=False) as client:
        response = client.get("/", headers={"accept": "text/html"})
    assert response.headers["content-security-policy"] == (
        f"frame-ancestors 'self' https://{_TEST_AGENT_ID}.localhost:18421 "
        f"https://*.{_TEST_AGENT_ID}.localhost:18421{expected_extra_sources}"
    )


_SHELL_LABEL: Final[str] = "system_interface-shell111"
_EDITOR_LABEL: Final[str] = "editor-edit1111"


def _get_from_shell_and_editor_origins(
    tmp_path: Path,
    backend: Callable[[httpx2.Request], httpx2.Response],
    is_default_service_origin_isolated: bool,
) -> tuple[httpx2.Response, httpx2.Response]:
    """One HTML navigation to the default service's label origin and one to another service's, of one agent."""
    preauth = "preauth-origin-isolation"
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        preauth_cookie_value=preauth,
        is_default_service_origin_isolated=is_default_service_origin_isolated,
    )
    instance_key = _make_test_instance_key()
    resolver.add_known_agent(instance_key)
    resolver.update_services(
        instance_key,
        {"system_interface": "http://stub-shell", "editor": "http://stub-editor"},
        {_SHELL_LABEL: "system_interface", _EDITOR_LABEL: "editor"},
    )
    mock_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(backend), follow_redirects=False)
    headers = {"accept": "text/html", "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"}
    with TestClient(app, base_url=_agent_origin(_SHELL_LABEL), follow_redirects=False) as client:
        app.state.http_client = mock_client
        shell_response = client.get("/", headers=headers)
        editor_response = client.get(f"{_agent_origin(_EDITOR_LABEL)}/", headers=headers)
    return shell_response, editor_response


@pytest.mark.witnesses("forwarding.default-service-origin-isolated")
def test_only_the_default_service_origin_asks_for_its_own_agent_cluster(tmp_path: Path) -> None:
    def _answer(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text=f"page of {request.url.host}")

    shell_response, editor_response = _get_from_shell_and_editor_origins(
        tmp_path, _answer, is_default_service_origin_isolated=True
    )

    assert shell_response.text == "page of stub-shell"
    assert shell_response.headers.get_list("origin-agent-cluster") == ["?1"]
    assert editor_response.text == "page of stub-editor"
    assert "origin-agent-cluster" not in editor_response.headers


def test_no_origin_asks_for_its_own_agent_cluster_unless_the_proxy_was_asked_to(tmp_path: Path) -> None:
    def _answer(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, text="ok")

    shell_response, _editor_response = _get_from_shell_and_editor_origins(
        tmp_path, _answer, is_default_service_origin_isolated=False
    )

    assert shell_response.status_code == 200
    assert "origin-agent-cluster" not in shell_response.headers


@pytest.mark.witnesses(
    "forwarding.default-service-origin-isolated",
    partial="covers only that a backend's own Origin-Agent-Cluster value is kept",
)
def test_a_backend_that_sets_origin_agent_cluster_keeps_its_own_value(tmp_path: Path) -> None:
    def _answer(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, headers=[("origin-agent-cluster", "?0")], text="ok")

    shell_response, _editor_response = _get_from_shell_and_editor_origins(
        tmp_path, _answer, is_default_service_origin_isolated=True
    )

    assert shell_response.headers.get_list("origin-agent-cluster") == ["?0"]


@pytest.mark.witnesses("forwarding.proxy-page-origin-isolated")
def test_the_proxys_own_page_on_the_default_service_origin_asks_for_its_own_agent_cluster(tmp_path: Path) -> None:
    def _refuse(request: httpx2.Request) -> httpx2.Response:
        del request
        raise httpx2.ConnectError("backend still starting")

    shell_response, editor_response = _get_from_shell_and_editor_origins(
        tmp_path, _refuse, is_default_service_origin_isolated=True
    )

    assert shell_response.status_code == 503
    assert _is_waiting_page(shell_response.text)
    assert shell_response.headers.get_list("origin-agent-cluster") == ["?1"]
    assert _is_waiting_page(editor_response.text)
    assert "origin-agent-cluster" not in editor_response.headers


@pytest.mark.witnesses(
    "forwarding.proxy-page-origin-isolated",
    partial="covers the page answered for an agent the proxy does not know yet, on the bare agent origin and on a label origin",
)
def test_an_unknown_agents_bare_origin_asks_for_its_own_agent_cluster_and_its_label_origins_do_not(
    tmp_path: Path,
) -> None:
    preauth = "preauth-unknown-agent"
    app, _auth_store, _resolver = _make_forward_app(
        tmp_path, preauth_cookie_value=preauth, is_default_service_origin_isolated=True
    )
    headers = {"accept": "text/html", "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"}
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        bare_response = client.get("/", headers=headers)
        label_response = client.get(f"{_agent_origin(_SHELL_LABEL)}/", headers=headers)

    assert _is_waiting_page(bare_response.text)
    assert bare_response.headers.get_list("origin-agent-cluster") == ["?1"]
    # Nothing says yet that this label names the default service.
    assert _is_waiting_page(label_response.text)
    assert "origin-agent-cluster" not in label_response.headers


def test_bare_origin_responses_carry_no_frame_ancestors(
    app_setup: tuple[TestClient, FileAuthStore, ForwardResolver],
) -> None:
    """The policy applies to workspace origins only; the bare login origin is untouched."""
    client, _store, _resolver = app_setup
    response = client.get("/")
    assert "content-security-policy" not in response.headers


def test_forward_repeat_rate_limiter_reports_the_first_event_per_key() -> None:
    clock = [100.0]
    limiter = ForwardRepeatRateLimiter(interval_seconds=60.0, now_fn=lambda: clock[0])

    assert limiter.suppressed_repeats_if_due("agent-a") == 0
    assert limiter.suppressed_repeats_if_due("agent-b") == 0


def test_forward_repeat_rate_limiter_suppresses_repeats_inside_the_interval() -> None:
    clock = [100.0]
    limiter = ForwardRepeatRateLimiter(interval_seconds=60.0, now_fn=lambda: clock[0])

    assert limiter.suppressed_repeats_if_due("agent-a") == 0
    clock[0] = 130.0
    assert limiter.suppressed_repeats_if_due("agent-a") is None
    clock[0] = 159.9
    assert limiter.suppressed_repeats_if_due("agent-a") is None


def test_forward_repeat_rate_limiter_reports_the_suppressed_count_after_the_interval() -> None:
    clock = [100.0]
    limiter = ForwardRepeatRateLimiter(interval_seconds=60.0, now_fn=lambda: clock[0])

    assert limiter.suppressed_repeats_if_due("agent-a") == 0
    for tick in (110.0, 120.0, 130.0):
        clock[0] = tick
        assert limiter.suppressed_repeats_if_due("agent-a") is None
    clock[0] = 161.0
    assert limiter.suppressed_repeats_if_due("agent-a") == 3
    # The count resets once reported.
    clock[0] = 222.0
    assert limiter.suppressed_repeats_if_due("agent-a") == 0


def test_forward_repeat_rate_limiter_tracks_keys_independently() -> None:
    clock = [100.0]
    limiter = ForwardRepeatRateLimiter(interval_seconds=60.0, now_fn=lambda: clock[0])

    assert limiter.suppressed_repeats_if_due("agent-a") == 0
    clock[0] = 110.0
    assert limiter.suppressed_repeats_if_due("agent-b") == 0
    assert limiter.suppressed_repeats_if_due("agent-a") is None


def test_forward_repeat_rate_limiter_forgets_lapsed_keys_instead_of_growing_forever() -> None:
    """The unresolved-origin key carries the request's own Host label, so the key space must stay bounded.

    Nothing validates that label against a known service, and the forward runs
    for the life of the desktop app -- so a stream of distinct origins must not
    leave a permanent entry each. Lapsed keys are dropped; a key still inside
    its interval never is, or the flood the limiter exists to damp could evict
    the limiter into silence.
    """
    clock = [100.0]
    limiter = ForwardRepeatRateLimiter(interval_seconds=60.0, now_fn=lambda: clock[0])

    for tick in range(4 * _MAX_TRACKED_RATE_LIMIT_KEYS):
        clock[0] = 100.0 + tick
        assert limiter.suppressed_repeats_if_due(f"agent-a|label-{tick}") == 0
        # Warns on every tick, so this key is never a whole interval stale.
        limiter.suppressed_repeats_if_due("agent-hot|shell")

    assert len(limiter.last_logged_at_by_key) <= _MAX_TRACKED_RATE_LIMIT_KEYS
    assert len(limiter.suppressed_count_by_key) <= _MAX_TRACKED_RATE_LIMIT_KEYS
    assert limiter.suppressed_repeats_if_due("agent-hot|shell") is None


# Streaming stall/close regression tests
#
# Regression tests for the forward pool-saturation wedge: an SSE client leg
# that went quiet without disconnecting left the ASGI ``send`` blocked forever
# (the ASGI server has no write timeout for an active stream), pinning the
# suspended body generator and its pooled backend connection until the pool
# saturated and every proxied request 504'd without ever dialing the backend.
# These drive the real streaming response against a real httpx2 client and a
# real socket backend, so they exercise the exact resources that leaked.

_SSE_KEEPALIVE_CHUNK = b": keepalive\n\n"

# Bounds the stub backend's keepalive stream so the test server cannot spin
# forever if a scenario wedges; scenarios finish after a handful of chunks.
_MAX_TEST_KEEPALIVE_CHUNKS = 10_000


async def _serve_sse_keepalives(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Minimal HTTP/1.1 backend: consume the request head, then stream chunked SSE keepalives."""
    for _ in range(100):
        line = await reader.readline()
        if not line or line == b"\r\n":
            break
    writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")
    try:
        for _ in range(_MAX_TEST_KEEPALIVE_CHUNKS):
            writer.write(b"%x\r\n%s\r\n" % (len(_SSE_KEEPALIVE_CHUNK), _SSE_KEEPALIVE_CHUNK))
            await writer.drain()
            await asyncio.sleep(0.005)
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        writer.close()


async def _proxy_body_from(backend_response: httpx2.Response) -> AsyncGenerator[bytes, None]:
    """The same shape as ``_forward_workspace_http``'s ``_stream()``: relays chunks, closes nothing."""
    async for chunk in backend_response.aiter_bytes():
        yield chunk


def _make_events_request_scope(accept_header: bytes) -> dict[str, Any]:
    """Build the ASGI scope for a bare ``GET /api/events`` handed straight to ``_forward_workspace_http``."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.1"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/events",
        "raw_path": b"/api/events",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"accept", accept_header)],
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 18421),
    }


@asynccontextmanager
async def _running_sse_backend() -> AsyncGenerator[int, None]:
    """Serve ``_serve_sse_keepalives`` on a loopback port for the duration of the block."""
    server = await asyncio.start_server(_serve_sse_keepalives, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


@asynccontextmanager
async def _sse_proxy_scenario(
    close_events: list[str],
) -> AsyncGenerator[tuple[httpx2.Response, _StallGuardedStreamingResponse], None]:
    """Yield a live backend SSE response and the guarded streaming response proxying it."""
    async with _running_sse_backend() as listen_port:
        client = httpx2.AsyncClient(timeout=httpx2.Timeout(5.0))
        try:
            backend_response = await client.send(
                client.build_request("GET", f"http://127.0.0.1:{listen_port}/api/events"), stream=True
            )

            async def _close_backend() -> None:
                close_events.append("close_started")
                await backend_response.aclose()
                close_events.append("close_returned")

            response = _StallGuardedStreamingResponse(
                body_generator=_proxy_body_from(backend_response),
                close_backend=_close_backend,
                agent_id=AgentId(),
                status_code=200,
                media_type="text/event-stream",
                headers={},
                send_timeout_seconds=0.2,
            )
            yield backend_response, response
        finally:
            await client.aclose()


class _StallingSendChannel(MutableModel):
    """ASGI send stub that accepts a fixed number of messages, then blocks forever (a quiet client leg)."""

    accepted_message_count: int = Field(description="Messages to accept before stalling")
    sent_messages: list[dict[str, Any]] = Field(default_factory=list, description="Messages accepted so far")

    async def __call__(self, message: MutableMapping[str, Any]) -> None:
        if len(self.sent_messages) >= self.accepted_message_count:
            await asyncio.Event().wait()
        self.sent_messages.append(dict(message))


class _RaisingSendChannel(MutableModel):
    """ASGI send stub that accepts a fixed number of messages, then raises (a torn-down client transport)."""

    accepted_message_count: int = Field(description="Messages to accept before raising")
    sent_messages: list[dict[str, Any]] = Field(default_factory=list, description="Messages accepted so far")

    async def __call__(self, message: MutableMapping[str, Any]) -> None:
        if len(self.sent_messages) >= self.accepted_message_count:
            raise MngrForwardError("simulated client transport failure")
        self.sent_messages.append(dict(message))


class _NeverDisconnectingReceiveChannel(MutableModel):
    """ASGI receive stub for a client leg that never delivers ``http.disconnect``.

    The (empty) request body is delivered once, as a server would, so a handler
    reading it does not block; after that the channel goes silent forever.
    """

    _is_request_delivered: bool = PrivateAttr(default=False)

    async def __call__(self) -> dict[str, Any]:
        if not self._is_request_delivered:
            self._is_request_delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()
        raise MngrForwardError("unreachable: the never-set event resolved")


async def _run_stalled_client_scenario() -> None:
    close_events: list[str] = []
    async with _sse_proxy_scenario(close_events) as (backend_response, response):
        send_channel = _StallingSendChannel(accepted_message_count=2)
        scope = {"type": "http", "asgi": {"spec_version": "2.1", "version": "3.0"}}
        # The full ASGI call must complete on its own once the per-send stall
        # timeout trips; the outer timeout only bounds the test on regression.
        async with asyncio.timeout(10.0):
            await response(scope, _NeverDisconnectingReceiveChannel(), send_channel)
        assert close_events == ["close_started", "close_returned"]
        assert backend_response.is_closed
        assert len(send_channel.sent_messages) == send_channel.accepted_message_count


def test_stalled_client_send_releases_backend_sse_stream() -> None:
    """A client leg that goes quiet mid-stream must not pin the backend response forever."""
    asyncio.run(_run_stalled_client_scenario())


async def _run_stalled_response_start_scenario() -> None:
    close_events: list[str] = []
    async with _sse_proxy_scenario(close_events) as (backend_response, response):
        # Accepts nothing at all: the response *headers* are the send that stalls.
        send_channel = _StallingSendChannel(accepted_message_count=0)
        scope = {"type": "http", "asgi": {"spec_version": "2.1", "version": "3.0"}}
        async with asyncio.timeout(10.0):
            await response(scope, _NeverDisconnectingReceiveChannel(), send_channel)
        assert send_channel.sent_messages == [], "the stall was supposed to happen on the very first send"
        assert close_events == ["close_started", "close_returned"]
        assert backend_response.is_closed


def test_stalled_response_start_releases_backend_sse_stream() -> None:
    """A stall on the response headers -- before the body generator ever starts -- must still free the pool slot.

    Hypercorn writes ``http.response.start`` straight to the socket and drains
    it, so it blocks on the same unwritable client leg as any body chunk. The
    body generator has not been started at that point, and closing an unstarted
    async generator runs none of its body, so cleanup owned by the generator's
    ``finally`` would silently skip this path and pin the pooled backend
    connection for the life of the process.
    """
    asyncio.run(_run_stalled_response_start_scenario())


async def _run_raising_send_scenario() -> None:
    close_events: list[str] = []
    async with _sse_proxy_scenario(close_events) as (backend_response, response):
        send_channel = _RaisingSendChannel(accepted_message_count=2)
        with pytest.raises(MngrForwardError):
            async with asyncio.timeout(10.0):
                await response.stream_response(send_channel)
        # The backend response must be closed by the time stream_response
        # unwinds -- deterministically, not whenever GC finalizes the
        # abandoned generator.
        assert close_events == ["close_started", "close_returned"]
        assert backend_response.is_closed


def test_send_raising_mid_stream_closes_backend_stream_deterministically() -> None:
    """A ``send`` that raises mid-stream must close the backend response without waiting for GC."""
    asyncio.run(_run_raising_send_scenario())


async def _run_sse_write_failure_through_the_forward_handler(
    envelope_output: io.StringIO,
) -> tuple[list[dict[str, Any]], int]:
    """Proxy a real SSE stream through the real handler, fail a client write, then re-use the pool.

    The client's pool holds exactly one connection, so the follow-up request at
    the end is the release assertion: it can only be served if the backend
    stream that just ended gave its slot back.
    """
    async with _running_sse_backend() as listen_port:
        # Accepts the response head plus three chunks, then fails the way a
        # client transport that has been torn down does. Unlike a disconnect
        # (which cancels the response, and httpcore2 closes its own stream under
        # cancellation regardless), this leaves the body generator suspended at
        # its ``yield`` -- so only the response's own ``finally`` gives the
        # pooled slot back.
        send_channel = _RaisingSendChannel(accepted_message_count=4)
        receive_channel = _NeverDisconnectingReceiveChannel()
        scope = _make_events_request_scope(b"text/event-stream")
        http_client = httpx2.AsyncClient(
            follow_redirects=False,
            timeout=httpx2.Timeout(5.0),
            limits=httpx2.Limits(max_connections=1, max_keepalive_connections=1),
        )
        try:
            response = await _forward_workspace_http(
                request=Request(scope, receive_channel),
                backend_url=f"http://127.0.0.1:{listen_port}",
                http_client=http_client,
                agent_id=AgentId(),
                envelope_writer=EnvelopeWriter(output=envelope_output),
                stall_notice_seconds=_STALL_NOTICE_SECONDS,
                is_tunneled=False,
                was_backend_refused=_never_refused,
                is_shell_target=False,
                answered_envelope_limiter=ForwardRepeatRateLimiter(),
                request_headers=NO_REQUEST_HEADERS,
            )
            with pytest.raises(MngrForwardError):
                # The ASGI call must unwind on its own once the write fails; the
                # outer timeout only bounds the test on regression.
                async with asyncio.timeout(10.0):
                    await response(scope, receive_channel, send_channel)
            # Short pool budget so a slot that was never released fails here
            # rather than stalling the test for the full connect budget.
            probe_response = await http_client.send(
                http_client.build_request(
                    "GET",
                    f"http://127.0.0.1:{listen_port}/api/events",
                    timeout=httpx2.Timeout(connect=5.0, read=5.0, write=5.0, pool=2.0),
                ),
                stream=True,
            )
            await probe_response.aclose()
            return send_channel.sent_messages, probe_response.status_code
        finally:
            await http_client.aclose()


def test_forwarded_sse_stream_returns_its_pooled_backend_connection_when_a_client_write_fails() -> None:
    """The handler's own streaming response must free its pooled backend slot when the client leg fails.

    This drives ``_forward_workspace_http`` itself -- not a hand-built response
    -- against a real socket backend over a real, one-connection pool, so it is
    what pins the production wiring rather than a replica of it. A handler that
    returned a plain ``StreamingResponse``, or one that dropped
    ``close_backend``, leaves the backend stream pinned by a body generator
    suspended at its ``yield``, and the follow-up request below then finds no
    free slot and raises ``httpx2.PoolTimeout``: the proxy wedge in miniature
    -- pool saturated, backend never dialed.
    """
    envelope_output = io.StringIO()
    sent_messages, probe_status_code = asyncio.run(_run_sse_write_failure_through_the_forward_handler(envelope_output))

    assert probe_status_code == 200
    message_types = [message["type"] for message in sent_messages]
    assert message_types == ["http.response.start"] + ["http.response.body"] * 3, (
        "the backend stream never reached the client"
    )
    # A client leg that broke says nothing about the backend's health.
    assert _envelope_lines(envelope_output) == []


class _AlreadyDisconnectedReceiveChannel(MutableModel):
    """ASGI receive stub for a client that hung up before the handler ran: the body, then one queued disconnect."""

    _delivered_message_count: int = PrivateAttr(default=0)

    async def __call__(self) -> dict[str, Any]:
        self._delivered_message_count += 1
        if self._delivered_message_count == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        if self._delivered_message_count == 2:
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()
        raise MngrForwardError("unreachable: the never-set event resolved")


@asynccontextmanager
async def _running_unix_socket_sse_backend() -> AsyncGenerator[Path, None]:
    """Serve ``_serve_sse_keepalives`` on a Unix socket, the transport the per-tunnel pools dial."""
    socket_tmpdir = _create_short_path_tmpdir("mngr-fwd-orphan-test-")
    socket_path = Path(socket_tmpdir.name) / "backend.sock"
    server = await asyncio.start_unix_server(_serve_sse_keepalives, path=str(socket_path))
    try:
        yield socket_path
    finally:
        server.close()
        await server.wait_closed()
        socket_tmpdir.cleanup()


async def _forward_for_a_client_that_already_left(accept_header: bytes) -> tuple[int, int]:
    """Proxy one request whose client is gone before the handler starts, then re-use the one-slot pool."""
    async with _running_unix_socket_sse_backend() as socket_path:
        scope = _make_events_request_scope(accept_header)
        transport = httpx2.AsyncHTTPTransport(
            uds=str(socket_path), limits=httpx2.Limits(max_connections=1, max_keepalive_connections=1)
        )
        http_client = httpx2.AsyncClient(transport=transport, follow_redirects=False, timeout=_PROXY_TIMEOUT)
        try:
            response = await _forward_workspace_http(
                request=Request(scope, _AlreadyDisconnectedReceiveChannel()),
                backend_url="http://localhost:8010",
                http_client=http_client,
                agent_id=AgentId(),
                envelope_writer=EnvelopeWriter(output=io.StringIO()),
                stall_notice_seconds=_STALL_NOTICE_SECONDS,
                is_tunneled=False,
                was_backend_refused=_never_refused,
                is_shell_target=False,
                answered_envelope_limiter=ForwardRepeatRateLimiter(),
                request_headers=NO_REQUEST_HEADERS,
            )
            # Short pool budget so a slot that was never released fails here
            # rather than stalling the test for the full pool budget.
            probe_response = await http_client.send(
                http_client.build_request(
                    "GET",
                    "http://localhost:8010/api/events",
                    timeout=httpx2.Timeout(connect=5.0, read=5.0, write=5.0, pool=2.0),
                ),
                stream=True,
            )
            await probe_response.aclose()
            return response.status_code, probe_response.status_code
        finally:
            await http_client.aclose()


@pytest.mark.parametrize("accept_header", [b"application/json", b"text/event-stream"], ids=["plain", "sse"])
def test_request_whose_client_left_before_the_handler_ran_gives_its_pooled_connection_back(
    accept_header: bytes,
) -> None:
    """A client that is already gone when the backend race starts must not cost a pool slot.

    After a machine wakes, requests wait behind the tunnel rebuild and their
    clients give up meanwhile, so the race sees the disconnect at once and
    cancels a backend request that has only just connected. The backend is a
    Unix socket, as for a tunnel: over loopback TCP the cancel lands during the
    connect instead, where the pool already cleans up.
    """
    status_code, probe_status_code = asyncio.run(_forward_for_a_client_that_already_left(accept_header))

    assert status_code == 499
    assert probe_status_code == 200


async def _collect_incremental_sse_deliveries() -> list[dict[str, Any]]:
    """Proxy an unbounded SSE backend and capture the messages delivered before the client leg tears down.

    The backend streams keepalive chunks forever, so any body message the client
    receives is proof the proxy relays bytes as they arrive rather than waiting
    for the response to complete. A ``_RaisingSendChannel`` accepts the response
    head plus two body chunks and then tears down, unwinding the ASGI call at
    once instead of waiting on the stall guard.
    """
    async with _running_sse_backend() as listen_port:
        send_channel = _RaisingSendChannel(accepted_message_count=3)
        receive_channel = _NeverDisconnectingReceiveChannel()
        scope = _make_events_request_scope(b"text/event-stream")
        http_client = httpx2.AsyncClient(follow_redirects=False, timeout=httpx2.Timeout(5.0))
        try:
            response = await _forward_workspace_http(
                request=Request(scope, receive_channel),
                backend_url=f"http://127.0.0.1:{listen_port}",
                http_client=http_client,
                agent_id=AgentId(),
                envelope_writer=EnvelopeWriter(output=io.StringIO()),
                stall_notice_seconds=_STALL_NOTICE_SECONDS,
                is_tunneled=False,
                was_backend_refused=_never_refused,
                is_shell_target=False,
                answered_envelope_limiter=ForwardRepeatRateLimiter(),
                request_headers=NO_REQUEST_HEADERS,
            )
            with pytest.raises(MngrForwardError):
                async with asyncio.timeout(10.0):
                    await response(scope, receive_channel, send_channel)
            return send_channel.sent_messages
        finally:
            await http_client.aclose()


@pytest.mark.witnesses("forwarding.sse-streamed")
def test_sse_stream_delivers_backend_bytes_to_the_client_as_they_arrive() -> None:
    """Event-stream bytes flow to the client incrementally, without waiting for the backend to finish."""
    messages = asyncio.run(_collect_incremental_sse_deliveries())

    assert messages[0]["type"] == "http.response.start"
    body_messages = [message for message in messages if message["type"] == "http.response.body"]
    # Two chunks were delivered while the backend's stream was still open (it
    # emits keepalives without end), so the proxy did not wait for completion.
    assert len(body_messages) == 2
    # The delivered bytes are the backend's own SSE payload, passed through.
    assert all(_SSE_KEEPALIVE_CHUNK in message["body"] for message in body_messages)


def test_subdomain_forward_distinguishes_pool_exhaustion_from_backend_timeout(tmp_path: Path) -> None:
    """``PoolTimeout`` (proxy pool exhausted, backend never dialed) must be tellable apart from a backend timeout.

    Both used to surface as an identical 504 "Backend timed out" +
    ``CONNECT_ERROR``, which made a saturated proxy indistinguishable from a
    wedged backend -- so minds read the proxy's own saturation as the workspace
    being sick and restarted it. ``POOL_EXHAUSTED`` says whose fault it is.
    """
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-pool-timeout"
    app, _captured, env_out, mock_client = _make_forward_app_with_capture(
        tmp_path,
        instance_key,
        preauth,
        raise_error=httpx2.PoolTimeout,
    )

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        sse_response = client.get(
            "/api/events",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "text/event-stream",
            },
        )
        plain_response = client.get(
            "/api/state",
            headers={
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                "accept": "application/json",
            },
        )

    assert sse_response.status_code == 504
    assert sse_response.text == "Proxy connection pool exhausted"
    assert plain_response.status_code == 504
    assert plain_response.text == "Proxy connection pool exhausted"
    lines = _envelope_lines(env_out)
    assert len(lines) == 2
    for line in lines:
        payload = json.loads(line)["payload"]
        assert payload["type"] == "system_interface_backend_failure"
        assert payload["reason"] == "POOL_EXHAUSTED"
        # ``POOL_EXHAUSTED`` is a device-side reason, and a device-side detail is
        # what the recovery card expands verbatim behind "See details".
        # ``PoolTimeout`` stringifies empty, so without a description of its own
        # the class-name fallback would put the bare word in front of a user.
        assert "PoolTimeout" not in payload["detail"]
        assert "pool" in payload["detail"]


class _FixedSocketTunnelManager(SSHTunnelManager):
    """SSHTunnelManager that reports a tunnel socket path without opening a tunnel."""

    reported_socket_path: Path = Field(description="Path reported for every tunnel")

    def get_tunnel_socket_path(self, ssh_info: RemoteSSHInfo, remote_host: str, remote_port: int) -> Path:
        return self.reported_socket_path


def _pool_ceiling_of(client: httpx2.AsyncClient) -> int:
    """Read back the connection ceiling httpx2 built into a client's transport pool.

    httpx2 keeps ``limits`` only long enough to construct the pool, so confirming
    that a client was given one means reading the pool it built. The instance
    dictionaries are walked rather than the attributes because neither hop
    type-checks: ``AsyncClient._transport`` is annotated as the abstract
    ``AsyncBaseTransport``, which declares no pool at all, and ``_pool`` is in
    turn a union whose other arm is the stub raised when SOCKS support is
    missing, which declares no ceiling.
    """
    pool = client._transport.__dict__["_pool"]
    return int(pool.__dict__["_max_connections"])


def test_both_proxying_http_clients_are_built_with_explicit_pool_ceilings(tmp_path: Path) -> None:
    """Neither proxying client may fall back to httpx2's default connection ceiling.

    That default (100) is exactly hypercorn's ``h2_max_concurrent_streams``, and
    the coincidence is what turned a handful of wedged streaming responses into
    a proxy-wide dead end: every later request timed out waiting for a pooled
    slot without ever dialing a backend. Each ``limits=`` kwarg is one word, and
    losing either restores that ceiling silently.
    """
    instance_key = _make_test_instance_key()
    preauth = "preauth-cookie-pool-limits"
    app, _captured, _env_out, _mock_client = _make_forward_app_with_capture(tmp_path, instance_key, preauth)

    # Entered so the lifespan builds the direct client the way production does.
    with TestClient(app, base_url=_agent_origin(coordinate=_TEST_HOST_ID), follow_redirects=False):
        assert _pool_ceiling_of(app.state.http_client) == _PROXY_POOL_LIMITS.max_connections

    # No socket is opened: the tunnel client is only constructed, never dialed.
    tunnel_client = _get_tunnel_http_client(
        tunnel_manager=_FixedSocketTunnelManager(reported_socket_path=tmp_path / "tunnel.sock"),
        backend_url="http://stub-backend:8000",
        ssh_info=RemoteSSHInfo(user="root", host="stub-host", port=22, key_path=tmp_path / "fake_key"),
        ssh_http_clients={},
        ssh_http_clients_lock=threading.Lock(),
    )
    assert tunnel_client is not None
    try:
        assert _pool_ceiling_of(tunnel_client) == _TUNNEL_POOL_LIMITS.max_connections
    finally:
        asyncio.run(tunnel_client.aclose())


def _serve_one_ok_response(listener: socket_module.socket, is_listening: threading.Event) -> None:
    """Once ``is_listening`` is set, accept one connection and answer it with a 200."""
    if not is_listening.wait(timeout=_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS):
        return
    listener.settimeout(_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS)
    conn, _ = listener.accept()
    with conn:
        _drain_request(conn)
        conn.sendall(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\nconnection: close\r\n\r\nok")


class _ListenOnFirstRetryHandler(logging.Handler):
    """Starts a bound listener listening the moment httpcore2 logs that it is re-dialing a failed connection."""

    def __init__(self, listener: socket_module.socket, is_listening: threading.Event) -> None:
        super().__init__(level=logging.DEBUG)
        self._listener = listener
        self._is_listening = is_listening

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage().startswith("retry.started") and not self._is_listening.is_set():
            self._listener.listen()
            self._is_listening.set()


def test_http_forward_redials_a_connection_its_local_tunnel_socket_refused(tmp_path: Path) -> None:
    """A tunnel socket that refuses a dial (a full queue on macOS) costs the request nothing once it accepts again.

    The socket is bound but not yet listening, so the first dial is refused.
    It starts listening when the tunnel's HTTP client logs its re-dial, so the
    test needs no timing: without the re-dial the proxy answers 503.
    """
    preauth = "preauth-cookie-http-redial"
    httpcore_connection_logger = logging.getLogger("httpcore2.connection")
    original_level = httpcore_connection_logger.level
    with _create_short_path_tmpdir("mngr-fwd-redial-test-") as tmpdir:
        socket_path = Path(tmpdir) / "redial.sock"
        listener = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        listener.bind(str(socket_path))
        is_listening = threading.Event()
        server_thread = threading.Thread(target=_serve_one_ok_response, args=(listener, is_listening), daemon=True)
        server_thread.start()
        retry_handler = _ListenOnFirstRetryHandler(listener, is_listening)
        httpcore_connection_logger.addHandler(retry_handler)
        httpcore_connection_logger.setLevel(logging.DEBUG)
        try:
            app, _envelope_output = _make_refusing_tunnel_app(tmp_path, socket_path, preauth, listen_port=18427)
            with TestClient(app, base_url=_agent_origin(port=18427), follow_redirects=False) as client:
                response = client.get(
                    "/assets/icon.svg",
                    headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "image/svg+xml"},
                )
        finally:
            httpcore_connection_logger.removeHandler(retry_handler)
            httpcore_connection_logger.setLevel(original_level)
            # A server that never started listening is left waiting out its own timeout as a daemon.
            if is_listening.is_set():
                server_thread.join(timeout=_STUB_BACKEND_ACCEPT_TIMEOUT_SECONDS)
            listener.close()

    assert response.status_code == 200
    assert response.text == "ok"


# Fragments of the debug lines the handler logs when a disconnect ties with the
# handoff of an event stream or of a relay. Each is the one observable that
# separates that branch from the one for a disconnect that arrives *before* the
# backend answers, which is otherwise identical in everything the caller can see.
_SSE_TIE_BRANCH_LOG_FRAGMENT: Final[str] = "as the backend stream"
_RELAY_TIE_BRANCH_LOG_FRAGMENT: Final[str] = "as the backend for"


async def _run_simultaneous_disconnect_and_handoff(
    envelope_output: io.StringIO,
    accept_header: bytes,
    backend_headers: Mapping[str, str],
) -> tuple[Response, list[httpx2.Response], list[str]]:
    """Open an SSE backend stream and deliver the client's disconnect in the same event loop step.

    The ``asyncio.Barrier`` is what rendezvouses the two: the backend handler and
    the receive channel both wait on it, so neither can finish before the other
    has arrived. The receive channel is deliberately let there first (the handler
    yields once before rendezvousing), which leaves the handler as the party that
    releases the barrier and therefore runs on without yielding, while the
    receive channel's wakeup is already queued ahead of the ``asyncio.wait``
    waiter's. Both tasks therefore finish before that waiter resumes, putting
    both in its ``done`` set. Which branch actually ran is not assumed: the
    caller checks the branch's own log line.

    The receive channel delivers exactly one ``http.disconnect`` and then goes
    silent, which is what hypercorn does (``HTTPStream.handle`` queues one when
    the stream closes). Returns the handler's response, the backend responses
    the transport produced, and the chunks pulled from the backend stream.
    """
    handoff_barrier = asyncio.Barrier(2)
    backend_responses: list[httpx2.Response] = []
    streamed_chunks: list[str] = []

    async def _backend_body() -> AsyncGenerator[bytes, None]:
        streamed_chunks.append("chunk")
        yield _SSE_KEEPALIVE_CHUNK

    async def _handle(request: httpx2.Request) -> httpx2.Response:
        # Hand the loop over first, so the client's disconnect is the party
        # already waiting at the rendezvous rather than the one releasing it.
        await asyncio.sleep(0)
        await handoff_barrier.wait()
        backend_response = httpx2.Response(200, headers=dict(backend_headers), content=_backend_body())
        backend_responses.append(backend_response)
        return backend_response

    is_body_delivered = False
    is_disconnect_delivered = False

    async def _receive() -> Message:
        nonlocal is_body_delivered, is_disconnect_delivered
        if not is_body_delivered:
            is_body_delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        if is_disconnect_delivered:
            await asyncio.Event().wait()
        await handoff_barrier.wait()
        is_disconnect_delivered = True
        return {"type": "http.disconnect"}

    scope = _make_events_request_scope(accept_header)
    http_client = httpx2.AsyncClient(transport=_UnreadBodyMockTransport(_handle), follow_redirects=False)
    try:
        response = await _forward_workspace_http(
            request=Request(scope, _receive),
            backend_url="http://stub-backend",
            http_client=http_client,
            agent_id=AgentId(),
            envelope_writer=EnvelopeWriter(output=envelope_output),
            stall_notice_seconds=_STALL_NOTICE_SECONDS,
            is_tunneled=False,
            was_backend_refused=_never_refused,
            is_shell_target=False,
            answered_envelope_limiter=ForwardRepeatRateLimiter(),
            request_headers=NO_REQUEST_HEADERS,
        )
    finally:
        await http_client.aclose()
    return response, backend_responses, streamed_chunks


@pytest.mark.parametrize(
    "accept_header, backend_headers, tie_branch_log_fragment",
    [
        (b"text/event-stream", {"content-type": "text/event-stream"}, _SSE_TIE_BRANCH_LOG_FRAGMENT),
        # A declared length past the relay buffer, so the handoff completes as
        # soon as the headers are in, exactly as an event stream's does.
        (b"*/*", {"content-length": str(2 * _RELAY_BUFFER_BYTES)}, _RELAY_TIE_BRANCH_LOG_FRAGMENT),
    ],
    ids=["event-stream", "relay"],
)
def test_handoff_that_ties_with_the_client_disconnect_releases_the_backend_stream(
    accept_header: bytes, backend_headers: Mapping[str, str], tie_branch_log_fragment: str
) -> None:
    """A disconnect that lands with the backend handoff must end the request, not start a stream.

    Both tasks can finish in the same ``asyncio.wait``, and only one
    ``http.disconnect`` is ever queued -- so a stream handed on here would be
    invisible to starlette's own disconnect watcher, while writes to a
    connection asyncio has already lost are discarded rather than failing or
    blocking. Neither the watcher nor the stall guard would end it, and neither
    a system interface's event stream nor a long download ends soon on its own,
    so the pooled backend connection would stay pinned.
    """
    envelope_output = io.StringIO()
    logged_messages: list[str] = []
    sink_id = logger.add(logged_messages.append, level="DEBUG")
    try:
        response, backend_responses, streamed_chunks = asyncio.run(
            _run_simultaneous_disconnect_and_handoff(envelope_output, accept_header, backend_headers)
        )
    finally:
        logger.remove(sink_id)

    assert response.status_code == 499
    # Nothing in the outcome tells the tie apart from a disconnect that simply
    # won outright: that branch also ends 499, also produces a backend response
    # (the transport builds one before the cancelled handoff unwinds) and also
    # ends up closed, because httpx2 closes the response itself when ``send`` is
    # cancelled. The branch's own log line is the discriminator.
    assert any(tie_branch_log_fragment in message for message in logged_messages), (
        "the disconnect never tied with the handoff, so the branch under test did not run"
    )
    assert len(backend_responses) == 1
    # Proves the handler entered ``aclose`` on the stream it had just been
    # handed. Releasing the pooled slot itself is covered where a real pool
    # exists, in
    # ``test_forwarded_sse_stream_returns_its_pooled_backend_connection_when_a_client_write_fails``.
    assert backend_responses[0].is_closed
    assert streamed_chunks == [], "the stream was served to a client that had already gone"
    # A client hanging up says nothing about the backend's health.
    assert _envelope_lines(envelope_output) == []


def test_unresolved_service_origin_logs_a_rate_limited_warning(tmp_path: Path, log_warnings: list[str]) -> None:
    """An unroutable origin must leave a log line, and the 1 Hz loader poll must not flood it.

    Regression for the invisible "Loading workspace" wedge: the 503 loader was
    served with no trace in any log, and the UNRESOLVED envelope is deliberately
    ignored by the health machinery -- so a wedged label map was undiagnosable
    from a log bundle. One rate-limited warning per agent+label is the trace.
    """
    envelope_output = io.StringIO()
    preauth = "preauth-unresolved-log"
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        envelope_output=envelope_output,
        preauth_cookie_value=preauth,
    )
    # The shell is routable; the app's label is not (its registration never arrived).
    _register_default_service(resolver, "http://stub-shell")

    with TestClient(app, base_url=_agent_origin("myapp-x7k9q2w1"), follow_redirects=False) as client:
        for _ in range(3):
            response = client.get(
                "/",
                headers={
                    "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}",
                    "accept": "text/html",
                },
            )
            assert response.status_code == 503

    unresolved_warnings = [message for message in log_warnings if "Resolved no backend" in message]
    # Three polls inside the rate-limit interval produce exactly one line.
    assert len(unresolved_warnings) == 1
    assert "myapp-x7k9q2w1" in unresolved_warnings[0]
    # The failure envelope still flows for every request (consumers, not logs).
    payloads = [json.loads(line)["payload"] for line in _envelope_lines(envelope_output)]
    assert [p["reason"] for p in payloads] == ["UNRESOLVED", "UNRESOLVED", "UNRESOLVED"]


@pytest.mark.parametrize(
    "is_discovery_reported, expected_state",
    [(False, "not every provider has reported to discovery yet"), (True, "discovery does not list it")],
)
def test_request_for_an_unknown_agent_logs_a_rate_limited_warning(
    tmp_path: Path, log_warnings: list[str], is_discovery_reported: bool, expected_state: str
) -> None:
    """A request naming an agent discovery does not know leaves one log line per interval, saying why."""
    preauth = "preauth-unknown-agent-log"
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    if is_discovery_reported:
        resolver.set_discovery_complete(True)

    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        for _ in range(3):
            response = client.get(
                "/", headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "text/html"}
            )
            assert response.status_code == 503

    unknown_warnings = [message for message in log_warnings if "Resolved no agent" in message]
    assert len(unknown_warnings) == 1
    assert _TEST_AGENT_ID in unknown_warnings[0]
    assert expected_state in unknown_warnings[0]


def test_websocket_for_an_unknown_agent_logs_a_rate_limited_warning(tmp_path: Path, log_warnings: list[str]) -> None:
    """A WebSocket naming an agent discovery does not know leaves the same one line per interval as HTTP does."""
    preauth = "preauth-unknown-agent-ws-log"
    app, _auth_store, _resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)

    with TestClient(app) as client:
        for _ in range(2):
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect(
                    f"{_agent_origin(scheme='ws')}/api/ws",
                    headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
                ):
                    pass
            assert exc_info.value.code == 1013

    unknown_warnings = [message for message in log_warnings if "Resolved no agent" in message]
    assert len(unknown_warnings) == 1
    assert _TEST_AGENT_ID in unknown_warnings[0]
    assert "closing the WebSocket with 1013" in unknown_warnings[0]


def test_unresolved_service_origin_warning_names_the_agents_events_stream_state(
    tmp_path: Path, log_warnings: list[str]
) -> None:
    """The unresolved-origin warning says what the agent's events stream is doing.

    Without it, a label that never arrived could not be told apart from a stream
    that died or one alive but no longer delivering.
    """
    preauth = "preauth-unresolved-stream-state"
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        preauth_cookie_value=preauth,
        is_stream_manager_attached=True,
    )
    _register_default_service(resolver, "http://stub-shell")

    with TestClient(app, base_url=_agent_origin("myapp-x7k9q2w1"), follow_redirects=False) as client:
        response = client.get(
            "/",
            headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "text/html"},
        )
        assert response.status_code == 503

    unresolved_warnings = [message for message in log_warnings if "Resolved no backend" in message]
    assert len(unresolved_warnings) == 1
    assert "no events stream running" in unresolved_warnings[0]


def test_unresolved_service_origin_on_a_websocket_logs_a_rate_limited_warning(
    tmp_path: Path, log_warnings: list[str]
) -> None:
    """The websocket leg of the same wedge must leave the same trace.

    An already-loaded SPA whose only live channel is a websocket never issues
    another HTTP request, so the HTTP warning alone would leave that shape of
    the wedge invisible -- the case the handler's own comment calls out as the
    one that leaves minds blind. The reconnect loop retries about once a
    second, so this line is rate-limited exactly like the HTTP one.
    """
    envelope_output = io.StringIO()
    preauth = "preauth-unresolved-ws-log"
    app, _auth_store, resolver = _make_forward_app(
        tmp_path,
        envelope_output=envelope_output,
        preauth_cookie_value=preauth,
    )
    # The shell is routable; the app's label is not (its registration never arrived).
    _register_default_service(resolver, "http://stub-shell")

    with TestClient(app) as client:
        for _ in range(2):
            # The handler closes before accepting, which the test client
            # surfaces as a WebSocketDisconnect on connect.
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect(
                    f"ws://myapp-x7k9q2w1.{_TEST_AGENT_ID}.localhost:18421/api/ws",
                    headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
                ):
                    pass
            # 1013 (try again later) is the retry close code, so the client reconnects.
            assert exc_info.value.code == 1013

    unresolved_warnings = [message for message in log_warnings if "Resolved no backend" in message]
    assert len(unresolved_warnings) == 1
    assert "myapp-x7k9q2w1" in unresolved_warnings[0]
    # The failure envelope still flows for every attempt (consumers, not logs).
    payloads = [json.loads(line)["payload"] for line in _envelope_lines(envelope_output)]
    assert [p["reason"] for p in payloads] == ["UNRESOLVED", "UNRESOLVED"]


@pytest.mark.witnesses(
    "forwarding.legacy-host-origin",
    partial="covers the HTML-navigation redirect and the non-navigation HTTP refusal; the websocket refusal is in test_legacy_host_origin_websocket_closes_with_the_origin_moved_code",
)
def test_legacy_host_origin_html_navigation_redirects_to_the_agent_origin(tmp_path: Path) -> None:
    """A persisted pre-agent-keying URL (host-<hex> origin) 301s to the canonical agent origin."""
    app, auth_store, resolver = _make_forward_app(tmp_path)
    _register_default_service(resolver, "http://stub-backend")
    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, base_url=_agent_origin("svc", coordinate=_TEST_HOST_ID), follow_redirects=False) as client:
        html_response = client.get(
            "/some/page?x=1",
            headers={"accept": "text/html"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
        non_html_response = client.get(
            "/api/data",
            headers={"accept": "application/json"},
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
    assert html_response.status_code == 301
    assert html_response.headers["location"] == f"http://svc.{_TEST_AGENT_ID}.localhost:18421/some/page?x=1"
    # Non-navigations from a stale open page fail fast; a reload heals them.
    assert non_html_response.status_code == 404


@pytest.mark.witnesses(
    "forwarding.legacy-host-origin",
    partial="covers only the websocket refusal ('any other request refused, not forwarded'); the navigation redirect is in test_legacy_host_origin_html_navigation_redirects_to_the_agent_origin",
)
@pytest.mark.witnesses("forwarding.ws-legacy-host-coordinate")
@pytest.mark.witnesses(
    "forwarding.ws-refused-at-handshake",
    partial=(
        "witnesses the legacy-host-coordinate refusal cause (refused on connect, before any accepted "
        "socket); the 'carries no reason on the WebSocket layer' clause is RFC/browser-level and not "
        "observable through the in-process ASGI test client"
    ),
)
def test_legacy_host_origin_websocket_closes_with_the_origin_moved_code(tmp_path: Path) -> None:
    """A websocket to a legacy host-<hex> origin closes with 4004 even though the agent resolves.

    Sockets cannot be redirected, so the shim closes them with a distinct code
    (4004, not the 1013 retry code) telling the opener to heal by reloading
    onto the canonical agent origin. Asserting 4004 rather than 1013 also
    proves the resolvable agent did not take the unresolved branch.
    """
    preauth = "preauth-cookie-legacy-ws"
    app, _auth_store, resolver = _make_forward_app(tmp_path, preauth_cookie_value=preauth)
    _register_default_service(resolver, "http://stub-backend")
    with TestClient(app, base_url=_agent_origin("svc", coordinate=_TEST_HOST_ID)) as client:
        # ``websocket_connect`` ignores ``base_url``, so the legacy origin must
        # be in the URL itself for the handler to route on the host header. The
        # handler closes the socket before accepting, which the test client
        # surfaces as a WebSocketDisconnect on connect.
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(
                f"ws://svc.{_TEST_HOST_ID}.localhost:18421/api/ws",
                headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}"},
            ):
                pass
    assert exc_info.value.code == 4004
    assert exc_info.value.reason == "Origin moved to its agent-keyed URL"


@pytest.mark.witnesses("authentication.bridge-canonicalizes-host-coordinate")
def test_goto_canonicalizes_a_legacy_host_coordinate(tmp_path: Path) -> None:
    """/goto/<host-id>/ (a persisted window URL) bridges onto the canonical agent origin."""
    app, auth_store, resolver = _make_forward_app(tmp_path)
    instance_key = _make_test_instance_key()
    resolver.add_known_agent(instance_key)
    cookie = create_session_cookie(auth_store.get_signing_key())
    with TestClient(app, follow_redirects=False) as client:
        response = client.get(
            f"/goto/{_TEST_HOST_ID}/",
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: cookie},
        )
    assert response.status_code == 302
    assert response.headers["Location"].startswith(f"http://{_TEST_AGENT_ID}.localhost:18421/_subdomain_auth?")


# goto-bridge behavior witnesses
#
# These drive the whole cookie bridge end to end: the bare origin's
# ``/goto/<coordinate>/`` route mints a short-lived token bound to one agent
# and 302s the browser to that agent, whose ``/_subdomain_auth`` endpoint
# verifies the token and sets the agent's domain-scoped session cookie.

# A second well-formed agent id, distinct from ``_TEST_AGENT_ID``, for the
# token-audience test (a token minted for one agent, presented on another).
_OTHER_AGENT_ID: Final = TEST_AGENT_ID_2


def _make_goto_bridge_app(tmp_path: Path) -> tuple[FastAPI, FileAuthStore]:
    """A plain forward app (no registered backends) for the ``/goto`` cookie bridge."""
    app, auth_store, _resolver = _make_forward_app(tmp_path)
    return app, auth_store


def _session_cookie_from_set_cookie(set_cookie_header: str) -> str:
    """Extract the ``mngr_forward_session`` value from a ``Set-Cookie`` header."""
    name, _, value = set_cookie_header.split(";", 1)[0].partition("=")
    assert name == MNGR_FORWARD_SESSION_COOKIE_NAME, set_cookie_header
    return value


def _make_expired_subdomain_auth_token(signing_key: CookieSigningKey, origin_coordinate: str, age_seconds: int) -> str:
    return _backdated_signed_value(signing_key, origin_coordinate, _SUBDOMAIN_AUTH_SALT, age_seconds)


@pytest.mark.witnesses("authentication.bridge-roundtrip")
def test_bridge_roundtrip_lands_signed_in_on_agent_origin(tmp_path: Path) -> None:
    """Following the bridge lands the user signed in on the agent origin, at "/", with no credential asked."""
    app, store = _make_goto_bridge_app(tmp_path)
    signing_key = store.get_signing_key()
    bare_session = create_session_cookie(signing_key)
    with TestClient(app, follow_redirects=False) as client:
        # Hop 1: the bare-origin bridge 302s the browser to the agent origin.
        hop1 = client.get(
            f"/goto/{_TEST_AGENT_ID}/",
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: bare_session},
        )
        assert hop1.status_code == 302
        redemption = urlsplit(hop1.headers["location"])
        assert redemption.netloc == f"{_TEST_AGENT_ID}.localhost:18421"
        # Hop 2: redeeming the token on the agent origin sets the session cookie
        # and sends the browser on to the agent path "/".
        hop2 = client.get(f"/_subdomain_auth?{redemption.query}", headers={"host": redemption.netloc})
    assert hop2.status_code == 302
    assert hop2.headers["location"] == "/"
    # Signed in there: the cookie the bridge set is a valid session cookie.
    session_value = _session_cookie_from_set_cookie(hop2.headers["set-cookie"])
    assert verify_session_cookie(cookie_value=session_value, signing_key=signing_key) is True
    # The user was never asked for a credential: the whole flow was automatic
    # 302 redirects driven by the pre-existing bare-origin session -- no OTP
    # was presented (neither hop returned a sign-in prompt or an auth refusal).
    # The first hop sets nothing on the agent origin: that cookie comes only
    # from redeeming the token.
    assert f"domain={_TEST_AGENT_ID}" not in ", ".join(hop1.headers.get_list("set-cookie")).lower()


@pytest.mark.witnesses(
    "authentication.bridge-covers-service-origins",
    partial="witnesses the Domain-scoped cookie plus one representative service origin; that it covers every service origin at any depth is the browser's domain-match rule",
)
def test_bridge_cookie_covers_default_service_and_service_origins(tmp_path: Path) -> None:
    """One bridge hop sets a domain-scoped cookie that authenticates the default service and a service origin alike."""
    app, store = _make_goto_bridge_app(tmp_path)
    signing_key = store.get_signing_key()
    bare_session = create_session_cookie(signing_key)
    with TestClient(app, follow_redirects=False) as client:
        hop1 = client.get(
            f"/goto/{_TEST_AGENT_ID}/",
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: bare_session},
        )
        redemption = urlsplit(hop1.headers["location"])
        hop2 = client.get(f"/_subdomain_auth?{redemption.query}", headers={"host": redemption.netloc})
        set_cookie = hop2.headers["set-cookie"]
        session_value = _session_cookie_from_set_cookie(set_cookie)
        # The cookie is scoped to the whole agent domain, so the browser sends
        # it to the default-service origin and every service origin beneath it.
        assert f"domain={_TEST_AGENT_ID}.localhost" in set_cookie.lower()
        # No separate bridge hop per origin: the one cookie authenticates the
        # default-service origin and a service origin alike. An authenticated request to
        # an origin with no resolved backend yields the 503 loader; only an
        # *unauthenticated* one is bounced back to /goto -- so a 503 (not a
        # 302) is the proof the cookie was accepted at that origin.
        default_service = client.get(
            "/",
            headers={
                "host": f"{_TEST_AGENT_ID}.localhost:18421",
                "accept": "text/html",
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={session_value}",
            },
        )
        service = client.get(
            "/",
            headers={
                "host": f"svc.{_TEST_AGENT_ID}.localhost:18421",
                "accept": "text/html",
                "cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={session_value}",
            },
        )
    assert default_service.status_code == 503
    assert service.status_code == 503


@pytest.mark.witnesses("authentication.bridge-destination")
def test_bridge_destination_survives_the_bridge(tmp_path: Path) -> None:
    """A same-origin destination path is carried through the bridge to the final landing."""
    app, store = _make_goto_bridge_app(tmp_path)
    bare_session = create_session_cookie(store.get_signing_key())
    with TestClient(app, follow_redirects=False) as client:
        hop1 = client.get(
            f"/goto/{_TEST_AGENT_ID}/?next=/some/page",
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: bare_session},
        )
        redemption = urlsplit(hop1.headers["location"])
        assert redemption.netloc == f"{_TEST_AGENT_ID}.localhost:18421"
        hop2 = client.get(f"/_subdomain_auth?{redemption.query}", headers={"host": redemption.netloc})
    assert hop2.status_code == 302
    assert hop2.headers["location"] == "/some/page"


@pytest.mark.witnesses("authentication.bridge-service-destination")
def test_bridge_returns_to_the_exact_service_origin(tmp_path: Path) -> None:
    """A navigation to a service origin without an agent session is bridged back to that same service origin."""
    app, store = _make_goto_bridge_app(tmp_path)
    bare_session = create_session_cookie(store.get_signing_key())
    service_origin = f"svc.{_TEST_AGENT_ID}.localhost:18421"
    with TestClient(app, follow_redirects=False) as client:
        # A navigation to the service origin with no agent session there is sent
        # through the goto bridge, carrying the service label so the bounce
        # returns to the exact origin that sent the user.
        navigation = client.get("/", headers={"host": service_origin, "accept": "text/html"})
        assert navigation.status_code == 302
        goto = urlsplit(navigation.headers["location"])
        assert goto.path == f"/goto/{_TEST_AGENT_ID}/"
        assert "service=svc" in goto.query
        # Following the bridge with the bare session returns to the service origin.
        hop1 = client.get(
            f"{goto.path}?{goto.query}",
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: bare_session},
        )
        assert hop1.status_code == 302
        redemption = urlsplit(hop1.headers["location"])
        assert redemption.netloc == service_origin
        # Redeeming on that service origin lands the user back on it, at "/".
        hop2 = client.get(f"/_subdomain_auth?{redemption.query}", headers={"host": redemption.netloc})
    assert hop2.status_code == 302
    assert hop2.headers["location"] == "/"


@pytest.mark.witnesses("authentication.token-bound-to-agent")
def test_bridge_token_is_bound_to_its_agent(tmp_path: Path) -> None:
    """A bridge token minted for one agent is refused on a different agent's origin, setting no cookie."""
    app, store = _make_goto_bridge_app(tmp_path)
    token = create_subdomain_auth_token(signing_key=store.get_signing_key(), origin_coordinate=_TEST_AGENT_ID)
    with TestClient(app, follow_redirects=False) as client:
        response = client.get(
            f"/_subdomain_auth?token={token}&next=/",
            headers={"host": f"{_OTHER_AGENT_ID}.localhost:18421"},
        )
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


@pytest.mark.witnesses("authentication.token-expires")
def test_bridge_token_expires(tmp_path: Path) -> None:
    """A bridge token presented after its short validity window is refused, setting no cookie."""
    app, store = _make_goto_bridge_app(tmp_path)
    # Stamped well past the seconds-long validity window.
    expired_token = _make_expired_subdomain_auth_token(
        store.get_signing_key(), origin_coordinate=_TEST_AGENT_ID, age_seconds=3600
    )
    with TestClient(app, follow_redirects=False) as client:
        response = client.get(
            f"/_subdomain_auth?token={expired_token}&next=/",
            headers={"host": f"{_TEST_AGENT_ID}.localhost:18421"},
        )
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


@pytest.mark.witnesses("authentication.token-forged")
def test_bridge_token_forged_or_altered_is_refused(tmp_path: Path) -> None:
    """A token not minted by this proxy, or altered in transit, is refused on the agent origin with no cookie."""
    app, store = _make_goto_bridge_app(tmp_path)
    agent_origin = f"{_TEST_AGENT_ID}.localhost:18421"
    # Not minted by this proxy: signed under a foreign key.
    foreign_token = create_subdomain_auth_token(
        signing_key=CookieSigningKey("a-different-signing-key"), origin_coordinate=_TEST_AGENT_ID
    )
    # Altered in transit: a valid token with its signature bytes flipped.
    valid_token = create_subdomain_auth_token(signing_key=store.get_signing_key(), origin_coordinate=_TEST_AGENT_ID)
    altered_token = valid_token[:-3] + ("aaa" if valid_token[-3:] != "aaa" else "bbb")
    with TestClient(app, follow_redirects=False) as client:
        for bad_token in (foreign_token, altered_token):
            response = client.get(
                f"/_subdomain_auth?token={bad_token}&next=/",
                headers={"host": agent_origin},
            )
            assert response.status_code == 403, bad_token
            assert "set-cookie" not in response.headers, bad_token


@pytest.mark.witnesses("authentication.direct-navigation")
def test_direct_navigation_heals_a_missing_agent_session(tmp_path: Path) -> None:
    """A direct navigation to an agent page with no agent session self-heals to the requested page, no sign-in."""
    app, store = _make_goto_bridge_app(tmp_path)
    signing_key = store.get_signing_key()
    bare_session = create_session_cookie(signing_key)
    agent_origin = f"{_TEST_AGENT_ID}.localhost:18421"
    with TestClient(app, follow_redirects=False) as client:
        # Direct navigation to an agent page with no valid agent session there
        # is sent through that agent's goto bridge.
        navigation = client.get("/some/page", headers={"host": agent_origin, "accept": "text/html"})
        assert navigation.status_code == 302
        goto = urlsplit(navigation.headers["location"])
        assert goto.netloc == "localhost:18421"
        assert goto.path == f"/goto/{_TEST_AGENT_ID}/"
        # The bare session drives the bridge; the destination is preserved.
        hop1 = client.get(
            f"{goto.path}?{goto.query}",
            cookies={MNGR_FORWARD_SESSION_COOKIE_NAME: bare_session},
        )
        redemption = urlsplit(hop1.headers["location"])
        hop2 = client.get(f"/_subdomain_auth?{redemption.query}", headers={"host": redemption.netloc})
    # Ends up on the requested page, signed in, without ever being asked to sign in.
    assert hop2.status_code == 302
    assert hop2.headers["location"] == "/some/page"
    session_value = _session_cookie_from_set_cookie(hop2.headers["set-cookie"])
    assert verify_session_cookie(cookie_value=session_value, signing_key=signing_key) is True


@pytest.mark.witnesses("authentication.signed-out-agent")
def test_signed_out_visitor_to_agent_origin_ends_at_sign_in(tmp_path: Path) -> None:
    """A fully signed-out visitor to an agent origin is bridged to the bare origin's sign-in prompt."""
    app, _store = _make_goto_bridge_app(tmp_path)
    agent_origin = f"{_TEST_AGENT_ID}.localhost:18421"
    with TestClient(app, follow_redirects=False) as client:
        # No session of any kind: the agent-origin navigation is sent to the bridge.
        navigation = client.get("/", headers={"host": agent_origin, "accept": "text/html"})
        assert navigation.status_code == 302
        goto = urlsplit(navigation.headers["location"])
        assert goto.path == f"/goto/{_TEST_AGENT_ID}/"
        # The signed-out bridge redirects to the bare-origin home.
        hop1 = client.get(f"{goto.path}?{goto.query}")
        assert hop1.status_code == 302
        assert hop1.headers["location"] == "/"
        # The bare-origin home for a signed-out visitor is the sign-in prompt.
        home = client.get("/")
    assert home.status_code == 200
    assert "Sign in" in home.text


def _free_loopback_port() -> int:
    """A loopback port nothing is listening on (bound once, then released)."""
    with socket_module.socket(socket_module.AF_INET, socket_module.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize(
    "failure_mode, expected_status, expected_reason, expected_sent",
    [
        (None, 503, ProxyAnswerReason.NOT_ANSWERING, "no"),
        (_BackendFailureMode.RESET_BEFORE_HEADERS, 503, ProxyAnswerReason.NOT_ANSWERING, "yes"),
        (_BackendFailureMode.RESET_AFTER_HEADERS, 502, ProxyAnswerReason.CONNECTION_LOST, "yes"),
    ],
)
@pytest.mark.witnesses("forwarding.request-sent-mark")
def test_request_sent_mark_tells_a_refused_dial_from_a_dropped_request(
    tmp_path: Path,
    method: str,
    failure_mode: _BackendFailureMode | None,
    expected_status: int,
    expected_reason: ProxyAnswerReason,
    expected_sent: str,
) -> None:
    """Against a real socket: a dial nothing accepted never sent the request; a connection that
    took the request (a POST's body included) and then dropped, before or after answering, did."""
    preauth = "preauth-sent-mark-4471"
    headers = {"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "application/json"}
    content = b"do-it" if method == "POST" else None
    if failure_mode is None:
        app, _envelope_output = _make_loopback_backend_app(tmp_path, _free_loopback_port(), preauth)
        with TestClient(app, base_url=_agent_origin(port=18424), follow_redirects=False) as client:
            response = client.request(method, "/api/act", headers=headers, content=content)
    else:
        with _failing_backend(failure_mode) as port:
            app, _envelope_output = _make_loopback_backend_app(tmp_path, port, preauth)
            with TestClient(app, base_url=_agent_origin(port=18424), follow_redirects=False) as client:
                response = client.request(method, "/api/act", headers=headers, content=content)

    assert response.status_code == expected_status
    assert response.headers[PROXY_REASON_HEADER] == expected_reason.value
    assert response.headers[REQUEST_SENT_HEADER] == expected_sent


@pytest.mark.parametrize(
    "raised, expected_reason, expected_sent",
    [
        (httpx2.ConnectTimeout, ProxyAnswerReason.TIMED_OUT, "no"),
        (httpx2.PoolTimeout, ProxyAnswerReason.POOL_EXHAUSTED, "no"),
        (httpx2.ReadTimeout, ProxyAnswerReason.TIMED_OUT, "yes"),
        (httpx2.WriteTimeout, ProxyAnswerReason.TIMED_OUT, "yes"),
    ],
)
@pytest.mark.witnesses("forwarding.request-sent-mark", partial="the timeout variants of the mark")
def test_request_sent_mark_on_timeouts(
    tmp_path: Path, raised: type[Exception], expected_reason: ProxyAnswerReason, expected_sent: str
) -> None:
    """A dial or pool wait that timed out never sent the request; a read or write that timed out did."""
    preauth = "preauth-sent-timeout-5582"
    instance_key = _make_test_instance_key()
    app, _captured, _env_out, mock_client = _make_forward_app_with_capture(
        tmp_path, instance_key, preauth, raise_error=raised
    )
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/api/state",
            headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "application/json"},
        )

    assert response.status_code == 504
    assert response.headers[PROXY_REASON_HEADER] == expected_reason.value
    assert response.headers[REQUEST_SENT_HEADER] == expected_sent


def test_request_sent_mark_says_no_when_the_host_refused_the_backend_channel() -> None:
    """A channel the agent's host refused never carried the request, whatever exception reports it."""
    assert _was_request_sent(httpx2.RemoteProtocolError("closed"), lambda: True) is False
    assert _was_request_sent(httpx2.ReadError(""), lambda: True) is False
    assert _was_request_sent(httpx2.RemoteProtocolError("closed"), _never_refused) is True


@pytest.mark.parametrize(
    "origin_labels, is_discovery_reported, is_agent_known, is_stream_manager_attached, expected_reason",
    [
        ((), False, False, False, ProxyAnswerReason.DISCOVERY_PENDING),
        ((), True, False, False, ProxyAnswerReason.UNKNOWN_AGENT),
        (("notyet",), True, True, False, ProxyAnswerReason.NO_ROUTE),
        (("notyet",), True, True, True, ProxyAnswerReason.NO_ROUTE_EVENTS_STOPPED),
    ],
)
@pytest.mark.witnesses("forwarding.unavailable-reason")
@pytest.mark.witnesses("forwarding.request-sent-mark", partial="the no-route row only")
def test_unroutable_request_is_marked_with_why_and_as_never_sent(
    tmp_path: Path,
    origin_labels: tuple[str, ...],
    is_discovery_reported: bool,
    is_agent_known: bool,
    is_stream_manager_attached: bool,
    expected_reason: ProxyAnswerReason,
) -> None:
    """With no agent or no route to forward to, the 503 names which, and the request was never sent."""
    preauth = "preauth-unroutable-6693"
    app, _auth_store, resolver = _make_forward_app(
        tmp_path, preauth_cookie_value=preauth, is_stream_manager_attached=is_stream_manager_attached
    )
    if is_discovery_reported:
        resolver.set_discovery_complete(True)
    if is_agent_known:
        _register_default_service(resolver, "http://stub-default-service")
    with TestClient(app, base_url=_agent_origin(*origin_labels), follow_redirects=False) as client:
        html_response = client.get(
            "/", headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "text/html"}
        )
        plain_response = client.get(
            "/", headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "application/json"}
        )

    for response in (html_response, plain_response):
        assert response.status_code == 503
        assert response.headers[PROXY_REASON_HEADER] == expected_reason.value
        assert response.headers[REQUEST_SENT_HEADER] == "no"
    assert f'data-reason="{expected_reason.value}"' in html_response.text
    assert _is_waiting_page(html_response.text)


def test_backend_answer_carries_no_proxy_marks(tmp_path: Path) -> None:
    """A 503 the backend itself sent is forwarded as-is, without the proxy's marks."""
    preauth = "preauth-backend-503-7704"
    instance_key = _make_test_instance_key()
    app, _captured, _env_out, mock_client = _make_forward_app_with_capture(
        tmp_path, instance_key, preauth, backend_status=503
    )
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        app.state.http_client = mock_client
        response = client.get(
            "/", headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "text/html"}
        )

    assert response.status_code == 503
    assert response.text == "hi"
    assert PROXY_REASON_HEADER not in response.headers
    assert REQUEST_SENT_HEADER not in response.headers


def test_dropped_connection_page_offers_a_retry_and_keeps_the_proxy_text_in_details(tmp_path: Path) -> None:
    """A browser whose request broke off gets a page saying so, with the proxy's own text behind See details."""
    preauth = "preauth-dropped-page-8815"
    with _failing_backend(_BackendFailureMode.RESET_AFTER_HEADERS) as port:
        app, _envelope_output = _make_loopback_backend_app(tmp_path, port, preauth)
        with TestClient(app, base_url=_agent_origin(port=18424), follow_redirects=False) as client:
            response = client.get(
                "/", headers={"cookie": f"{MNGR_FORWARD_SESSION_COOKIE_NAME}={preauth}", "accept": "text/html"}
            )

    assert response.status_code == 502
    assert response.headers["content-type"].startswith("text/html")
    assert '"status": 502' in response.text
    assert "<summary>See details</summary><pre>Backend connection lost</pre>" in response.text


def test_spent_sign_in_link_gets_a_page_back_to_the_requested_path(tmp_path: Path) -> None:
    """A browser following a spent or forged sign-in link is offered the path it was going to."""
    app, _auth_store, _resolver = _make_forward_app(tmp_path)
    with TestClient(app, base_url=_agent_origin(), follow_redirects=False) as client:
        html_response = client.get(
            "/_subdomain_auth",
            params={"token": "not-a-real-token", "next": "/chat/1"},
            headers={"accept": "text/html"},
        )
        plain_response = client.get("/_subdomain_auth", params={"token": "not-a-real-token", "next": "/chat/1"})

    assert html_response.status_code == 403
    assert "This link has expired." in html_response.text
    assert 'href="/chat/1"' in html_response.text
    assert plain_response.status_code == 403
    assert plain_response.text == "Invalid or expired subdomain auth token"
