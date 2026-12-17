import json
from pathlib import Path
from typing import Any

import pytest
from flask.testing import FlaskClient

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.folder_sync import FolderSyncManager
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncActivity
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncConflict
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncDirection
from imbue.minds.desktop_client.folder_sync_store import FolderSyncRecord
from imbue.minds.desktop_client.folder_sync_store import FolderSyncStore
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.permission_overview import SELF_SCOPE
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FakeLatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.latchkey.testing import build_latchkey_access
from imbue.minds.desktop_client.mock_machine_operator_test import build_recording_machine_operator
from imbue.minds.desktop_client.testing import too_new_workspace_routes_client
from imbue.minds.desktop_client.testing import wait_until_synced
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.testing import write_fake_mngr_pair_script
from imbue.minds.desktop_client.ui_models import ErrorRemedy
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_CODE
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import save_permissions

# Generous: the stand-in mngr has to be spawned and answer before this elapses.
_START_TIMEOUT_SECONDS: float = 20.0
_DEVICE_ID: str = "device-2b9d64"
_OTHER_DEVICE_ID: str = "device-77aa01"


def _latchkey(tmp_path: Path) -> FakeAccountsLatchkey:
    return FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent")


def _client(
    tmp_path: Path,
    latchkey: FakeAccountsLatchkey,
    agent_id: AgentId,
    host_id: HostId,
    folder_sync_manager: FolderSyncManager | None = None,
    machine_operator: MachineOperator | None = None,
    workspace_routes_client: WorkspaceRoutesClient | None = None,
) -> FlaskClient:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "app",
        is_authenticated=True,
        backend_resolver=FixedHostBackendResolver(
            url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
        ),
        latchkey_access=build_latchkey_access(
            tmp_path, latchkey, gateway_client=FakeLatchkeyGatewayClient(local_device_id=_DEVICE_ID)
        ),
        folder_sync_manager=folder_sync_manager,
        machine_operator=machine_operator,
        device_id=_DEVICE_ID,
        workspace_routes_client=workspace_routes_client,
    )
    return client


def _share(latchkey: FakeAccountsLatchkey, host_id: HostId, *paths: str, access: str = "read") -> None:
    """Give the workspace's policy a grant that shares each of ``paths`` of this computer."""
    permissions = tuple(f"minds-file-server-{access}-{_DEVICE_ID}:{path}" for path in paths)
    save_permissions(
        permissions_path_for_host(latchkey.plugin_data_dir, host_id),
        LatchkeyPermissionsConfig(
            rules=({SELF_SCOPE: list(permissions)},),
            schemas={permission: {"type": "object"} for permission in permissions},
        ),
    )


def _folder_sync_manager(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, agent_id: AgentId
) -> FolderSyncManager:
    """A manager whose ``mngr`` is the test stand-in, rooted at ``tmp_path``."""
    return FolderSyncManager(
        concurrency_group=root_concurrency_group,
        mngr_binary=str(write_fake_mngr_pair_script(tmp_path, tmp_path / "argv.json")),
        mngr_host_dir=tmp_path / ".mngr",
        home_dir=tmp_path,
        device_id="host-0f0e0d0c0b0a09080706050403020100",
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={str(agent_id): {}}),
        store=FolderSyncStore(records_dir=tmp_path / "folder_syncs"),
    )


def _row(answer: dict[str, Any], path: str) -> dict[str, Any]:
    return next(row for row in answer["rows"] if row["path"] == path)


_WRITES_INTO_A_WORKSPACE: tuple[tuple[str, dict[str, object]], ...] = (
    ("toggle", {"enabled": True, "conflict": "WORKSPACE"}),
    ("discard-copy", {}),
    ("retry", {}),
)


