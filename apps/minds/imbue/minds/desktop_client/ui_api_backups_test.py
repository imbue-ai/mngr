"""Tests for the /ui/api routes a window asks and tells about backups."""

from pathlib import Path

import pytest
from flask.testing import FlaskClient

from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.backup_export import _export_in_flight
from imbue.minds.desktop_client.backup_verification_store import flush_pending_backup_verification_writes
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.ui_models import UiBackupExportsInFlight
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId

_EXPORTS_IN_FLIGHT = "/ui/api/backups/exports-in-flight"


def _verification_written_url(workspace: str) -> str:
    return f"/ui/api/workspaces/{workspace}/backup-verification/written"


def _client_knowing(
    tmp_path: Path, agent_id: AgentId, *, is_authenticated: bool = True
) -> tuple[FlaskClient, WorkspaceFactsCache, StaticBackendResolver]:
    """A desktop client that knows ``agent_id`` as a workspace, with the facts cache it keeps the flag in."""
    cache = WorkspaceFactsCache(records_dir=tmp_path / "workspace_facts_cache")
    resolver = StaticBackendResolver(url_by_agent_and_service={str(agent_id): {}})
    client, _app, _auth = build_desktop_client_for_test(
        tmp_path, is_authenticated=is_authenticated, backend_resolver=resolver, workspace_facts_cache=cache
    )
    return client, cache, resolver


def test_exports_in_flight_names_each_workspace_whose_backup_is_being_downloaded(tmp_path: Path) -> None:
    client, _app, _auth = build_desktop_client_for_test(tmp_path, is_authenticated=True)
    first, second = sorted((AgentId.generate(), AgentId.generate()), key=str)

    with _export_in_flight(second), _export_in_flight(first):
        during = client.get(_EXPORTS_IN_FLIGHT)
    after = client.get(_EXPORTS_IN_FLIGHT)

    assert during.status_code == 200
    assert UiBackupExportsInFlight.model_validate_json(during.data).workspace_ids == (str(first), str(second))
    assert UiBackupExportsInFlight.model_validate_json(after.data).workspace_ids == ()


def test_exports_in_flight_requires_the_window_login(tmp_path: Path) -> None:
    client, _app, _auth = build_desktop_client_for_test(tmp_path, is_authenticated=False)

    with _export_in_flight(AgentId.generate()):
        response = client.get(_EXPORTS_IN_FLIGHT)

    assert response.status_code == 401
    assert "workspace_ids" not in response.get_json()


def test_a_written_verification_flag_replaces_one_queued_earlier_and_nothing_is_flushed(tmp_path: Path) -> None:
    agent_id = AgentId.generate()
    client, cache, resolver = _client_knowing(tmp_path, agent_id)
    # Queued while the workspace was stopped.
    cache.set_backup_verification_enabled(agent_id, False)

    response = client.post(_verification_written_url(str(agent_id)), json={"is_enabled": True})

    assert response.status_code == 200
    assert cache.is_backup_verification_enabled(agent_id) is True
    assert cache.read(agent_id).is_backup_verification_dirty is False
    caller = RecordingMngrCaller()
    flush_pending_backup_verification_writes(cache, mngr_caller=caller, backend_resolver=resolver)
    assert caller.calls == []


@pytest.mark.parametrize("body", [{}, {"is_enabled": "no"}, {"is_enabled": None}, ["is_enabled"]])
def test_a_written_verification_flag_that_is_not_a_boolean_is_refused_and_the_queue_is_kept(
    tmp_path: Path, body: object
) -> None:
    agent_id = AgentId.generate()
    client, cache, _resolver = _client_knowing(tmp_path, agent_id)
    cache.set_backup_verification_enabled(agent_id, False)

    response = client.post(_verification_written_url(str(agent_id)), json=body)

    assert response.status_code == 400
    assert cache.is_backup_verification_enabled(agent_id) is False
    assert cache.read(agent_id).is_backup_verification_dirty is True


def test_a_written_verification_flag_is_refused_for_a_workspace_this_computer_does_not_know(tmp_path: Path) -> None:
    client, cache, _resolver = _client_knowing(tmp_path, AgentId.generate())
    stranger = AgentId.generate()

    unknown = client.post(_verification_written_url(str(stranger)), json={"is_enabled": False})
    malformed = client.post(_verification_written_url("not-an-agent-id"), json={"is_enabled": False})

    assert unknown.status_code == 404
    assert malformed.status_code == 404
    assert cache.is_backup_verification_enabled(stranger) is True


def test_a_written_verification_flag_requires_the_window_login_and_a_cache(tmp_path: Path) -> None:
    agent_id = AgentId.generate()
    signed_out, cache, _resolver = _client_knowing(tmp_path / "a", agent_id, is_authenticated=False)
    without_cache, _app, _auth = build_desktop_client_for_test(
        tmp_path / "b",
        is_authenticated=True,
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={str(agent_id): {}}),
    )

    refused = signed_out.post(_verification_written_url(str(agent_id)), json={"is_enabled": False})
    unavailable = without_cache.post(_verification_written_url(str(agent_id)), json={"is_enabled": False})

    assert refused.status_code == 401
    assert cache.is_backup_verification_enabled(agent_id) is True
    assert unavailable.status_code == 503
