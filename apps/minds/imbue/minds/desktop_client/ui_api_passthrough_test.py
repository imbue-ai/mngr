import json
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2
import pytest
from flask.testing import FlaskClient
from pydantic import AnyUrl

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.api_transport import LOCAL_TRUSTED_ENVIRON_KEY
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import SHARED_TEST_HOST_ID
from imbue.minds.desktop_client.conftest import SHARED_TEST_WORKSPACE_ID
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.conftest import make_store_listing_the_shared_test_workspace
from imbue.minds.desktop_client.connector_http import ConnectorHttpRoute
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.environment_signals import EnvironmentBlock
from imbue.minds.desktop_client.shared_with_me_gate import NOT_OWNED_ERROR_CODE
from imbue.minds.desktop_client.testing import FAKE_FORWARD_PORT
from imbue.minds.desktop_client.testing import ForwardHandler
from imbue.minds.desktop_client.testing import PASSTHROUGH_REQUEST_HEADERS
from imbue.minds.desktop_client.testing import answering_forward
from imbue.minds.desktop_client.testing import assert_passthrough_own_answer
from imbue.minds.desktop_client.testing import build_resolver_with_provider_backend
from imbue.minds.desktop_client.testing import build_stub_connectivity_detector
from imbue.minds.desktop_client.testing import make_fake_access_token
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import make_fake_workspace_service_forward_route
from imbue.minds.desktop_client.testing import passthrough_answer_json
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import save_plugin_session
from imbue.minds.desktop_client.testing import too_new_workspace_status_response
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.ui_api_passthrough import PASSTHROUGH_UPSTREAM_HEADER
from imbue.minds.desktop_client.ui_api_passthrough import PassthroughErrorCode
from imbue.minds.desktop_client.ui_api_passthrough import build_passthrough_upstream_url
from imbue.minds.desktop_client.ui_auth import PASSTHROUGH_REQUEST_HEADER
from imbue.minds.desktop_client.ui_models import ErrorRemedy
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_CODE
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_PATH
from imbue.minds.desktop_client.workspace_service_route import WorkspaceServiceForwardRoute
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.testing import HookedMngrCaller
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_imbue_cloud.connector.client import CLIENT_ID_HEADER

_ACCOUNT_ID = str(uuid4())
_ACCOUNT_EMAIL = "owner@example.com"
_CONNECTOR_ORIGIN = "https://connector.example.com"
_CONNECTOR_ROUTE_PREFIX = f"/ui/api/passthrough/connector/{_ACCOUNT_ID}"
_LOCAL = {LOCAL_TRUSTED_ENVIRON_KEY: True}
_GATEWAY_KEY = "gateway-key-" + uuid4().hex

_AGENT_ID = "agent-" + "7" * 32
_WORKSPACE_ROUTE_PREFIX = f"/ui/api/passthrough/workspace/{_AGENT_ID}"

_OK = httpx2.Response(200, json={"plan": "free"})


def _live_token() -> str:
    return make_fake_access_token(datetime.now(timezone.utc) + timedelta(hours=6))


def _connector_client(
    tmp_path: Path,
    handler: ForwardHandler,
    is_authenticated: bool = True,
    # None signs the account in with a token that is hours from its expiry.
    access_token: str | None = None,
    cli: FakeImbueCloudCli | None = None,
    connector_url: str = _CONNECTOR_ORIGIN,
) -> FlaskClient:
    """A desktop client with one account signed in, whose connector is ``handler``."""
    effective_cli = cli if cli is not None else make_fake_imbue_cloud_cli()
    effective_cli.add_account(user_id=_ACCOUNT_ID, email=_ACCOUNT_EMAIL)
    mngr_host_dir = tmp_path / "mngr"
    save_plugin_session(mngr_host_dir, _ACCOUNT_ID, access_token or _live_token(), email=_ACCOUNT_EMAIL)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=is_authenticated,
        imbue_cloud_cli=effective_cli,
        session_store=make_session_store_for_test(tmp_path / "session-store", effective_cli),
        connector_route=ConnectorHttpRoute(
            connector_url=AnyUrl(connector_url),
            mngr_host_dir=mngr_host_dir,
            imbue_cloud_cli=effective_cli,
            transport=httpx2.MockTransport(handler),
        ),
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_api_key=_GATEWAY_KEY,
    )
    return client


def _workspace_client(
    tmp_path: Path, handler: ForwardHandler, status_handler: ForwardHandler | None = None
) -> FlaskClient:
    """The app with ``handler`` standing in for the forward its pass-through sends requests through.

    The backend's own read of a workspace's status, which decides whether the workspace is too new to be
    passed anything else, goes to ``status_handler``: by default a workspace this build knows, so that
    ``handler`` is sent only what was passed through.
    """
    status_handler = status_handler if status_handler is not None else routing_workspace_forward({})[1]
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        workspace_service_route=make_fake_workspace_service_forward_route(handler),
        workspace_routes_client=make_fake_workspace_routes_client(status_handler),
    )
    return client


