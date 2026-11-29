from datetime import datetime
from datetime import timedelta
from datetime import timezone

from imbue.imbue_common.model_update import to_update
from imbue.minds.desktop_client.agent_creator import AgentCreateAttemptInfo
from imbue.minds.desktop_client.agent_creator import AgentCreateAttemptStatus
from imbue.minds.desktop_client.agent_creator import CreateAttemptErrorKind
from imbue.minds.desktop_client.create_attempt_rows import CreateAttemptRowKind
from imbue.minds.desktop_client.create_attempt_rows import OwnerActiveWorkspace
from imbue.minds.desktop_client.create_attempt_rows import derive_create_attempt_rows
from imbue.minds.desktop_client.create_attempt_rows import derive_settling_create_owners
from imbue.minds.desktop_client.create_attempt_rows import is_first_workspace_of_owner
from imbue.minds.desktop_client.create_attempt_rows import is_host_being_created
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRecord
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRequest
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptState
from imbue.minds.primitives import CreateAttemptId
from imbue.minds.primitives import LaunchMode
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId


def _live_info(
    status: AgentCreateAttemptStatus,
    *,
    create_attempt_id: CreateAttemptId | None = None,
    host_name: str = "my-workspace",
    agent_id: AgentId | None = None,
    error: str | None = None,
) -> AgentCreateAttemptInfo:
    return AgentCreateAttemptInfo(
        create_attempt_id=create_attempt_id if create_attempt_id is not None else CreateAttemptId(),
        agent_id=agent_id,
        status=status,
        launch_mode=LaunchMode.LIMA,
        host_name=host_name,
        provider_instance_name="lima",
        error=error,
        error_kind=CreateAttemptErrorKind.GITHUB_AUTH_REQUIRED if error is not None else None,
    )


def _record(
    create_attempt_id: str,
    state: PendingCreateAttemptState,
    *,
    host_name: str = "my-workspace",
    display_name: str = "My Machine",
    agent_id: str | None = None,
    host_id: str | None = None,
    error: str | None = None,
    created_at: datetime | None = None,
) -> PendingCreateAttemptRecord:
    effective_created_at = created_at if created_at is not None else datetime.now(timezone.utc)
    return PendingCreateAttemptRecord(
        create_attempt_id=create_attempt_id,
        state=state,
        provider_instance_name="lima",
        created_at=effective_created_at,
        updated_at=effective_created_at,
        agent_id=agent_id,
        host_id=host_id,
        error=error,
        request=PendingCreateAttemptRequest(
            repo_source="https://example.com/repo.git",
            host_name=host_name,
            display_name=display_name,
            launch_mode=LaunchMode.LIMA,
            account_email="owner@example.com",
            color="#a1b2c3",
        ),
    )


def test_live_non_terminal_create_attempt_derives_a_creating_row() -> None:
    info = _live_info(AgentCreateAttemptStatus.CREATING_WORKSPACE)
    rows = derive_create_attempt_rows([info], [], frozenset())
    assert [row.kind for row in rows] == [CreateAttemptRowKind.CREATING]
    assert rows[0].create_attempt_id == str(info.create_attempt_id)
    assert rows[0].display_name == "my-workspace"
    assert rows[0].provider_instance_name == "lima"


def test_live_create_attempt_prefers_the_record_display_name_and_color() -> None:
    info = _live_info(AgentCreateAttemptStatus.CLONING_REPO)
    record = _record(str(info.create_attempt_id), PendingCreateAttemptState.IN_FLIGHT)
    rows = derive_create_attempt_rows([info], [record], frozenset())
    assert rows[0].display_name == "My Machine"
    assert rows[0].color == "#a1b2c3"
    assert rows[0].account_email == "owner@example.com"


def test_live_failed_create_attempt_derives_a_failed_row_with_its_error() -> None:
    info = _live_info(AgentCreateAttemptStatus.FAILED, error="clone exploded")
    rows = derive_create_attempt_rows([info], [], frozenset())
    assert rows[0].kind is CreateAttemptRowKind.FAILED
    assert rows[0].error == "clone exploded"
    assert rows[0].error_kind == "GITHUB_AUTH_REQUIRED"


def test_live_done_create_attempt_keeps_a_creating_row_until_discovery_confirms() -> None:
    agent_id = AgentId()
    info = _live_info(AgentCreateAttemptStatus.DONE, agent_id=agent_id)
    record = _record(str(info.create_attempt_id), PendingCreateAttemptState.DONE, agent_id=str(agent_id))

    # Discovery has not confirmed the workspace yet: the row stays (no flicker).
    rows_before = derive_create_attempt_rows([info], [record], frozenset())
    assert [row.kind for row in rows_before] == [CreateAttemptRowKind.CREATING]

    # Once the agent id appears in a snapshot, the real workspace row takes over.
    rows_after = derive_create_attempt_rows([info], [record], frozenset({str(agent_id)}))
    assert rows_after == []


