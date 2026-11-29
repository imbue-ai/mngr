import json

import httpx2

from imbue.minds.desktop_client.backup_storage_supply import BackupStorageSupplyOutcome
from imbue.minds.desktop_client.backup_storage_supply import supply_awaited_backup_storage
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import QuotaThenSuccessCli
from imbue.minds.desktop_client.conftest import UnreachableBackupStoreCli
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.testing import ForwardAnswer
from imbue.minds.desktop_client.testing import READ_BACKUP_STATE_ROUTE
from imbue.minds.desktop_client.testing import WRITE_BACKUP_DESTINATION_ROUTE
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import store_repository_url
from imbue.minds.desktop_client.testing import workspace_backup_state_body
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.mngr.primitives import AgentId

_ACCOUNT_EMAIL = "owner@example.com"
_AWAITING_STORAGE = httpx2.Response(200, json=workspace_backup_state_body("IMBUE_CLOUD", "AWAITING_STORAGE"))
_SETUP_BEGUN = httpx2.Response(202, json=workspace_backup_state_body("IMBUE_CLOUD", "INITIALIZING"))


def _supply(
    cli: FakeImbueCloudCli,
    agent_id: AgentId,
    state: ForwardAnswer,
    written: ForwardAnswer = _SETUP_BEGUN,
    evictions: list[str] | None = None,
    is_room_freed: bool = True,
    eviction_error: OSError | None = None,
) -> tuple[BackupStorageSupplyOutcome, list[httpx2.Request]]:
    """Run the supply against a workspace whose backup state reads ``state`` and whose destination route answers
    ``written``, with an evictor that records each call in ``evictions`` when one is given, and raises
    ``eviction_error`` when there is one."""
    requests, handler = routing_workspace_forward(
        {READ_BACKUP_STATE_ROUTE: state, WRITE_BACKUP_DESTINATION_ROUTE: written}
    )

    def evict() -> bool:
        assert evictions is not None
        evictions.append("evicted")
        if eviction_error is not None:
            raise eviction_error
        return is_room_freed

    outcome = supply_awaited_backup_storage(
        agent_id=agent_id,
        account_email=_ACCOUNT_EMAIL,
        workspace_routes=make_fake_workspace_routes_client(handler),
        imbue_cloud_cli=cli,
        quota_evictor=evict if evictions is not None else None,
    )
    return outcome, requests


# this tests: IF a new workspace awaits its Imbue Cloud backup storage
# THEN: its state is read, the connector is asked for its repository, and the workspace is handed what the
# connector answered, in that order
def test_a_workspace_that_awaits_storage_is_handed_what_the_connector_issued() -> None:
    agent_id = AgentId.generate()
    cli = make_fake_imbue_cloud_cli()

    outcome, requests = _supply(cli, agent_id, _AWAITING_STORAGE)

    assert outcome is BackupStorageSupplyOutcome.SUPPLIED
    assert cli.created_backup_repositories == [str(agent_id)]
    assert workspace_route_requests(requests) == [READ_BACKUP_STATE_ROUTE, WRITE_BACKUP_DESTINATION_ROUTE]
    assert json.loads(requests[-1].content) == {
        "destination": "IMBUE_CLOUD",
        "imbue_cloud_storage": {
            "repository_url": store_repository_url(str(agent_id)),
            "rest_username": str(agent_id),
            "rest_password": "fake-token-1",
        },
        "own_storage": None,
    }


# this tests: IF the workspace does not await Imbue Cloud storage (its provider supplied it in the initial data,
# or its backups go elsewhere) THEN: the connector is asked for nothing, since a repository has one token
def test_nothing_is_asked_for_a_workspace_that_does_not_await_imbue_cloud_storage() -> None:
    for destination, setup_state in (
        ("IMBUE_CLOUD", "INITIALIZING"),
        ("IMBUE_CLOUD", "READY"),
        ("IMBUE_CLOUD", "FAILED"),
        ("OWN_STORAGE", "AWAITING_STORAGE"),
        ("NONE", "NONE"),
    ):
        cli = make_fake_imbue_cloud_cli()

        outcome, requests = _supply(
            cli, AgentId.generate(), httpx2.Response(200, json=workspace_backup_state_body(destination, setup_state))
        )

        assert outcome is BackupStorageSupplyOutcome.NOT_AWAITED, (destination, setup_state)
        assert cli.created_backup_repositories == []
        assert workspace_route_requests(requests) == [READ_BACKUP_STATE_ROUTE]


