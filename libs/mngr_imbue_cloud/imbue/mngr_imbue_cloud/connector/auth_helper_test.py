import fcntl
import re
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import AnyUrl
from pydantic import PrivateAttr
from pydantic import SecretStr

from imbue.imbue_common.profiling import drain_events
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_imbue_cloud.connector.auth_helper import _refresh_lock_path
from imbue.mngr_imbue_cloud.connector.auth_helper import force_refresh
from imbue.mngr_imbue_cloud.connector.auth_helper import get_active_token
from imbue.mngr_imbue_cloud.connector.auth_helper import refresh_session_identity
from imbue.mngr_imbue_cloud.connector.client import ImbueCloudConnectorClient
from imbue.mngr_imbue_cloud.connector.session_store import ImbueCloudSessionStore
from imbue.mngr_imbue_cloud.connector.session_store import make_session_from_tokens
from imbue.mngr_imbue_cloud.connector.testing import make_jwt_expiring_in
from imbue.mngr_imbue_cloud.data_types import AuthSession
from imbue.mngr_imbue_cloud.errors import ImbueCloudAuthError
from imbue.mngr_imbue_cloud.errors import ImbueCloudSessionExpiredError
from imbue.mngr_imbue_cloud.primitives import ImbueCloudAccount
from imbue.mngr_imbue_cloud.primitives import SuperTokensUserId

_ACCOUNT = ImbueCloudAccount("alice@imbue.com")


def _store_with_a_session(sessions_dir: Path, refresh_token: str | None = "rt-1") -> ImbueCloudSessionStore:
    store = ImbueCloudSessionStore(sessions_dir=sessions_dir)
    store.save(
        AuthSession(
            user_id=SuperTokensUserId("user-abc"),
            email=_ACCOUNT,
            access_token=SecretStr("stale-access-token"),
            refresh_token=SecretStr(refresh_token) if refresh_token is not None else None,
            access_token_expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
    )
    return store


def test_force_refresh_maps_the_connectors_refused_refresh_to_the_session_expired_error(tmp_path: Path) -> None:
    """The connector answers a refused refresh with ``200 {"status": "ERROR"}``; that is the sign-out class."""
    refresh_paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        refresh_paths.append(request.url.path)
        return httpx2.Response(200, json={"status": "ERROR", "message": "refresh token revoked"})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    store = _store_with_a_session(tmp_path)

    with capture_loguru(level="WARNING") as log_output:
        with pytest.raises(
            ImbueCloudSessionExpiredError, match="Refresh rejected by connector: refresh token revoked"
        ) as exc_info:
            force_refresh(store, client, _ACCOUNT)
    assert (
        "imbue_cloud connector refused the session refresh with status ERROR: refresh token revoked"
        in log_output.getvalue()
    )

    assert exc_info.value.account == _ACCOUNT

    assert refresh_paths == ["/auth/session/refresh"]
    # The refusal rotated nothing: the stored session still carries the refused tokens.
    stored = store.load_by_account(_ACCOUNT)
    assert stored is not None
    assert stored.refresh_token is not None
    assert stored.refresh_token.get_secret_value() == "rt-1"
    assert stored.access_token.get_secret_value() == "stale-access-token"


def test_get_active_token_maps_a_401_refresh_to_the_session_expired_error(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"message": "Session missing in db or has expired"})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    store = _store_with_a_session(tmp_path)

    with pytest.raises(ImbueCloudSessionExpiredError, match="Session missing in db or has expired"):
        get_active_token(store, client, _ACCOUNT)


def test_get_active_token_without_a_refresh_token_raises_the_session_expired_error(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"no request expected, got {request.url.path}")

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    store = _store_with_a_session(tmp_path, refresh_token=None)

    with pytest.raises(ImbueCloudSessionExpiredError, match="No refresh token stored"):
        get_active_token(store, client, _ACCOUNT)


