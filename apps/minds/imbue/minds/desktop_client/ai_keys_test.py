"""Tests for the workspace AI-key helpers and the mint page's context (see ai_keys.py)."""

from pathlib import Path

from flask.testing import FlaskClient
from pydantic import Field

from imbue.imbue_common.model_update import to_update
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.ai_keys import build_credential_blob
from imbue.minds.desktop_client.ai_keys import resolve_workspace_account
from imbue.minds.desktop_client.app import create_desktop_client
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.cookie_manager import create_session_cookie
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.sync_scheduler import WorkspaceSyncScheduler
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_ACTIVE
from imbue.minds.desktop_client.workspace_record_store import ReplicaRecord
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore


class _FixedEmailSessionStore(MultiAccountSessionStore):
    """Session store double answering ``get_account_email`` from a fixed map."""

    email_by_user_id: dict[str, str] = Field(default_factory=dict)

    def get_account_email(self, user_id: str) -> str | None:
        return self.email_by_user_id.get(user_id)


def _make_record_store(tmp_path: Path) -> WorkspaceRecordStore:
    # cli=None keeps every mutation local (no push subprocess).
    return WorkspaceRecordStore(
        paths=InstallationPaths(data_dir=tmp_path),
        cli=None,
        device_id=device_id_for_test("ai-keys"),
        device_label="test-device",
    )


def _make_session_store(tmp_path: Path, email_by_user_id: dict[str, str]) -> _FixedEmailSessionStore:
    return _FixedEmailSessionStore(
        data_dir=tmp_path,
        cli=FakeImbueCloudCli(connector_url=FAKE_CONNECTOR_URL),
        record_store=_make_record_store(tmp_path / "session-records"),
        email_by_user_id=email_by_user_id,
    )


def _active_record(host_id: str, agent_id: str, display_name: str = "") -> ReplicaRecord:
    return ReplicaRecord(
        host_id=host_id,
        agent_id=agent_id,
        display_name=display_name,
        state=RECORD_STATE_ACTIVE,
    )


def test_resolve_workspace_account_finds_owning_account(tmp_path: Path) -> None:
    record_store = _make_record_store(tmp_path)
    record_store.upsert_local_record(
        "user-1", "alice@example.com", _active_record("host-abc", "agent-1", display_name="my-ws")
    )
    session_store = _make_session_store(tmp_path, {"user-1": "alice@example.com"})

    resolved = resolve_workspace_account("host-abc", record_store, session_store)

    assert resolved is not None
    assert resolved.user_id == "user-1"
    assert resolved.account_email == "alice@example.com"
    assert resolved.workspace_display_name == "my-ws"


def test_resolve_workspace_account_returns_none_for_unassociated_host(tmp_path: Path) -> None:
    record_store = _make_record_store(tmp_path)
    session_store = _make_session_store(tmp_path, {"user-1": "alice@example.com"})

    assert resolve_workspace_account("host-unknown", record_store, session_store) is None


def test_resolve_workspace_account_ignores_destroyed_records(tmp_path: Path) -> None:
    record_store = _make_record_store(tmp_path)
    active = _active_record("host-abc", "agent-1")
    destroyed = active.model_copy_update(to_update(active.field_ref().state, "destroyed"))
    record_store.upsert_local_record("user-1", "alice@example.com", destroyed)
    session_store = _make_session_store(tmp_path, {"user-1": "alice@example.com"})

    assert resolve_workspace_account("host-abc", record_store, session_store) is None


def test_resolve_workspace_account_tolerates_missing_stores(tmp_path: Path) -> None:
    session_store = _make_session_store(tmp_path, {})
    assert resolve_workspace_account("host-abc", None, None) is None
    assert resolve_workspace_account("host-abc", _make_record_store(tmp_path / "r"), None) is None
    assert resolve_workspace_account("host-abc", None, session_store) is None


def test_build_credential_blob_is_env_var_lines() -> None:
    blob = build_credential_blob(api_key="sk-x", base_url="https://litellm.example.com/")
    assert blob == "ANTHROPIC_BASE_URL=https://litellm.example.com/\nANTHROPIC_API_KEY=sk-x\n"


def _build_associated_workspace_client(tmp_path: Path) -> FlaskClient:
    """Client whose record store associates host-abc with alice's account.

    The sync scheduler (the route's source for the workspace-record store) is
    constructed but never started, mirroring sync_scheduler_test.py.
    """
    record_store = _make_record_store(tmp_path / "records")
    record_store.upsert_local_record(
        "user-1", "alice@example.com", _active_record("host-abc", "agent-1", display_name="my-ws")
    )
    session_store = _make_session_store(tmp_path / "session", {"user-1": "alice@example.com"})
    auth_store = FileAuthStore(data_directory=tmp_path / "auth")
    app = create_desktop_client(
        auth_store=auth_store,
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={}),
        http_client=None,
        session_store=session_store,
        sync_scheduler=WorkspaceSyncScheduler(
            record_store=record_store,
            session_store=session_store,
            resolver=StaticBackendResolver(url_by_agent_and_service={}),
        ),
    )
    client = app.test_client()
    client.set_cookie(SESSION_COOKIE_NAME, create_session_cookie(signing_key=auth_store.get_signing_key()))
    return client


def test_ai_keys_context_names_the_workspace_and_the_account_its_key_is_created_under(tmp_path: Path) -> None:
    client = _build_associated_workspace_client(tmp_path)

    response = client.get("/ui/api/ai-keys?workspace=host-abc")

    assert response.status_code == 200
    assert response.get_json() == {
        "workspace_id": "agent-1",
        "workspace_display_name": "my-ws",
        "account_id": "user-1",
        "account_email": "alice@example.com",
        "error_message": "",
    }