# this tests: IF the plan is full and deleting one destroyed workspace's backup makes room
# THEN: room is freed once, the connector is asked again, and the workspace is handed the storage
def test_room_is_freed_once_when_the_plan_is_full() -> None:
    cli = QuotaThenSuccessCli(connector_url=FAKE_CONNECTOR_URL, quota_failures=1)
    evictions: list[str] = []

    outcome, requests = _supply(cli, AgentId.generate(), _AWAITING_STORAGE, evictions=evictions)

    assert outcome is BackupStorageSupplyOutcome.SUPPLIED
    assert evictions == ["evicted"]
    assert cli.attempt_count == 2
    assert workspace_route_requests(requests) == [READ_BACKUP_STATE_ROUTE, WRITE_BACKUP_DESTINATION_ROUTE]


# this tests: IF the plan is full and nothing is left to free
# THEN: the workspace is left awaiting storage, and nothing is written into it
def test_a_plan_with_nothing_left_to_free_leaves_the_workspace_awaiting() -> None:
    cli = QuotaThenSuccessCli(connector_url=FAKE_CONNECTOR_URL, quota_failures=99)
    evictions: list[str] = []

    outcome, requests = _supply(cli, AgentId.generate(), _AWAITING_STORAGE, evictions=evictions, is_room_freed=False)

    assert outcome is BackupStorageSupplyOutcome.NO_ROOM
    assert evictions == ["evicted"]
    assert workspace_route_requests(requests) == [READ_BACKUP_STATE_ROUTE]


# this tests: IF freeing room fails on this computer's own files
# THEN: the workspace is left awaiting storage, with nothing raised for the create to fail on
def test_room_that_cannot_be_freed_for_a_fault_of_this_computers_leaves_the_workspace_awaiting() -> None:
    cli = QuotaThenSuccessCli(connector_url=FAKE_CONNECTOR_URL, quota_failures=1)
    evictions: list[str] = []

    outcome, requests = _supply(
        cli,
        AgentId.generate(),
        _AWAITING_STORAGE,
        evictions=evictions,
        eviction_error=PermissionError("backup_envs is read-only"),
    )

    assert outcome is BackupStorageSupplyOutcome.NOT_ISSUED
    assert evictions == ["evicted"]
    assert workspace_route_requests(requests) == [READ_BACKUP_STATE_ROUTE]


# this tests: IF the connector cannot reach the backup store
# THEN: the workspace is left awaiting storage, with nothing raised for the create to fail on
def test_a_store_that_cannot_be_reached_leaves_the_workspace_awaiting() -> None:
    agent_id = AgentId.generate()
    cli = UnreachableBackupStoreCli(connector_url=FAKE_CONNECTOR_URL)

    outcome, requests = _supply(cli, agent_id, _AWAITING_STORAGE)

    assert outcome is BackupStorageSupplyOutcome.NOT_ISSUED
    assert cli.created_backup_repositories == [str(agent_id)]
    assert workspace_route_requests(requests) == [READ_BACKUP_STATE_ROUTE]


# this tests: IF the workspace refuses the storage, or fails while taking it
# THEN: the outcome says it was not taken, and the supply raises nothing
def test_a_workspace_that_does_not_take_the_storage_is_left_awaiting() -> None:
    for written in (
        httpx2.Response(
            409,
            json={
                "detail": "A restore is running.",
                "code": "BACKUP_OPERATION_RUNNING",
                "lease": {"holder": "restore", "taken_at": 1.0, "expires_at": 2.0},
            },
        ),
        httpx2.Response(500, json={"detail": "could not write", "code": "WRITE_FAILED"}),
        httpx2.ConnectError("the workspace went away"),
    ):
        outcome, _requests = _supply(make_fake_imbue_cloud_cli(), AgentId.generate(), _AWAITING_STORAGE, written)

        assert outcome is BackupStorageSupplyOutcome.NOT_TAKEN


# this tests: IF the workspace's backup state cannot be read
# THEN: the connector is not asked, since nothing says the workspace awaits storage
def test_the_connector_is_not_asked_when_the_backup_state_cannot_be_read() -> None:
    for state in (httpx2.Response(500, json={"detail": "boom", "code": "FAILED"}), httpx2.ConnectError("gone")):
        cli = make_fake_imbue_cloud_cli()

        outcome, _requests = _supply(cli, AgentId.generate(), state)

        assert outcome is BackupStorageSupplyOutcome.NOT_TAKEN
        assert cli.created_backup_repositories == []