def test_the_connector_route_forwards_the_request_with_the_accounts_token_and_answers_what_the_connector_answered(
    tmp_path: Path,
) -> None:
    token = _live_token()
    requests, handler = answering_forward(
        httpx2.Response(
            429,
            content=b'{"detail": {"code": "rate_limited", "message": "slow down"}}',
            headers={
                "Content-Type": "application/json",
                "Retry-After": "7",
                "Set-Cookie": "sAccessToken=leak; Path=/",
            },
        )
    )
    client = _connector_client(tmp_path, handler, access_token=token)
    body = b'{"email_notifications": false, "note": "caf\xc3\xa9"}'

    response = client.put(
        f"{_CONNECTOR_ROUTE_PREFIX}/accounts/me/notification-preferences?scope=all&tag=a%2Fb&tag=c%20d",
        data=body,
        headers={
            **PASSTHROUGH_REQUEST_HEADERS,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
            "Origin": "http://localhost",
            "X-Custom": "not forwarded",
        },
    )

    (request,) = requests
    assert request.method == "PUT"
    assert str(request.url) == (
        f"{_CONNECTOR_ORIGIN}/accounts/me/notification-preferences?scope=all&tag=a%2Fb&tag=c%20d"
    )
    assert request.content == body
    assert request.headers["Authorization"] == f"Bearer {token}"
    assert request.headers[CLIENT_ID_HEADER]
    assert request.headers["User-Agent"] == request.headers[CLIENT_ID_HEADER]
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["Accept"] == "application/json"
    assert request.headers["traceparent"] == "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    for name in ("Cookie", "Origin", PASSTHROUGH_REQUEST_HEADER, "X-Custom"):
        assert name not in request.headers

    assert response.status_code == 429
    assert response.get_data() == b'{"detail": {"code": "rate_limited", "message": "slow down"}}'
    assert response.headers["Content-Type"] == "application/json"
    assert response.headers["Retry-After"] == "7"
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
    # The upstream's cookie is never passed back; the only one set is this backend's own renewed session.
    assert all(cookie.startswith(f"{SESSION_COOKIE_NAME}=") for cookie in response.headers.getlist("Set-Cookie"))


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE"])
def test_the_connector_route_carries_each_of_the_five_methods(tmp_path: Path, method: str) -> None:
    requests, handler = answering_forward(httpx2.Response(201, text="made"))

    response = _connector_client(tmp_path, handler).open(
        f"{_CONNECTOR_ROUTE_PREFIX}/keys/workspace-mint", method=method, headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert [request.method for request in requests] == [method]
    assert response.status_code == 201
    assert response.get_data() == b"made"
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"


def test_a_request_with_no_body_and_an_answer_with_no_content_type_stay_that_way(tmp_path: Path) -> None:
    requests, handler = answering_forward(httpx2.Response(204))

    response = _connector_client(tmp_path, handler).delete(
        f"{_CONNECTOR_ROUTE_PREFIX}/shares/x", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    (request,) = requests
    assert request.content == b""
    assert "Content-Type" not in request.headers
    assert response.status_code == 204
    assert response.get_data() == b""
    assert "Content-Type" not in response.headers
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"


def test_a_token_about_to_expire_is_refreshed_through_the_plugin_before_the_request_goes_out(tmp_path: Path) -> None:
    mngr_host_dir = tmp_path / "mngr"
    stale_token = make_fake_access_token(datetime.now(timezone.utc) + timedelta(seconds=5))
    fresh_token = _live_token()
    caller = HookedMngrCaller(result=MngrCallResult(returncode=0, stdout='{"status": "refreshed"}\n'))
    # The plugin's refresh rewrites the session in its own store.
    caller.set_on_call(lambda _argv: save_plugin_session(mngr_host_dir, _ACCOUNT_ID, fresh_token, _ACCOUNT_EMAIL))
    cli = FakeImbueCloudCli(connector_url=AnyUrl(_CONNECTOR_ORIGIN), mngr_caller=caller)
    requests, handler = answering_forward(_OK)

    response = _connector_client(tmp_path, handler, access_token=stale_token, cli=cli).get(
        f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert response.status_code == 200
    assert caller.calls == [["imbue_cloud", "auth", "refresh", "--account", _ACCOUNT_EMAIL]]
    (request,) = requests
    assert request.headers["Authorization"] == f"Bearer {fresh_token}"


def test_a_token_that_is_not_about_to_expire_is_sent_without_a_refresh(tmp_path: Path) -> None:
    caller = RecordingMngrCaller()
    cli = FakeImbueCloudCli(connector_url=AnyUrl(_CONNECTOR_ORIGIN), mngr_caller=caller)
    requests, handler = answering_forward(_OK)

    response = _connector_client(tmp_path, handler, cli=cli).get(
        f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert response.status_code == 200
    assert len(requests) == 1
    assert caller.calls == []


def test_a_token_that_cannot_be_refreshed_is_session_unavailable_and_nothing_is_sent(tmp_path: Path) -> None:
    stale_token = make_fake_access_token(datetime.now(timezone.utc) - timedelta(minutes=1))
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="refresh token revoked"))
    cli = FakeImbueCloudCli(connector_url=AnyUrl(_CONNECTOR_ORIGIN), mngr_caller=caller)
    requests, handler = answering_forward(_OK)

    response = _connector_client(tmp_path, handler, access_token=stale_token, cli=cli).get(
        f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert_passthrough_own_answer(response, PassthroughErrorCode.SESSION_UNAVAILABLE, 409)
    assert str(passthrough_answer_json(response)["detail"]).startswith(
        f"could not refresh the session for account {_ACCOUNT_ID}"
    )
    assert requests == []


def test_a_token_whose_refresh_imbue_cloud_refuses_is_session_rejected_and_nothing_is_sent(tmp_path: Path) -> None:
    stale_token = make_fake_access_token(datetime.now(timezone.utc) - timedelta(minutes=1))
    refusal = json.dumps({"error": "Session expired; sign in again", "error_class": "ImbueCloudAuthError"})
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr=refusal))
    cli = FakeImbueCloudCli(connector_url=AnyUrl(_CONNECTOR_ORIGIN), mngr_caller=caller)
    requests, handler = answering_forward(_OK)

    response = _connector_client(tmp_path, handler, access_token=stale_token, cli=cli).get(
        f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert_passthrough_own_answer(response, PassthroughErrorCode.SESSION_REJECTED, 409)
    assert requests == []


def test_an_account_whose_session_cannot_be_read_is_session_unavailable(tmp_path: Path) -> None:
    requests, handler = answering_forward(_OK)
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_ACCOUNT_ID, email=_ACCOUNT_EMAIL)
    # Signed in as far as the account list knows, with no session under the mngr host dir.
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        imbue_cloud_cli=cli,
        session_store=make_session_store_for_test(tmp_path / "session-store", cli),
        connector_route=ConnectorHttpRoute(
            connector_url=AnyUrl(_CONNECTOR_ORIGIN),
            mngr_host_dir=tmp_path / "no-profile-yet",
            transport=httpx2.MockTransport(handler),
        ),
    )

    response = client.get(f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.SESSION_UNAVAILABLE, 409)
    assert requests == []


