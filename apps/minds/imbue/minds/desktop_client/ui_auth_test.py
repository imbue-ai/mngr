from pathlib import Path

import pytest
from flask import Flask

from imbue.minds.desktop_client.api_transport import LOCAL_TRUSTED_ENVIRON_KEY
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.cookie_manager import create_session_cookie
from imbue.minds.desktop_client.ui_auth import PASSTHROUGH_REQUEST_HEADER
from imbue.minds.desktop_client.ui_auth import PassthroughAdmission
from imbue.minds.desktop_client.ui_auth import check_passthrough_request

_PASSTHROUGH = {PASSTHROUGH_REQUEST_HEADER: "1"}
_GATEWAY_KEY = "gateway-key"


def _app_and_session_cookie(tmp_path: Path) -> tuple[Flask, dict[str, str]]:
    """An app, and the ``Cookie`` header a window signed in to it sends."""
    _client, app, auth_store = build_desktop_client_for_test(
        tmp_path, is_authenticated=False, minds_api_key=_GATEWAY_KEY
    )
    cookie = create_session_cookie(signing_key=auth_store.get_signing_key())
    return app, {"Cookie": f"{SESSION_COOKIE_NAME}={cookie}"}


def _admission(
    app: Flask, headers: dict[str, str], base_url: str = "http://localhost:8420", is_over_socket: bool = False
) -> PassthroughAdmission:
    environ_base = {LOCAL_TRUSTED_ENVIRON_KEY: True} if is_over_socket else {}
    with app.test_request_context(
        "/ui/api/passthrough/connector/someone/account", base_url=base_url, headers=headers, environ_base=environ_base
    ):
        return check_passthrough_request()


def test_the_windows_session_cookie_with_the_header_is_admitted(tmp_path: Path) -> None:
    app, session_cookie = _app_and_session_cookie(tmp_path)

    assert _admission(app, {**session_cookie, **_PASSTHROUGH}) is PassthroughAdmission.ADMITTED


def test_the_same_machine_socket_with_the_header_is_admitted_without_a_cookie(tmp_path: Path) -> None:
    app, _session_cookie = _app_and_session_cookie(tmp_path)

    assert _admission(app, _PASSTHROUGH, is_over_socket=True) is PassthroughAdmission.ADMITTED


def test_a_request_without_the_header_is_refused_whoever_sent_it(tmp_path: Path) -> None:
    app, session_cookie = _app_and_session_cookie(tmp_path)

    assert _admission(app, session_cookie) is PassthroughAdmission.REFUSED
    assert _admission(app, {**session_cookie, PASSTHROUGH_REQUEST_HEADER: "yes"}) is PassthroughAdmission.REFUSED
    assert _admission(app, {}, is_over_socket=True) is PassthroughAdmission.REFUSED


def test_no_cookie_a_forged_cookie_and_the_gateways_key_are_all_not_authenticated(tmp_path: Path) -> None:
    app, _session_cookie = _app_and_session_cookie(tmp_path)
    forged = {"Cookie": f"{SESSION_COOKIE_NAME}=not-signed-by-this-app"}
    as_agent = {"Authorization": f"Bearer {_GATEWAY_KEY}"}

    assert _admission(app, _PASSTHROUGH) is PassthroughAdmission.NOT_AUTHENTICATED
    assert _admission(app, {**forged, **_PASSTHROUGH}) is PassthroughAdmission.NOT_AUTHENTICATED
    assert _admission(app, {**as_agent, **_PASSTHROUGH}) is PassthroughAdmission.NOT_AUTHENTICATED
    # Unauthenticated wins over a missing header, so a caller with no session learns nothing else.
    assert _admission(app, {}) is PassthroughAdmission.NOT_AUTHENTICATED


@pytest.mark.parametrize(
    ("base_url", "origin", "expected"),
    [
        ("http://localhost:8420", "http://localhost:8420", PassthroughAdmission.ADMITTED),
        ("https://localhost:8443", "https://localhost:8443", PassthroughAdmission.ADMITTED),
        # A default port is left out of an origin, and of the address the app is asked at.
        ("http://localhost:80", "http://localhost", PassthroughAdmission.ADMITTED),
        ("https://localhost:443", "https://localhost", PassthroughAdmission.ADMITTED),
        ("https://localhost:8443", "http://localhost:8443", PassthroughAdmission.REFUSED),
        ("http://localhost:8420", "http://localhost:8421", PassthroughAdmission.REFUSED),
        ("http://localhost:8420", "https://evil.example", PassthroughAdmission.REFUSED),
        ("http://localhost:8420", "null", PassthroughAdmission.REFUSED),
    ],
)
def test_an_origin_is_checked_against_the_address_and_scheme_the_app_is_served_on(
    tmp_path: Path, base_url: str, origin: str, expected: PassthroughAdmission
) -> None:
    app, session_cookie = _app_and_session_cookie(tmp_path)
    headers = {**session_cookie, **_PASSTHROUGH, "Origin": origin}

    assert _admission(app, headers, base_url=base_url) is expected
    # The socket's caller is the user, and a foreign origin on its request is refused all the same.
    assert _admission(app, {**_PASSTHROUGH, "Origin": origin}, base_url=base_url, is_over_socket=True) is expected


def test_skip_auth_stands_in_for_the_session_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SKIP_AUTH", "1")
    app, _session_cookie = _app_and_session_cookie(tmp_path)

    assert _admission(app, _PASSTHROUGH) is PassthroughAdmission.ADMITTED
    assert _admission(app, {}) is PassthroughAdmission.REFUSED
    assert _admission(app, {**_PASSTHROUGH, "Origin": "https://evil.example"}) is PassthroughAdmission.REFUSED
