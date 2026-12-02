import json
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import AnyUrl

from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.connector_http import ConnectorSessionRejectedError
from imbue.minds.desktop_client.connector_http import ConnectorSessionUnavailableError
from imbue.minds.desktop_client.connector_http import connector_request_headers
from imbue.minds.desktop_client.connector_http import load_connector_session_with_live_token
from imbue.minds.desktop_client.testing import make_fake_access_token
from imbue.minds.desktop_client.testing import save_plugin_session
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.testing import HookedMngrCaller
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr_imbue_cloud.connector.client import CLIENT_ID_HEADER

_USER_ID = str(uuid4())
_EMAIL = "alice@example.com"
_REFRESHED = MngrCallResult(returncode=0, stdout='{"status": "refreshed"}\n')


def _token_expiring_in(delta: timedelta) -> str:
    return make_fake_access_token(datetime.now(timezone.utc) + delta)


def _cli(caller: RecordingMngrCaller) -> FakeImbueCloudCli:
    return FakeImbueCloudCli(connector_url=AnyUrl(str(FAKE_CONNECTOR_URL)), mngr_caller=caller)


def test_a_session_with_a_live_token_is_answered_as_it_is_stored_without_a_refresh(tmp_path: Path) -> None:
    token = _token_expiring_in(timedelta(hours=6))
    save_plugin_session(tmp_path, _USER_ID, token, _EMAIL)
    caller = RecordingMngrCaller(result=_REFRESHED)

    session = load_connector_session_with_live_token(tmp_path, _cli(caller), _USER_ID)

    assert session.access_token.get_secret_value() == token
    assert str(session.email) == _EMAIL
    assert caller.calls == []


@pytest.mark.parametrize("remaining", [timedelta(seconds=30), timedelta(minutes=-5)])
def test_a_token_near_or_past_its_expiry_is_refreshed_through_the_plugin_and_the_new_one_answered(
    tmp_path: Path, remaining: timedelta
) -> None:
    save_plugin_session(tmp_path, _USER_ID, _token_expiring_in(remaining), _EMAIL)
    fresh_token = _token_expiring_in(timedelta(hours=6))
    caller = HookedMngrCaller(result=_REFRESHED)
    caller.set_on_call(lambda _argv: save_plugin_session(tmp_path, _USER_ID, fresh_token, _EMAIL))

    session = load_connector_session_with_live_token(tmp_path, _cli(caller), _USER_ID)

    assert session.access_token.get_secret_value() == fresh_token
    assert caller.calls == [["imbue_cloud", "auth", "refresh", "--account", _EMAIL]]


def test_without_a_cli_to_refresh_through_a_token_near_its_expiry_is_answered_as_it_is(tmp_path: Path) -> None:
    stale_token = _token_expiring_in(timedelta(seconds=30))
    save_plugin_session(tmp_path, _USER_ID, stale_token, _EMAIL)

    session = load_connector_session_with_live_token(tmp_path, None, _USER_ID)

    assert session.access_token.get_secret_value() == stale_token


def test_a_refresh_the_plugin_fails_is_an_unavailable_session(tmp_path: Path) -> None:
    save_plugin_session(tmp_path, _USER_ID, _token_expiring_in(timedelta(seconds=30)), _EMAIL)
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="refresh token revoked"))

    with pytest.raises(ConnectorSessionUnavailableError, match="could not refresh the session"):
        load_connector_session_with_live_token(tmp_path, _cli(caller), _USER_ID)


def test_a_refresh_imbue_cloud_refuses_is_a_rejected_session(tmp_path: Path) -> None:
    save_plugin_session(tmp_path, _USER_ID, _token_expiring_in(timedelta(seconds=30)), _EMAIL)
    refusal = json.dumps({"error": "Session expired; sign in again", "error_class": "ImbueCloudAuthError"})
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr=refusal))

    with pytest.raises(ConnectorSessionRejectedError, match="refused to refresh the session"):
        load_connector_session_with_live_token(tmp_path, _cli(caller), _USER_ID)


def test_an_account_with_no_session_and_a_host_dir_with_no_profile_are_unavailable_sessions(tmp_path: Path) -> None:
    save_plugin_session(tmp_path / "mngr", _USER_ID, _token_expiring_in(timedelta(hours=6)), _EMAIL)

    with pytest.raises(ConnectorSessionUnavailableError, match="no session is signed in"):
        load_connector_session_with_live_token(tmp_path / "mngr", None, str(uuid4()))
    with pytest.raises(ConnectorSessionUnavailableError, match="no mngr profile"):
        load_connector_session_with_live_token(tmp_path / "empty", None, _USER_ID)


def test_the_request_headers_carry_the_accounts_token_and_name_the_clients_build(tmp_path: Path) -> None:
    token = _token_expiring_in(timedelta(hours=6))
    save_plugin_session(tmp_path, _USER_ID, token, _EMAIL)

    headers = connector_request_headers(load_connector_session_with_live_token(tmp_path, None, _USER_ID))

    assert headers["Authorization"] == f"Bearer {token}"
    assert "imbue-cloud-plugin/" in headers[CLIENT_ID_HEADER]
    assert headers["User-Agent"] == headers[CLIENT_ID_HEADER]
    assert set(headers) == {"Authorization", CLIENT_ID_HEADER, "User-Agent"}