def test_get_active_token_without_a_session_raises_the_session_expired_error(tmp_path: Path) -> None:
    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"))
    store = ImbueCloudSessionStore(sessions_dir=tmp_path)

    with pytest.raises(ImbueCloudSessionExpiredError, match="No imbue_cloud session"):
        get_active_token(store, client, _ACCOUNT)


def test_force_refresh_runs_inside_a_token_refresh_span_enclosing_the_connector_request(
    tmp_path: Path, collecting_profiler: None
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"status": "OK", "tokens": {"access_token": "at-2", "refresh_token": "rt-2"}})

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    store = _store_with_a_session(tmp_path)

    refreshed = force_refresh(store, client, _ACCOUNT)

    assert refreshed.access_token.get_secret_value() == "at-2"
    spans: list[dict[str, Any]] = [event for event in drain_events() if event["ph"] == "X"]
    [request_span, refresh_span] = [
        span for span in spans if span["name"] in ("connector.request", "connector.token_refresh")
    ]
    assert request_span["name"] == "connector.request"
    assert request_span["args"]["path"] == "/auth/session/refresh"
    assert refresh_span["name"] == "connector.token_refresh"
    assert refresh_span["args"] == {}
    # The request span is nested inside the refresh span on the timeline.
    assert refresh_span["ts"] <= request_span["ts"]
    assert request_span["ts"] + request_span["dur"] <= refresh_span["ts"] + refresh_span["dur"]


def test_get_active_token_logs_the_lifetime_a_refresh_granted(tmp_path: Path) -> None:
    """A refresh records the new token's lifetime, so a later 401 can be weighed against when the token was minted."""
    new_access = make_jwt_expiring_in(3600)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, json={"status": "OK", "tokens": {"access_token": new_access, "refresh_token": "rt-2"}}
        )

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    store = _store_with_a_session(tmp_path)

    with capture_loguru(level="INFO") as log_output:
        token = get_active_token(store, client, _ACCOUNT)

    assert token.get_secret_value() == new_access
    match = re.search(
        r"Refreshed the imbue_cloud access token; the new one is valid for (\d+)s", log_output.getvalue()
    )
    assert match is not None, log_output.getvalue()
    assert 3590 <= int(match.group(1)) <= 3600
    assert new_access not in log_output.getvalue()


_USER_ID = SuperTokensUserId("user-abc")
_OTHER_ACCOUNT = ImbueCloudAccount("bob@imbue.com")


def _save_live_session(
    store: ImbueCloudSessionStore,
    refresh_token: str,
    display_name: str | None,
    profile_picture_url: str | None,
) -> AuthSession:
    """Save a session for the test account whose access token is an hour from expiring, and return it."""
    session = make_session_from_tokens(
        user_id=_USER_ID,
        email=_ACCOUNT,
        display_name=display_name,
        access_token=make_jwt_expiring_in(3600),
        refresh_token=refresh_token,
        profile_picture_url=profile_picture_url,
    )
    store.save(session)
    return session


def _identity_answer(display_name: str | None, profile_picture_url: str | None) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "user_id": str(_USER_ID),
            "email": "someone-else@imbue.com",
            "display_name": display_name,
            "profile_picture_url": profile_picture_url,
        },
    )


def _client_answering_identity(
    display_name: str | None, profile_picture_url: str | None, requests: list[httpx2.Request]
) -> ImbueCloudConnectorClient:
    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return _identity_answer(display_name, profile_picture_url)

    return ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))