def test_live_done_create_attempt_without_a_record_produces_no_row() -> None:
    info = _live_info(AgentCreateAttemptStatus.DONE, agent_id=AgentId())
    assert derive_create_attempt_rows([info], [], frozenset()) == []


def test_record_without_live_create_attempt_derives_interrupted_or_failed() -> None:
    interrupted = _record("create-attempt-" + "a" * 32, PendingCreateAttemptState.IN_FLIGHT)
    failed = _record("create-attempt-" + "b" * 32, PendingCreateAttemptState.FAILED, error="boom")
    rows = derive_create_attempt_rows([], [interrupted, failed], frozenset())
    kind_by_id = {row.create_attempt_id: row.kind for row in rows}
    assert kind_by_id[interrupted.create_attempt_id] is CreateAttemptRowKind.INTERRUPTED
    assert kind_by_id[failed.create_attempt_id] is CreateAttemptRowKind.FAILED
    failed_row = next(row for row in rows if row.create_attempt_id == failed.create_attempt_id)
    assert failed_row.error == "boom"


def test_a_record_of_a_create_that_failed_after_its_machine_was_made_produces_no_row_once_no_live_attempt_is_behind_it() -> (
    None
):
    record = _record(
        "create-attempt-" + "e" * 32,
        PendingCreateAttemptState.FAILED,
        agent_id=str(AgentId()),
        host_id=str(HostId.generate()),
        error="The new workspace did not take the settings it was created with.",
    )
    assert derive_create_attempt_rows([], [record], frozenset()) == []


def test_done_record_without_live_create_attempt_produces_no_row() -> None:
    record = _record("create-attempt-" + "c" * 32, PendingCreateAttemptState.DONE, agent_id=str(AgentId()))
    assert derive_create_attempt_rows([], [record], frozenset()) == []


def test_record_whose_agent_is_discovered_produces_no_row() -> None:
    agent_id = AgentId()
    record = _record("create-attempt-" + "d" * 32, PendingCreateAttemptState.IN_FLIGHT, agent_id=str(agent_id))
    assert derive_create_attempt_rows([], [record], frozenset({str(agent_id)})) == []


def test_live_create_attempt_wins_over_its_own_record() -> None:
    info = _live_info(AgentCreateAttemptStatus.WAITING_FOR_READY)
    # The record still says IN_FLIGHT; the live view must not duplicate the row.
    record = _record(str(info.create_attempt_id), PendingCreateAttemptState.IN_FLIGHT)
    rows = derive_create_attempt_rows([info], [record], frozenset())
    assert len(rows) == 1
    assert rows[0].kind is CreateAttemptRowKind.CREATING


def test_record_only_rows_sort_oldest_first() -> None:
    now = datetime.now(timezone.utc)
    newer = _record("create-attempt-" + "e" * 32, PendingCreateAttemptState.IN_FLIGHT, created_at=now)
    older = _record(
        "create-attempt-" + "f" * 32, PendingCreateAttemptState.FAILED, created_at=now - timedelta(hours=2)
    )
    rows = derive_create_attempt_rows([], [newer, older], frozenset())
    assert [row.create_attempt_id for row in rows] == [older.create_attempt_id, newer.create_attempt_id]


def test_is_host_being_created_matches_a_creating_row_on_its_provider_ignoring_case() -> None:
    rows = derive_create_attempt_rows(
        [_live_info(AgentCreateAttemptStatus.CREATING_WORKSPACE, host_name="Workspace-1")], [], frozenset()
    )

    assert is_host_being_created(rows, "lima", "workspace-1")


def test_is_host_being_created_ignores_another_provider_and_another_host_name() -> None:
    rows = derive_create_attempt_rows(
        [_live_info(AgentCreateAttemptStatus.CREATING_WORKSPACE, host_name="workspace-1")], [], frozenset()
    )

    assert not is_host_being_created(rows, "docker", "workspace-1")
    assert not is_host_being_created(rows, "lima", "workspace-2")
    assert not is_host_being_created([], "lima", "workspace-1")


def test_is_host_being_created_ignores_failed_and_interrupted_rows() -> None:
    failed_rows = derive_create_attempt_rows(
        [_live_info(AgentCreateAttemptStatus.FAILED, host_name="workspace-1", error="boom")], [], frozenset()
    )
    interrupted_rows = derive_create_attempt_rows(
        [],
        [_record("create-attempt-interrupted-70412", PendingCreateAttemptState.IN_FLIGHT, host_name="workspace-1")],
        frozenset(),
    )

    assert [row.kind for row in failed_rows] == [CreateAttemptRowKind.FAILED]
    assert [row.kind for row in interrupted_rows] == [CreateAttemptRowKind.INTERRUPTED]
    assert not is_host_being_created(failed_rows, "lima", "workspace-1")
    assert not is_host_being_created(interrupted_rows, "lima", "workspace-1")