@pytest.mark.parametrize(("change", "body"), _WRITES_INTO_A_WORKSPACE)
def test_a_folder_sync_write_into_a_workspace_that_is_too_new_is_refused_and_nothing_is_synced(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, change: str, body: dict[str, object]
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    shared = tmp_path / "notes"
    shared.mkdir()
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    _share(latchkey, host_id, str(shared))
    requests, too_new_routes = too_new_workspace_routes_client()
    client = _client(
        tmp_path, latchkey, agent_id, host_id, folder_sync_manager=manager, workspace_routes_client=too_new_routes
    )

    response = client.post(f"/ui/api/workspaces/{agent_id}/folder-syncs/{change}", json={"path": str(shared), **body})

    assert response.status_code == 409
    assert json.loads(response.data) == {
        "error": NEWER_WORKSPACE_SENTENCE,
        "code": NEWER_WORKSPACE_CODE,
        "remedy": str(ErrorRemedy.UPDATE_APP),
    }
    assert manager.status_for_path(str(agent_id), str(shared)) is None
    assert not (tmp_path / "argv.json").exists()
    assert workspace_route_requests(requests) == []


def test_a_build_that_cannot_sync_says_so(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    answer = json.loads(client.get(f"/ui/api/workspaces/{agent_id}/folder-syncs").data)

    assert answer == {"rows": [], "is_sync_supported": False}


@pytest.mark.flaky
def test_turning_sync_on_answers_the_rows_with_the_sync_travelling_the_way_the_grant_allows(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    shared = tmp_path / "notes"
    shared.mkdir()
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    _share(latchkey, host_id, str(shared))
    client = _client(tmp_path, latchkey, agent_id, host_id, folder_sync_manager=manager)

    response = client.post(
        f"/ui/api/workspaces/{agent_id}/folder-syncs/toggle",
        json={"path": str(shared), "enabled": True, "conflict": "WORKSPACE"},
    )

    assert response.status_code == 200
    # Bringing the sync up is asynchronous, so the row is in one of the states a sync on its way up can be in.
    assert _row(json.loads(response.data), str(shared))["sync"]["state"] in ("STARTING", "SYNCING", "SYNCED")

    wait_until_synced(manager, str(agent_id), str(shared), _START_TIMEOUT_SECONDS)
    answer = json.loads(client.get(f"/ui/api/workspaces/{agent_id}/folder-syncs").data)
    assert answer["is_sync_supported"] is True
    row = _row(answer, str(shared))
    assert row["sync"]["state"] == "SYNCED"
    # Derived from the grant, which is for reading here, not chosen separately.
    assert row["sync"]["direction"] == "TO_WORKSPACE"
    assert row["sync"]["workspace_path"] == f"~/synced_folders/host-0f0e0d0c0b0a09080706050403020100{shared}"
    manager.stop_all()


def test_a_folder_shared_for_writing_syncs_both_ways(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    shared = tmp_path / "notes"
    shared.mkdir()
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    _share(latchkey, host_id, str(shared), access="write")
    client = _client(tmp_path, latchkey, agent_id, host_id, folder_sync_manager=manager)

    client.post(f"/ui/api/workspaces/{agent_id}/folder-syncs/toggle", json={"path": str(shared), "enabled": True})
    wait_until_synced(manager, str(agent_id), str(shared), _START_TIMEOUT_SECONDS)

    answer = json.loads(client.get(f"/ui/api/workspaces/{agent_id}/folder-syncs").data)
    assert _row(answer, str(shared))["sync"]["direction"] == "BOTH"
    manager.stop_all()


def test_a_two_way_sync_asked_never_to_delete_here_pairs_that_way_and_keeps_it_across_a_settings_change(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    shared = tmp_path / "notes"
    shared.mkdir()
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    _share(latchkey, host_id, str(shared), access="write")
    client = _client(tmp_path, latchkey, agent_id, host_id, folder_sync_manager=manager)
    toggle = f"/ui/api/workspaces/{agent_id}/folder-syncs/toggle"

    client.post(toggle, json={"path": str(shared), "enabled": True, "is_local_deletion_blocked": True})
    wait_until_synced(manager, str(agent_id), str(shared), _START_TIMEOUT_SECONDS)
    assert "--no-local-deletions" in json.loads((tmp_path / "argv.json").read_text())

    # A write that does not mention it, as a change of clash rule from another caller does, keeps it.
    client.post(toggle, json={"path": str(shared), "enabled": True, "conflict": "WORKSPACE"})
    wait_until_synced(manager, str(agent_id), str(shared), _START_TIMEOUT_SECONDS)
    answer = json.loads(client.get(f"/ui/api/workspaces/{agent_id}/folder-syncs").data)
    assert _row(answer, str(shared))["sync"]["is_local_deletion_blocked"] is True
    assert "--no-local-deletions" in json.loads((tmp_path / "argv.json").read_text())
    manager.stop_all()


def test_another_computers_grant_to_write_the_same_path_does_not_widen_this_computers_sync(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The policy of a machine that keeps every computer's grants names the other computer's folder too."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    shared = tmp_path / "notes"
    shared.mkdir()
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    permissions = (
        f"minds-file-server-read-{_DEVICE_ID}:{shared}",
        f"minds-file-server-write-{_OTHER_DEVICE_ID}:{shared}",
    )
    save_permissions(
        permissions_path_for_host(latchkey.plugin_data_dir, host_id),
        LatchkeyPermissionsConfig(
            rules=({SELF_SCOPE: list(permissions)},),
            schemas={permission: {"type": "object"} for permission in permissions},
        ),
    )
    client = _client(tmp_path, latchkey, agent_id, host_id, folder_sync_manager=manager)

    client.post(f"/ui/api/workspaces/{agent_id}/folder-syncs/toggle", json={"path": str(shared), "enabled": True})
    wait_until_synced(manager, str(agent_id), str(shared), _START_TIMEOUT_SECONDS)

    answer = json.loads(client.get(f"/ui/api/workspaces/{agent_id}/folder-syncs").data)
    assert _row(answer, str(shared))["sync"]["direction"] == "TO_WORKSPACE"
    manager.stop_all()


def test_turning_sync_off_answers_where_the_folder_is_headed(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    shared = tmp_path / "notes"
    shared.mkdir()
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    _share(latchkey, host_id, str(shared))
    client = _client(tmp_path, latchkey, agent_id, host_id, folder_sync_manager=manager)
    client.post(f"/ui/api/workspaces/{agent_id}/folder-syncs/toggle", json={"path": str(shared), "enabled": True})
    manager.wait_until_started(str(agent_id), str(shared), _START_TIMEOUT_SECONDS)

    response = client.post(
        f"/ui/api/workspaces/{agent_id}/folder-syncs/toggle", json={"path": str(shared), "enabled": False}
    )

    assert response.status_code == 200
    assert _row(json.loads(response.data), str(shared))["sync"]["activity"] == "INACTIVE"
    assert manager.wait_until_settled(str(agent_id), str(shared), _START_TIMEOUT_SECONDS)


def test_retrying_a_folder_with_no_sync_on_record_says_to_turn_syncing_on_again(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    shared = tmp_path / "notes"
    shared.mkdir()
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    _share(latchkey, host_id, str(shared))
    client = _client(tmp_path, latchkey, agent_id, host_id, folder_sync_manager=manager)

    response = client.post(f"/ui/api/workspaces/{agent_id}/folder-syncs/retry", json={"path": str(shared)})

    assert response.status_code == 409
    assert json.loads(response.data)["reason"] == "NO_SYNC_RECORD"


def test_syncing_a_folder_that_is_not_there_is_refused(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id, folder_sync_manager=manager)

    response = client.post(
        f"/ui/api/workspaces/{agent_id}/folder-syncs/toggle",
        json={"path": str(tmp_path / "not-there"), "enabled": True},
    )

    assert response.status_code == 400
    assert "nothing at" in json.loads(response.data)["error"]
    assert not (tmp_path / "argv.json").exists()


def test_the_folder_sync_read_never_touches_the_workspaces_machine(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    operator = build_recording_machine_operator(latchkey)
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    client = _client(tmp_path, latchkey, agent_id, host_id, folder_sync_manager=manager, machine_operator=operator)

    response = client.get(f"/ui/api/workspaces/{agent_id}/folder-syncs")

    assert response.status_code == 200
    assert operator.refreshed_agent_ids == []
    assert operator.read_agent_ids == []


def test_a_shared_path_the_read_names_is_answered_with_whether_it_could_be_synced(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    outer = tmp_path / "work"
    inner = outer / "subfolder"
    inner.mkdir(parents=True)
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    _share(latchkey, host_id, str(outer), str(inner))
    client = _client(tmp_path, latchkey, agent_id, host_id, folder_sync_manager=manager)
    client.post(f"/ui/api/workspaces/{agent_id}/folder-syncs/toggle", json={"path": str(outer), "enabled": True})
    manager.wait_until_started(str(agent_id), str(outer), _START_TIMEOUT_SECONDS)
    read = f"/ui/api/workspaces/{agent_id}/folder-syncs?shared_path={inner}&shared_path={outer}"

    answer = json.loads(client.get(read).data)

    inner_row = _row(answer, str(inner))
    assert inner_row["sync"] is None
    assert "one folder is inside the other" in inner_row["sync_unavailable_reason"]
    assert _row(answer, str(outer))["sync_unavailable_reason"] == ""
    assert len(answer["rows"]) == 2

    # And still when the inner folder has a record of its own from an earlier session: having been
    # synced before says nothing about whether it may be synced now.
    assert manager.store is not None
    manager.store.remember(
        FolderSyncRecord(
            agent_id=str(agent_id),
            local_path=str(inner),
            direction=FolderSyncDirection.TO_WORKSPACE,
            conflict=FolderSyncConflict.NEWER,
            device_id=manager.device_id,
            activity=FolderSyncActivity.DISCARDED,
        )
    )
    answer = json.loads(client.get(read).data)
    assert "one folder is inside the other" in _row(answer, str(inner))["sync_unavailable_reason"]
    manager.stop_all()


def test_a_folder_sync_write_answers_a_row_for_each_shared_path_it_names_as_the_read_does(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A page puts a write's rows in place of its own, so a path that was never synced must not lose its row."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    outer = tmp_path / "work"
    inner = outer / "subfolder"
    inner.mkdir(parents=True)
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    _share(latchkey, host_id, str(outer), str(inner))
    client = _client(tmp_path, latchkey, agent_id, host_id, folder_sync_manager=manager)
    syncs = f"/ui/api/workspaces/{agent_id}/folder-syncs"
    named = f"shared_path={outer}&shared_path={inner}"
    client.post(f"{syncs}/toggle?{named}", json={"path": str(outer), "enabled": True})
    manager.wait_until_started(str(agent_id), str(outer), _START_TIMEOUT_SECONDS)

    turned_off = client.post(f"{syncs}/toggle?{named}", json={"path": str(outer), "enabled": False})
    assert manager.wait_until_settled(str(agent_id), str(outer), _START_TIMEOUT_SECONDS)
    retried = client.post(f"{syncs}/retry?{named}", json={"path": str(outer)})
    manager.wait_until_started(str(agent_id), str(outer), _START_TIMEOUT_SECONDS)
    client.post(f"{syncs}/toggle?{named}", json={"path": str(outer), "enabled": False})
    assert manager.wait_until_settled(str(agent_id), str(outer), _START_TIMEOUT_SECONDS)
    discarded = client.post(f"{syncs}/discard-copy?{named}", json={"path": str(outer)})
    assert manager.wait_until_settled(str(agent_id), str(outer), _START_TIMEOUT_SECONDS)

    for response in (retried, turned_off, discarded):
        assert response.status_code == 200
        answer = json.loads(response.data)
        assert [row["path"] for row in answer["rows"]] == [str(outer), str(inner)]
        assert _row(answer, str(inner))["sync"] is None
    # A folder whose sync is on, or off with its copy kept, still stands in the way of one inside it.
    for response in (retried, turned_off):
        reason = _row(json.loads(response.data), str(inner))["sync_unavailable_reason"]
        assert "one folder is inside the other" in reason
    assert _row(json.loads(turned_off.data), str(outer))["sync"]["activity"] == "INACTIVE"


def test_stopping_to_share_a_path_stops_its_sync_and_deletes_the_copy(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A sync outliving its grant would keep copying files the agent may no longer ask for."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    shared = tmp_path / "notes"
    shared.mkdir()
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    _share(latchkey, host_id, str(shared))
    client = _client(tmp_path, latchkey, agent_id, host_id, folder_sync_manager=manager)
    client.post(f"/ui/api/workspaces/{agent_id}/folder-syncs/toggle", json={"path": str(shared), "enabled": True})
    manager.wait_until_started(str(agent_id), str(shared), _START_TIMEOUT_SECONDS)

    response = client.post(
        f"/ui/api/workspaces/{agent_id}/machine/device-grants/stop-sharing-path", json={"path": str(shared)}
    )

    assert response.status_code == 200
    assert manager.wait_until_settled(str(agent_id), str(shared), _START_TIMEOUT_SECONDS)
    assert manager.desired_activity_for(str(agent_id), str(shared)) == FolderSyncActivity.DISCARDED


def test_folder_census_says_how_much_a_folder_holds(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId()
    shared = tmp_path / "notes"
    shared.mkdir()
    (shared / "a.txt").write_text("abc")
    (shared / "b.txt").write_text("de")
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    response = client.get(f"/ui/api/workspaces/{agent_id}/folder-syncs/census", query_string={"path": str(shared)})

    assert response.status_code == 200
    assert json.loads(response.data) == {"summary": "This folder holds 2 files (5 B).", "room_warning": ""}


def test_folder_census_refuses_a_path_that_is_not_an_absolute_folder(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    response = client.get(f"/ui/api/workspaces/{agent_id}/folder-syncs/census", query_string={"path": "notes"})

    assert response.status_code == 400


def test_folder_census_requires_authentication(tmp_path: Path) -> None:
    agent_id = AgentId()
    client, _app, _auth_store = build_desktop_client_for_test(tmp_path / "app", is_authenticated=False)

    response = client.get(f"/ui/api/workspaces/{agent_id}/folder-syncs/census", query_string={"path": str(tmp_path)})

    assert response.status_code == 401