def test_refresh_session_identity_saves_a_changed_name_and_picture_and_nothing_else(tmp_path: Path) -> None:
    store = ImbueCloudSessionStore(sessions_dir=tmp_path)
    store.save(
        make_session_from_tokens(
            user_id=SuperTokensUserId("user-bob"),
            email=_OTHER_ACCOUNT,
            display_name=None,
            access_token=make_jwt_expiring_in(3600),
            refresh_token="rt-bob",
            profile_picture_url=None,
        )
    )
    saved = _save_live_session(store, "rt-1", "Alice", None)
    store.set_active_account(_OTHER_ACCOUNT)
    requests: list[httpx2.Request] = []
    client = _client_answering_identity("Alice Liddell", "https://example.com/pictures/alice", requests)

    refreshed = refresh_session_identity(store, client, _ACCOUNT)

    assert refreshed.is_changed is True
    # The session's own record is read, with the session's own token.
    assert [(request.method, request.url.path) for request in requests] == [("GET", "/users/user-abc")]
    assert requests[0].headers["Authorization"] == f"Bearer {saved.access_token.get_secret_value()}"
    stored = store.load_by_account(_ACCOUNT)
    assert stored == refreshed.session
    assert stored is not None
    assert (stored.display_name, stored.profile_picture_url) == (
        "Alice Liddell",
        "https://example.com/pictures/alice",
    )
    # The connector's email for the record is not the session's to take, and the tokens are as they were.
    assert stored.email == _ACCOUNT
    assert stored.access_token.get_secret_value() == saved.access_token.get_secret_value()
    assert stored.refresh_token is not None
    assert stored.refresh_token.get_secret_value() == "rt-1"
    assert stored.access_token_expires_at == saved.access_token_expires_at
    assert store.get_active_account() == _OTHER_ACCOUNT


def test_refresh_session_identity_leaves_the_session_file_untouched_when_nothing_differs(tmp_path: Path) -> None:
    store = ImbueCloudSessionStore(sessions_dir=tmp_path)
    saved = _save_live_session(store, "rt-1", "Alice", "https://example.com/pictures/alice")
    stats_before = {path.name: (path.stat().st_ino, path.stat().st_mtime_ns) for path in tmp_path.glob("*.json")}
    client = _client_answering_identity("Alice", "https://example.com/pictures/alice", [])

    refreshed = refresh_session_identity(store, client, _ACCOUNT)

    assert refreshed.is_changed is False
    assert refreshed.session == saved
    # Every save replaces the file, so an unchanged inode and mtime mean none happened.
    assert sorted(stats_before) == ["accounts.json", "user-abc.json"]
    assert {
        path.name: (path.stat().st_ino, path.stat().st_mtime_ns) for path in tmp_path.glob("*.json")
    } == stats_before


def test_refresh_session_identity_clears_a_name_and_picture_the_connector_no_longer_holds(tmp_path: Path) -> None:
    store = ImbueCloudSessionStore(sessions_dir=tmp_path)
    _save_live_session(store, "rt-1", "Alice", "https://example.com/pictures/alice")
    client = _client_answering_identity(None, None, [])

    refreshed = refresh_session_identity(store, client, _ACCOUNT)

    assert refreshed.is_changed is True
    stored = store.load_by_account(_ACCOUNT)
    assert stored is not None
    assert (stored.display_name, stored.profile_picture_url) == (None, None)


def test_refresh_session_identity_keeps_the_tokens_its_own_token_refresh_rotated(tmp_path: Path) -> None:
    """The stored access token has expired, so reading the record rotates the tokens first."""
    rotated_access = make_jwt_expiring_in(3600)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/auth/session/refresh":
            return httpx2.Response(
                200, json={"status": "OK", "tokens": {"access_token": rotated_access, "refresh_token": "rt-2"}}
            )
        assert request.headers["Authorization"] == f"Bearer {rotated_access}"
        return _identity_answer("Alice Liddell", None)

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))
    store = _store_with_a_session(tmp_path)

    refreshed = refresh_session_identity(store, client, _ACCOUNT)

    assert refreshed.is_changed is True
    stored = store.load_by_account(_ACCOUNT)
    assert stored is not None
    assert stored.display_name == "Alice Liddell"
    assert stored.access_token.get_secret_value() == rotated_access
    assert stored.refresh_token is not None
    assert stored.refresh_token.get_secret_value() == "rt-2"