def _owned_record(
    create_attempt_id: CreateAttemptId, state: PendingCreateAttemptState, account_id: str
) -> PendingCreateAttemptRecord:
    record = _record(str(create_attempt_id), state)
    return record.model_copy_update(
        to_update(
            record.field_ref().request,
            record.request.model_copy_update(to_update(record.request.field_ref().account_id, account_id)),
        )
    )


def test_settling_create_owners_name_the_account_of_an_unfailed_create_whose_agent_id_is_known() -> None:
    """A running or just-done create names its account; a failed one, one with no agent id yet, and a private one do not."""
    waiting_id, done_id, failed_id, early_id, private_id = (CreateAttemptId() for _ in range(5))
    waiting_agent, done_agent, failed_agent, private_agent = (AgentId.generate() for _ in range(4))
    live_infos = [
        _live_info(AgentCreateAttemptStatus.WAITING_FOR_READY, create_attempt_id=waiting_id, agent_id=waiting_agent),
        _live_info(AgentCreateAttemptStatus.DONE, create_attempt_id=done_id, agent_id=done_agent),
        _live_info(AgentCreateAttemptStatus.FAILED, create_attempt_id=failed_id, agent_id=failed_agent, error="boom"),
        _live_info(AgentCreateAttemptStatus.CLONING_REPO, create_attempt_id=early_id, agent_id=None),
        _live_info(AgentCreateAttemptStatus.WAITING_FOR_READY, create_attempt_id=private_id, agent_id=private_agent),
    ]
    records = [
        _owned_record(waiting_id, PendingCreateAttemptState.IN_FLIGHT, "user-1"),
        _owned_record(done_id, PendingCreateAttemptState.DONE, "user-1"),
        _owned_record(failed_id, PendingCreateAttemptState.FAILED, "user-1"),
        _owned_record(early_id, PendingCreateAttemptState.IN_FLIGHT, "user-1"),
        _record(str(private_id), PendingCreateAttemptState.IN_FLIGHT),
    ]

    owners = derive_settling_create_owners(live_infos, records)

    assert list(owners) == [str(waiting_agent), str(done_agent)]
    assert {(owner.account_id, owner.account_email) for owner in owners.values()} == {("user-1", "owner@example.com")}


def _owner_workspace(agent_id: str, host_name: str, provider_instance_name: str = "lima") -> OwnerActiveWorkspace:
    return OwnerActiveWorkspace(agent_id=agent_id, provider_instance_name=provider_instance_name, host_name=host_name)


def test_an_owner_with_no_active_workspace_is_creating_its_first() -> None:
    assert is_first_workspace_of_owner(
        (), attempt_agent_id=None, attempt_provider_instance_name="lima", attempt_host_name="my-workspace"
    )


def test_an_owner_with_another_active_workspace_is_not_creating_its_first() -> None:
    workspaces = (_owner_workspace("agent-earlier", "an-earlier-workspace"),)

    assert not is_first_workspace_of_owner(
        workspaces, attempt_agent_id=None, attempt_provider_instance_name="lima", attempt_host_name="my-workspace"
    )
    assert not is_first_workspace_of_owner(
        workspaces,
        attempt_agent_id="agent-own",
        attempt_provider_instance_name="lima",
        attempt_host_name="my-workspace",
    )


def test_the_attempts_own_workspace_is_not_another_one_once_its_agent_id_is_known() -> None:
    """The finished workspace carries the display name the user gave it, so only the agent id says it is the attempt's."""
    own = _owner_workspace("agent-own", "My Workspace!")

    assert is_first_workspace_of_owner(
        (own,), attempt_agent_id="agent-own", attempt_provider_instance_name="lima", attempt_host_name="my-workspace"
    )
    assert not is_first_workspace_of_owner(
        (own, _owner_workspace("agent-earlier", "an-earlier-workspace")),
        attempt_agent_id="agent-own",
        attempt_provider_instance_name="lima",
        attempt_host_name="my-workspace",
    )


def test_before_its_agent_id_is_known_the_attempts_workspace_is_the_host_it_is_building() -> None:
    """The connector writes a cloud workspace's record at lease time, before ``mngr create`` returns the agent id."""
    leased = _owner_workspace("agent-leased", "My-Workspace", provider_instance_name="imbue_cloud_user-1")

    assert is_first_workspace_of_owner(
        (leased,),
        attempt_agent_id=None,
        attempt_provider_instance_name="imbue_cloud_user-1",
        attempt_host_name="my-workspace",
    )
    # The same name on another provider is some other workspace.
    assert not is_first_workspace_of_owner(
        (leased,), attempt_agent_id=None, attempt_provider_instance_name="lima", attempt_host_name="my-workspace"
    )


def test_a_workspace_that_shares_the_attempts_host_name_is_another_one_once_the_agent_id_says_so() -> None:
    renamed_earlier = _owner_workspace("agent-earlier", "my-workspace")

    assert not is_first_workspace_of_owner(
        (renamed_earlier,),
        attempt_agent_id="agent-own",
        attempt_provider_instance_name="lima",
        attempt_host_name="my-workspace",
    )