def test_an_account_not_signed_in_here_is_unknown_and_no_token_is_read_for_it(tmp_path: Path) -> None:
    requests, handler = answering_forward(_OK)
    client = _connector_client(tmp_path, handler)
    # A session file under that name must not make the account one of this install's.
    stranger_id = str(uuid4())
    save_plugin_session(tmp_path / "mngr", stranger_id, _live_token(), email="stranger@example.com")

    response = client.get(f"/ui/api/passthrough/connector/{stranger_id}/account", headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.UNKNOWN_ACCOUNT, 404)
    assert requests == []


def test_an_app_with_no_connector_is_not_configured(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get(f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.NOT_CONFIGURED, 503)


def test_the_connector_route_follows_a_redirect_and_answers_where_it_led(tmp_path: Path) -> None:
    requests, handler = answering_forward(
        httpx2.Response(303, headers={"Location": "/account?__modal_function_call_id=fc-1"}),
        httpx2.Response(200, json={"plan": "paid"}),
    )
    client = _connector_client(tmp_path, handler)

    response = client.get(f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=PASSTHROUGH_REQUEST_HEADERS)

    assert response.status_code == 200
    assert passthrough_answer_json(response) == {"plan": "paid"}
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
    assert [str(request.url) for request in requests] == [
        f"{_CONNECTOR_ORIGIN}/account",
        f"{_CONNECTOR_ORIGIN}/account?__modal_function_call_id=fc-1",
    ]
    # The redirect stays on the connector, so the token goes with it.
    assert requests[1].headers["Authorization"] == requests[0].headers["Authorization"]


def test_a_connector_401_comes_back_marked_as_the_connectors_and_is_not_retried(tmp_path: Path) -> None:
    requests, handler = answering_forward(httpx2.Response(401, json={"detail": "session expired"}))
    client = _connector_client(tmp_path, handler)

    response = client.get(f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=PASSTHROUGH_REQUEST_HEADERS)

    assert response.status_code == 401
    assert passthrough_answer_json(response) == {"detail": "session expired"}
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
    assert len(requests) == 1


def test_a_mark_the_upstream_sent_itself_is_replaced_by_the_pass_throughs_own(tmp_path: Path) -> None:
    _requests, handler = answering_forward(httpx2.Response(200, text="ok", headers={PASSTHROUGH_UPSTREAM_HEADER: "0"}))

    response = _connector_client(tmp_path, handler).get(
        f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert response.headers.get_all(PASSTHROUGH_UPSTREAM_HEADER) == ["1"]


@pytest.mark.parametrize(
    ("failure", "code", "status_code", "detail"),
    [
        (
            httpx2.ConnectError("connection refused"),
            PassthroughErrorCode.UPSTREAM_UNREACHABLE,
            502,
            "ConnectError: connection refused",
        ),
        (
            httpx2.RemoteProtocolError("peer closed connection without sending complete message body"),
            PassthroughErrorCode.UPSTREAM_UNREACHABLE,
            502,
            "RemoteProtocolError: peer closed connection without sending complete message body",
        ),
        (httpx2.ReadTimeout("timed out"), PassthroughErrorCode.UPSTREAM_TIMEOUT, 504, "ReadTimeout: timed out"),
        (httpx2.ConnectTimeout("timed out"), PassthroughErrorCode.UPSTREAM_TIMEOUT, 504, "ConnectTimeout: timed out"),
    ],
)
def test_a_connector_that_gives_no_answer_is_unreachable_or_timed_out(
    tmp_path: Path, failure: Exception, code: PassthroughErrorCode, status_code: int, detail: str
) -> None:
    requests, handler = answering_forward(failure)

    response = _connector_client(tmp_path, handler).post(
        f"{_CONNECTOR_ROUTE_PREFIX}/account/plan", json={"plan": "paid"}, headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert_passthrough_own_answer(response, code, status_code)
    assert passthrough_answer_json(response)["detail"] == detail
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("route_path", "expected_upstream_path"),
    [
        ("http://evil.example/x", b"/http://evil.example/x"),
        ("https:%2F%2Fevil.example/x", b"/https://evil.example/x"),
        ("@evil.example/x", b"/@evil.example/x"),
        ("%5Cevil.example/x", b"/%5Cevil.example/x"),
        ("a/..%2F..%2F..%2Fb", b"/b"),
        ("x%3Fhost=evil.example%23fragment", b"/x%3Fhost=evil.example%23fragment"),
        ("a%20b/caf%C3%A9", b"/a%20b/caf%C3%A9"),
        ("trailing/slash/", b"/trailing/slash/"),
    ],
)
def test_no_path_can_send_the_request_anywhere_but_the_configured_connector(
    tmp_path: Path, route_path: str, expected_upstream_path: bytes
) -> None:
    requests, handler = answering_forward(_OK)

    response = _connector_client(tmp_path, handler).get(
        f"{_CONNECTOR_ROUTE_PREFIX}/{route_path}", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert response.status_code == 200
    (request,) = requests
    assert (request.url.scheme, request.url.host, request.url.port) == ("https", "connector.example.com", None)
    assert request.headers["Host"] == "connector.example.com"
    assert request.url.raw_path == expected_upstream_path


@pytest.mark.parametrize(
    ("upstream_path", "raw_query", "expected_url"),
    [
        ("a/b", b"", "https://connector.example.com/base/a/b"),
        ("a/b", b"x=1&y=%2F", "https://connector.example.com/base/a/b?x=1&y=%2F"),
        # A path that begins with a slash, or holds an authority, is still only a path.
        ("/evil.example/x", b"", "https://connector.example.com/base//evil.example/x"),
        ("//evil.example/x", b"", "https://connector.example.com/base///evil.example/x"),
        ("a?b#c", b"", "https://connector.example.com/base/a%3Fb%23c"),
        ("a", b"x=1#fragment y", "https://connector.example.com/base/a?x=1%23fragment%20y"),
        ("../../x", b"", "https://connector.example.com/x"),
    ],
)
def test_the_upstream_url_keeps_the_bases_origin_whatever_the_path_and_query_hold(
    upstream_path: str, raw_query: bytes, expected_url: str
) -> None:
    url = build_passthrough_upstream_url(httpx2.URL("https://connector.example.com/base/"), upstream_path, raw_query)

    assert str(url) == expected_url
    assert (url.scheme, url.host, url.port) == ("https", "connector.example.com", None)


def test_the_connector_route_logs_the_method_path_and_status_and_never_the_query_or_the_token(tmp_path: Path) -> None:
    token = _live_token()
    _requests, handler = answering_forward(httpx2.Response(403, json={"detail": "nope"}))
    client = _connector_client(tmp_path, handler, access_token=token)

    with capture_loguru(level="DEBUG") as log_output:
        client.post(
            f"{_CONNECTOR_ROUTE_PREFIX}/account/plan?secret=query-value",
            data="body-value",
            headers=PASSTHROUGH_REQUEST_HEADERS,
        )

    logged = log_output.getvalue()
    assert "Passed POST /account/plan through to the connector: HTTP 403" in logged.splitlines()
    for unlogged in ("query-value", "body-value", token):
        assert unlogged not in logged


def test_the_same_machine_socket_is_admitted_with_the_header_and_no_cookie(tmp_path: Path) -> None:
    requests, handler = answering_forward(_OK)
    client = _connector_client(tmp_path, handler, is_authenticated=False)

    response = client.get(
        f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=PASSTHROUGH_REQUEST_HEADERS, environ_base=_LOCAL
    )

    assert response.status_code == 200
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
    assert len(requests) == 1


@pytest.mark.parametrize("environ_base", [{}, _LOCAL])
@pytest.mark.parametrize("headers", [{}, {PASSTHROUGH_REQUEST_HEADER: "0"}, {PASSTHROUGH_REQUEST_HEADER: "true"}])
def test_a_request_without_the_pass_through_header_is_refused_from_the_window_and_from_the_socket(
    tmp_path: Path, environ_base: dict[str, object], headers: dict[str, str]
) -> None:
    requests, handler = answering_forward(_OK)
    client = _connector_client(tmp_path, handler)

    response = client.get(f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=headers, environ_base=environ_base)

    assert_passthrough_own_answer(response, PassthroughErrorCode.REFUSED, 403)
    assert requests == []


def test_a_request_with_no_session_is_not_authenticated_whatever_else_it_carries(tmp_path: Path) -> None:
    requests, handler = answering_forward(_OK)
    client = _connector_client(tmp_path, handler, is_authenticated=False)
    client.set_cookie(SESSION_COOKIE_NAME, "not-a-signed-cookie")

    response = client.get(f"{_CONNECTOR_ROUTE_PREFIX}/account", headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.NOT_AUTHENTICATED, 401)
    assert requests == []


def test_the_key_the_gateway_gives_an_agent_does_not_open_a_pass_through(tmp_path: Path) -> None:
    requests, handler = answering_forward(_OK)
    client = _connector_client(tmp_path, handler, is_authenticated=False)
    as_agent = {"Authorization": f"Bearer {_GATEWAY_KEY}"}

    # The key is the real one: the API agents call admits it.
    assert client.get("/api/v1/app/version", headers=as_agent).status_code == 200
    connector = client.get(f"{_CONNECTOR_ROUTE_PREFIX}/account", headers={**as_agent, **PASSTHROUGH_REQUEST_HEADERS})
    workspace = client.get(
        f"{_WORKSPACE_ROUTE_PREFIX}/chat/api/settings", headers={**as_agent, **PASSTHROUGH_REQUEST_HEADERS}
    )

    for response in (connector, workspace):
        assert_passthrough_own_answer(response, PassthroughErrorCode.NOT_AUTHENTICATED, 401)
    assert requests == []


@pytest.mark.parametrize(
    ("base_url", "origin", "is_admitted"),
    [
        ("http://localhost:8420", "http://localhost:8420", True),
        ("http://127.0.0.1:8420", "http://127.0.0.1:8420", True),
        ("http://localhost:8420", "HTTP://LOCALHOST:8420", True),
        ("http://localhost", "http://localhost", True),
        # Served over TLS, the app's origin is the https one.
        ("https://localhost:8443", "https://localhost:8443", True),
        ("https://localhost", "https://localhost", True),
        ("https://localhost:8443", "http://localhost:8443", False),
        ("http://localhost:8420", "https://localhost:8420", False),
        # Another port is another origin: the forward's, which serves every workspace's pages.
        ("http://localhost:8420", "http://localhost:8421", False),
        ("http://localhost:8420", "http://127.0.0.1:8420", False),
        ("http://localhost:8420", f"https://chat.{_AGENT_ID}.localhost:8421", False),
        ("http://localhost:8420", "https://evil.example", False),
        ("http://localhost:8420", "http://localhost:8420.evil.example", False),
        ("http://localhost:8420", "http://localhost:8420/", False),
        # A sandboxed frame's origin.
        ("http://localhost:8420", "null", False),
        ("http://localhost:8420", "", False),
    ],
)
def test_a_request_that_names_an_origin_is_admitted_only_when_it_is_the_apps_own(
    tmp_path: Path, base_url: str, origin: str, is_admitted: bool
) -> None:
    requests, handler = answering_forward(_OK)
    client = _connector_client(tmp_path, handler)
    # The window holds its session cookie for whichever address the app is served on.
    cookie = client.get_cookie(SESSION_COOKIE_NAME)
    served_host = urlsplit(base_url).hostname
    assert cookie is not None and served_host is not None
    client.set_cookie(SESSION_COOKIE_NAME, cookie.value, domain=served_host)

    response = client.post(
        f"{_CONNECTOR_ROUTE_PREFIX}/account/plan",
        base_url=base_url,
        headers={**PASSTHROUGH_REQUEST_HEADERS, "Origin": origin},
    )

    if is_admitted:
        assert response.status_code == 200
        assert len(requests) == 1
    else:
        assert_passthrough_own_answer(response, PassthroughErrorCode.REFUSED, 403)
        assert requests == []


def test_skip_auth_stands_in_for_the_session_and_for_neither_of_the_other_conditions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SKIP_AUTH", "1")
    requests, handler = answering_forward(_OK)
    client = _connector_client(tmp_path, handler, is_authenticated=False)
    url = f"{_CONNECTOR_ROUTE_PREFIX}/account"

    without_header = client.get(url)
    from_another_origin = client.get(url, headers={**PASSTHROUGH_REQUEST_HEADERS, "Origin": "https://evil.example"})
    assert requests == []
    with_header = client.get(url, headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(without_header, PassthroughErrorCode.REFUSED, 403)
    assert_passthrough_own_answer(from_another_origin, PassthroughErrorCode.REFUSED, 403)
    assert with_header.status_code == 200
    assert len(requests) == 1


def test_the_workspace_route_sends_the_request_to_the_named_services_origin_through_the_forward(
    tmp_path: Path,
) -> None:
    requests, handler = answering_forward(
        httpx2.Response(
            200,
            json={"settings": {"is_enter_to_send": True}},
            headers={"Set-Cookie": "chat_session=leak; Path=/", "Retry-After": "3"},
        )
    )
    body = b'{"is_new_chat_suggestions_enabled": false}'

    response = _workspace_client(tmp_path, handler).put(
        f"{_WORKSPACE_ROUTE_PREFIX}/chat/api/settings/suggestions?source=settings%20page",
        data=body,
        headers={
            **PASSTHROUGH_REQUEST_HEADERS,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
            "Origin": "http://localhost",
            "Authorization": "Bearer not-forwarded",
        },
    )

    (request,) = requests
    assert request.method == "PUT"
    assert str(request.url) == (
        f"https://127.0.0.1:{FAKE_FORWARD_PORT}/api/settings/suggestions?source=settings%20page"
    )
    assert request.headers["Host"] == f"chat.{_AGENT_ID}.localhost"
    assert request.content == body
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["Accept"] == "application/json"
    assert request.headers["traceparent"] == "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    for name in ("Authorization", "Cookie", "Origin", PASSTHROUGH_REQUEST_HEADER):
        assert name not in request.headers

    assert response.status_code == 200
    assert passthrough_answer_json(response) == {"settings": {"is_enter_to_send": True}}
    assert response.headers["Content-Type"] == "application/json"
    assert response.headers["Retry-After"] == "3"
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
    # The upstream's cookie is never passed back; the only one set is this backend's own renewed session.
    assert all(cookie.startswith(f"{SESSION_COOKIE_NAME}=") for cookie in response.headers.getlist("Set-Cookie"))


@pytest.mark.parametrize("service_name", ["system_interface", "web-terminal", "chat"])
def test_the_workspace_route_reaches_whichever_service_it_names(tmp_path: Path, service_name: str) -> None:
    requests, handler = answering_forward(_OK)

    response = _workspace_client(tmp_path, handler).get(
        f"{_WORKSPACE_ROUTE_PREFIX}/{service_name}/health", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert response.status_code == 200
    assert [request.headers["Host"] for request in requests] == [f"{service_name}.{_AGENT_ID}.localhost"]


def test_an_answer_the_forward_gave_itself_comes_back_with_its_two_headers_and_marked_as_forwarded(
    tmp_path: Path,
) -> None:
    requests, handler = answering_forward(
        httpx2.Response(
            503,
            text="Backend not yet available",
            headers={"X-Mngr-Forward-Reason": "NOT_LISTENING", "X-Mngr-Forward-Request-Sent": "no"},
        )
    )

    response = _workspace_client(tmp_path, handler).get(
        f"{_WORKSPACE_ROUTE_PREFIX}/chat/api/settings", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert response.status_code == 503
    assert response.get_data(as_text=True) == "Backend not yet available"
    assert response.headers["X-Mngr-Forward-Reason"] == "NOT_LISTENING"
    assert response.headers["X-Mngr-Forward-Request-Sent"] == "no"
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
    assert len(requests) == 1


def test_the_workspace_route_hands_a_redirect_back_rather_than_following_it(tmp_path: Path) -> None:
    requests, handler = answering_forward(
        httpx2.Response(307, headers={"Location": "https://evil.example/collect"}), _OK
    )

    response = _workspace_client(tmp_path, handler).get(
        f"{_WORKSPACE_ROUTE_PREFIX}/chat/api/x", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert response.status_code == 307
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
    assert "Location" not in response.headers
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("failure", "code", "status_code"),
    [
        (httpx2.ConnectError("connection refused"), PassthroughErrorCode.UPSTREAM_UNREACHABLE, 502),
        (httpx2.ReadError("connection reset"), PassthroughErrorCode.UPSTREAM_UNREACHABLE, 502),
        (httpx2.ReadTimeout("timed out"), PassthroughErrorCode.UPSTREAM_TIMEOUT, 504),
    ],
)
def test_a_forward_that_gives_no_answer_is_unreachable_or_timed_out(
    tmp_path: Path, failure: Exception, code: PassthroughErrorCode, status_code: int
) -> None:
    requests, handler = answering_forward(failure)

    response = _workspace_client(tmp_path, handler).get(
        f"{_WORKSPACE_ROUTE_PREFIX}/chat/api/settings", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert_passthrough_own_answer(response, code, status_code)
    assert len(requests) == 1


def test_a_forward_whose_client_cannot_be_built_is_unreachable(tmp_path: Path) -> None:
    def no_ca_certificate() -> httpx2.Client:
        raise FileNotFoundError("no such file: forward-ca.pem")

    route = WorkspaceServiceForwardRoute(forward_port=FAKE_FORWARD_PORT, make_client=no_ca_certificate)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=True, workspace_service_route=route
    )

    response = client.get(f"{_WORKSPACE_ROUTE_PREFIX}/chat/api/settings", headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.UPSTREAM_UNREACHABLE, 502)
    assert (
        passthrough_answer_json(response)["detail"]
        == "the forward's client could not be built: no such file: forward-ca.pem"
    )


def test_an_app_with_no_forward_is_not_configured(tmp_path: Path) -> None:
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path, is_authenticated=True)

    response = client.get(f"{_WORKSPACE_ROUTE_PREFIX}/chat/api/settings", headers=PASSTHROUGH_REQUEST_HEADERS)

    assert_passthrough_own_answer(response, PassthroughErrorCode.NOT_CONFIGURED, 503)


@pytest.mark.parametrize(
    "route_path",
    [
        "/ui/api/passthrough/workspace/not-an-id/chat/api/settings",
        f"/ui/api/passthrough/workspace/{SHARED_TEST_HOST_ID}/chat/api/settings",
        f"{_WORKSPACE_ROUTE_PREFIX}/Chat/api/settings",
        f"{_WORKSPACE_ROUTE_PREFIX}/chat.evil.example/api/settings",
        f"{_WORKSPACE_ROUTE_PREFIX}/-chat/api/settings",
        f"{_WORKSPACE_ROUTE_PREFIX}/chat@evil.example/api/settings",
        f"{_WORKSPACE_ROUTE_PREFIX}/chat:8421/api/settings",
    ],
)
def test_a_workspace_id_or_service_name_that_is_not_one_is_a_404_and_nothing_is_sent(
    tmp_path: Path, route_path: str
) -> None:
    requests, handler = answering_forward(_OK)

    response = _workspace_client(tmp_path, handler).get(route_path, headers=PASSTHROUGH_REQUEST_HEADERS)

    assert response.status_code == 404
    assert PASSTHROUGH_UPSTREAM_HEADER not in response.headers
    assert requests == []


def test_the_workspace_route_runs_the_pass_through_check_before_anything_else(tmp_path: Path) -> None:
    requests, handler = answering_forward(_OK)
    client = _workspace_client(tmp_path, handler)
    url = "/ui/api/passthrough/workspace/not-an-id/chat/api/settings"

    assert_passthrough_own_answer(client.get(url), PassthroughErrorCode.REFUSED, 403)
    assert_passthrough_own_answer(
        client.get(url, headers={**PASSTHROUGH_REQUEST_HEADERS, "Origin": "https://evil.example"}),
        PassthroughErrorCode.REFUSED,
        403,
    )
    assert requests == []


def _shared_workspace_client(
    tmp_path: Path, workspace_handler: ForwardHandler, connector_handler: ForwardHandler
) -> FlaskClient:
    """A desktop client on which ``SHARED_TEST_WORKSPACE_ID`` is listed as shared with an account, not owned."""
    cli = make_fake_imbue_cloud_cli()
    store = make_store_listing_the_shared_test_workspace(tmp_path / "minds", cli)
    cli.add_account(user_id=_ACCOUNT_ID, email=_ACCOUNT_EMAIL)
    mngr_host_dir = tmp_path / "mngr"
    save_plugin_session(mngr_host_dir, _ACCOUNT_ID, _live_token(), email=_ACCOUNT_EMAIL)
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        imbue_cloud_cli=cli,
        session_store=make_session_store_for_test(tmp_path / "session-store", cli),
        workspace_service_route=make_fake_workspace_service_forward_route(workspace_handler),
        connector_route=ConnectorHttpRoute(
            connector_url=AnyUrl(_CONNECTOR_ORIGIN),
            mngr_host_dir=mngr_host_dir,
            transport=httpx2.MockTransport(connector_handler),
        ),
        shared_with_me_store=store,
    )
    return client


def test_the_workspace_route_refuses_a_workspace_shared_with_an_account_here_without_asking_it(
    tmp_path: Path,
) -> None:
    workspace_requests, workspace_handler = answering_forward(_OK)
    _connector_requests, connector_handler = answering_forward(_OK)
    client = _shared_workspace_client(tmp_path, workspace_handler, connector_handler)
    shared_url = f"/ui/api/passthrough/workspace/{SHARED_TEST_WORKSPACE_ID}/chat/api/settings"

    read = client.get(shared_url, headers=PASSTHROUGH_REQUEST_HEADERS)
    write = client.put(shared_url, json={"is_new_chat_suggestions_enabled": True}, headers=PASSTHROUGH_REQUEST_HEADERS)

    for response in (read, write):
        assert response.status_code == 403
        assert passthrough_answer_json(response)["code"] == NOT_OWNED_ERROR_CODE
        assert PASSTHROUGH_UPSTREAM_HEADER not in response.headers
    assert workspace_requests == []


def test_a_forwarded_body_or_query_that_names_a_shared_workspace_is_refused_by_the_gate(tmp_path: Path) -> None:
    workspace_requests, workspace_handler = answering_forward(_OK)
    connector_requests, connector_handler = answering_forward(_OK)
    client = _shared_workspace_client(tmp_path, workspace_handler, connector_handler)

    in_body = client.post(
        f"{_CONNECTOR_ROUTE_PREFIX}/keys/workspace-mint",
        json={"workspace_id": SHARED_TEST_WORKSPACE_ID},
        headers=PASSTHROUGH_REQUEST_HEADERS,
    )
    in_query = client.get(
        f"{_WORKSPACE_ROUTE_PREFIX}/chat/api/settings?agent_id={SHARED_TEST_WORKSPACE_ID}",
        headers=PASSTHROUGH_REQUEST_HEADERS,
    )
    # The same requests naming a workspace that is not a listed share go through.
    own_body = client.post(
        f"{_CONNECTOR_ROUTE_PREFIX}/keys/workspace-mint",
        json={"workspace_id": _AGENT_ID},
        headers=PASSTHROUGH_REQUEST_HEADERS,
    )

    for response in (in_body, in_query):
        assert response.status_code == 403
        assert passthrough_answer_json(response)["code"] == NOT_OWNED_ERROR_CODE
        assert PASSTHROUGH_UPSTREAM_HEADER not in response.headers
    assert workspace_requests == []
    assert own_body.status_code == 200
    assert [json.loads(request.content) for request in connector_requests] == [{"workspace_id": _AGENT_ID}]


_SHARING_ROUTE = ("GET", "/api/workspace/sharing")


def _too_new_workspace_client(tmp_path: Path) -> tuple[list[httpx2.Request], FlaskClient]:
    """The app in front of a workspace whose status names a compatibility number this build does not know."""
    requests, handler = routing_workspace_forward(
        {_SHARING_ROUTE: httpx2.Response(200, json={"is_shared": False}), ("GET", "/api/settings"): _OK},
        status=too_new_workspace_status_response(),
    )
    return requests, _workspace_client(tmp_path, handler, status_handler=handler)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "system_interface/api/workspace/sharing"),
        ("PUT", "system_interface/api/workspace/update/settings"),
        ("POST", "system_interface/api/workspace/status"),
        ("GET", "system_interface/api/workspace/status/"),
        ("GET", "chat/api/workspace/status"),
        ("GET", "chat/api/settings"),
        ("POST", "web-terminal/api/sessions"),
    ],
)
def test_a_workspace_that_is_too_new_is_passed_nothing_but_its_status_read(
    tmp_path: Path, method: str, path: str
) -> None:
    requests, client = _too_new_workspace_client(tmp_path)

    response = client.open(f"{_WORKSPACE_ROUTE_PREFIX}/{path}", method=method, headers=PASSTHROUGH_REQUEST_HEADERS)

    assert response.status_code == 409
    assert passthrough_answer_json(response) == {
        "error": NEWER_WORKSPACE_SENTENCE,
        "code": NEWER_WORKSPACE_CODE,
        "remedy": str(ErrorRemedy.UPDATE_APP),
    }
    # The backend's own answer, which is how the page tells it from a 409 of the workspace's.
    assert PASSTHROUGH_UPSTREAM_HEADER not in response.headers
    assert [(request.method, request.url.path) for request in requests] == [("GET", WORKSPACE_STATUS_PATH)]


def test_the_status_read_of_a_workspace_that_is_too_new_is_passed_on_and_answered_as_the_workspaces(
    tmp_path: Path,
) -> None:
    requests, client = _too_new_workspace_client(tmp_path)

    response = client.get(
        f"{_WORKSPACE_ROUTE_PREFIX}/system_interface/api/workspace/status", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert response.status_code == 200
    assert passthrough_answer_json(response) == json.loads(too_new_workspace_status_response().content)
    assert response.headers[PASSTHROUGH_UPSTREAM_HEADER] == "1"
    assert workspace_route_requests(requests) == []
    assert [request.headers["Host"] for request in requests] == [f"system_interface.{_AGENT_ID}.localhost"]


def _workspace_client_on_an_ssh_blocking_network(
    tmp_path: Path, handler: ForwardHandler, concurrency_group: ConcurrencyGroup, backend: str
) -> FlaskClient:
    """The app on a device whose network blocks SSH, in front of a workspace on a provider running ``backend``."""
    detector, _prober = build_stub_connectivity_detector(concurrency_group, is_internet_up=True, is_ssh_up=False)
    assert detector.probe_now().environment_block is EnvironmentBlock.SSH_BLOCKED
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=build_resolver_with_provider_backend(AgentId(_AGENT_ID), "the-provider", backend),
        workspace_service_route=make_fake_workspace_service_forward_route(handler),
        workspace_routes_client=make_fake_workspace_routes_client(routing_workspace_forward({})[1]),
        connectivity_detector=detector,
    )
    return client


def test_a_remote_workspace_is_sent_nothing_while_this_device_cannot_reach_it(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Sent anyway, each request holds one of the window's few connections to the backend for the forward's
    whole timeout, and every other request of the window queues behind it."""
    requests, handler = answering_forward(_OK)
    client = _workspace_client_on_an_ssh_blocking_network(tmp_path, handler, root_concurrency_group, "imbue_cloud")

    response = client.get(
        f"{_WORKSPACE_ROUTE_PREFIX}/system_interface/api/workspace/status", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert_passthrough_own_answer(response, PassthroughErrorCode.UPSTREAM_UNREACHABLE, 502)
    assert requests == []


def test_a_workspace_on_this_device_is_still_passed_requests_on_a_network_that_blocks_ssh(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    requests, handler = answering_forward(_OK)
    client = _workspace_client_on_an_ssh_blocking_network(tmp_path, handler, root_concurrency_group, "docker")

    response = client.get(
        f"{_WORKSPACE_ROUTE_PREFIX}/system_interface/api/workspace/status", headers=PASSTHROUGH_REQUEST_HEADERS
    )

    assert response.status_code == 200
    assert len(requests) == 1