def test_refresh_session_identity_does_not_undo_a_rotation_that_lands_while_the_record_is_read(
    tmp_path: Path,
) -> None:
    store = ImbueCloudSessionStore(sessions_dir=tmp_path)
    _save_live_session(store, "rt-1", "Alice", None)
    rotated_access = make_jwt_expiring_in(7200)

    def handler(request: httpx2.Request) -> httpx2.Response:
        # Another process rotates the tokens between this command's token read and its save.
        store.save(
            make_session_from_tokens(
                user_id=_USER_ID,
                email=_ACCOUNT,
                display_name="Alice",
                access_token=rotated_access,
                refresh_token="rt-rotated-meanwhile",
                profile_picture_url=None,
            )
        )
        return _identity_answer("Alice Liddell", None)

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))

    refreshed = refresh_session_identity(store, client, _ACCOUNT)

    assert refreshed.is_changed is True
    stored = store.load_by_account(_ACCOUNT)
    assert stored is not None
    assert stored.display_name == "Alice Liddell"
    assert stored.access_token.get_secret_value() == rotated_access
    assert stored.refresh_token is not None
    assert stored.refresh_token.get_secret_value() == "rt-rotated-meanwhile"


def test_refresh_session_identity_fails_when_the_session_is_removed_while_the_record_is_read(tmp_path: Path) -> None:
    store = ImbueCloudSessionStore(sessions_dir=tmp_path)
    _save_live_session(store, "rt-1", "Alice", None)

    def handler(request: httpx2.Request) -> httpx2.Response:
        store.delete_by_account(_ACCOUNT)
        return _identity_answer("Alice Liddell", None)

    client = ImbueCloudConnectorClient(base_url=AnyUrl("https://example.com"), transport=httpx2.MockTransport(handler))

    with pytest.raises(ImbueCloudAuthError, match="was removed or replaced while its identity was being read"):
        refresh_session_identity(store, client, _ACCOUNT)

    # A signed-out account is not signed back in by the save.
    assert store.load_by_account(_ACCOUNT) is None


def test_refresh_session_identity_fails_for_an_account_with_no_session(tmp_path: Path) -> None:
    requests: list[httpx2.Request] = []
    client = _client_answering_identity("Alice", None, requests)

    with pytest.raises(ImbueCloudAuthError, match="No imbue_cloud session for account alice@imbue.com"):
        refresh_session_identity(ImbueCloudSessionStore(sessions_dir=tmp_path), client, _ACCOUNT)

    assert requests == []


class _RefreshLockProbingSessionStore(ImbueCloudSessionStore):
    """A session store that notes, at each save, whether another opener could take the user's refresh lock."""

    _is_lock_free_at_each_save: list[bool] = PrivateAttr(default_factory=list)

    @property
    def is_lock_free_at_each_save(self) -> list[bool]:
        return self._is_lock_free_at_each_save

    def save(self, session: AuthSession) -> None:
        with open(_refresh_lock_path(self.sessions_dir, session.user_id), "a+") as probe_fd:
            try:
                fcntl.flock(probe_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self._is_lock_free_at_each_save.append(False)
            else:
                fcntl.flock(probe_fd.fileno(), fcntl.LOCK_UN)
                self._is_lock_free_at_each_save.append(True)
        super().save(session)


def test_refresh_session_identity_holds_the_refresh_lock_while_it_saves(tmp_path: Path) -> None:
    store = _RefreshLockProbingSessionStore(sessions_dir=tmp_path)
    _save_live_session(store, "rt-1", "Alice", None)
    client = _client_answering_identity("Alice Liddell", None, [])

    refresh_session_identity(store, client, _ACCOUNT)

    # The first save is the test's own, made with the lock free; the second is the refresh's.
    assert store.is_lock_free_at_each_save == [True, False]
