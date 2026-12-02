from pathlib import Path

from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import TEST_CLOUD_PROVIDER_NAME
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_resolver_with_labelled_cloud_workspace
from imbue.minds.desktop_client.conftest import plant_cloud_workspace_record
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import record_provider_discovery_error
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import too_new_workspace_routes_client
from imbue.minds.desktop_client.workspace_color_writes import WorkspaceColorWrites
from imbue.minds.desktop_client.workspace_label_follow import write_records_to_labels
from imbue.minds.desktop_client.workspace_record_store import WorkspaceRecordStore
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.utils.testing import capture_loguru

_EMAIL = "alice@example.com"
_USER_ID = "0f8fad5bd9cb469fa16570867728950e"


def _store_with_record(
    tmp_path: Path, cli: FakeImbueCloudCli, agent_id: AgentId, display_name: str, color: str | None
) -> WorkspaceRecordStore:
    """A device that has read a record another client wrote for ``agent_id``."""
    plant_cloud_workspace_record(cli, _EMAIL, agent_id, display_name=display_name, color=color)
    store = WorkspaceRecordStore(
        paths=InstallationPaths(data_dir=tmp_path),
        cli=cli,
        device_id=device_id_for_test("label-follow-test"),
        device_label="test-laptop",
    )
    store.pull(_USER_ID, _EMAIL)
    return store


def _resolver(
    agent_id: AgentId, host_id: HostId, display_name: str, color: str | None, host_state: HostState
) -> MngrCliBackendResolver:
    resolver = make_resolver_with_labelled_cloud_workspace(agent_id, display_name, color, host_id=host_id)
    resolver.set_host_state_override(host_id, host_state)
    return resolver


def test_a_records_name_and_colour_are_written_to_the_labels_that_differ(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    store = _store_with_record(tmp_path, cli, agent_id, "renamed on the web", "#00ff00")
    resolver = _resolver(agent_id, host_id, "old name", "#ff0000", HostState.RUNNING)
    mngr_caller = RecordingMngrCaller()

    write_records_to_labels(
        store,
        [_USER_ID],
        mngr_caller=mngr_caller,
        backend_resolver=resolver,
        color_writes=WorkspaceColorWrites(),
        workspace_routes=None,
    )

    # The labels alone are written: nothing renames the host.
    assert mngr_caller.calls == [
        [
            "label",
            f"{agent_id}@{host_id}.{TEST_CLOUD_PROVIDER_NAME}",
            "--label",
            "workspace_display_name=renamed on the web",
            "--label",
            "color=#00ff00",
        ]
    ]
    # The resolver answers what was written, so the next pass has nothing to write.
    assert resolver.get_workspace_name(agent_id) == "renamed on the web"
    assert resolver.get_workspace_color(agent_id) == "#00ff00"
    write_records_to_labels(
        store,
        [_USER_ID],
        mngr_caller=mngr_caller,
        backend_resolver=resolver,
        color_writes=WorkspaceColorWrites(),
        workspace_routes=None,
    )
    assert len(mngr_caller.calls) == 1
    # The record is the truth and is left exactly as it was read.
    assert cli.sync_records_by_email[_EMAIL][str(agent_id)]["revision"] == 2


def test_only_the_label_that_differs_is_written(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    agent_id = AgentId.generate()
    host_id = HostId.generate()
    store = _store_with_record(tmp_path, cli, agent_id, "same name", "#00ff00")
    resolver = _resolver(agent_id, host_id, "same name", "#ff0000", HostState.RUNNING)
    mngr_caller = RecordingMngrCaller()

    write_records_to_labels(
        store,
        [_USER_ID],
        mngr_caller=mngr_caller,
        backend_resolver=resolver,
        color_writes=WorkspaceColorWrites(),
        workspace_routes=None,
    )

    assert mngr_caller.calls == [
        ["label", f"{agent_id}@{host_id}.{TEST_CLOUD_PROVIDER_NAME}", "--label", "color=#00ff00"]
    ]


def test_labels_that_agree_with_their_record_are_left_alone(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    agent_id = AgentId.generate()
    store = _store_with_record(tmp_path, cli, agent_id, "same name", "#00ff00")
    resolver = _resolver(agent_id, HostId.generate(), "same name", "#00ff00", HostState.RUNNING)
    mngr_caller = RecordingMngrCaller()

    write_records_to_labels(
        store,
        [_USER_ID],
        mngr_caller=mngr_caller,
        backend_resolver=resolver,
        color_writes=WorkspaceColorWrites(),
        workspace_routes=None,
    )

    assert mngr_caller.calls == []


def test_a_stopped_workspace_is_not_written_to(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    agent_id = AgentId.generate()
    store = _store_with_record(tmp_path, cli, agent_id, "renamed on the web", None)
    resolver = _resolver(agent_id, HostId.generate(), "old name", None, HostState.STOPPED)
    mngr_caller = RecordingMngrCaller()

    write_records_to_labels(
        store,
        [_USER_ID],
        mngr_caller=mngr_caller,
        backend_resolver=resolver,
        color_writes=WorkspaceColorWrites(),
        workspace_routes=None,
    )

    assert mngr_caller.calls == []


def test_a_workspace_too_new_for_this_build_is_not_written_to(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    agent_id = AgentId.generate()
    store = _store_with_record(tmp_path, cli, agent_id, "renamed on the web", "#00ff00")
    resolver = _resolver(agent_id, HostId.generate(), "old name", "#ff0000", HostState.RUNNING)
    mngr_caller = RecordingMngrCaller()
    _, too_new_routes = too_new_workspace_routes_client()

    write_records_to_labels(
        store,
        [_USER_ID],
        mngr_caller=mngr_caller,
        backend_resolver=resolver,
        color_writes=WorkspaceColorWrites(),
        workspace_routes=too_new_routes,
    )

    assert mngr_caller.calls == []
    assert resolver.get_workspace_name(agent_id) == "old name"


def test_a_workspace_this_build_knows_is_written_to_once_it_was_asked(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    agent_id = AgentId.generate()
    store = _store_with_record(tmp_path, cli, agent_id, "renamed on the web", None)
    resolver = _resolver(agent_id, HostId.generate(), "old name", None, HostState.RUNNING)
    mngr_caller = RecordingMngrCaller()
    _, current_forward = routing_workspace_forward({})

    write_records_to_labels(
        store,
        [_USER_ID],
        mngr_caller=mngr_caller,
        backend_resolver=resolver,
        color_writes=WorkspaceColorWrites(),
        workspace_routes=make_fake_workspace_routes_client(current_forward),
    )

    assert len(mngr_caller.calls) == 1
    assert resolver.get_workspace_name(agent_id) == "renamed on the web"


def test_a_workspace_whose_provider_failed_its_latest_poll_is_not_written_to(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    agent_id = AgentId.generate()
    store = _store_with_record(tmp_path, cli, agent_id, "renamed on the web", None)
    resolver = _resolver(agent_id, HostId.generate(), "old name", None, HostState.RUNNING)
    record_provider_discovery_error(resolver, TEST_CLOUD_PROVIDER_NAME, "the connector could not be reached")
    # The last good view still lists the workspace, with the label that differs.
    assert len(store.list_label_corrections(_USER_ID, resolver)) == 1
    mngr_caller = RecordingMngrCaller()

    write_records_to_labels(
        store,
        [_USER_ID],
        mngr_caller=mngr_caller,
        backend_resolver=resolver,
        color_writes=WorkspaceColorWrites(),
        workspace_routes=None,
    )

    assert mngr_caller.calls == []


def test_a_label_write_that_fails_is_tried_again_on_the_next_pass(tmp_path: Path) -> None:
    cli = make_fake_imbue_cloud_cli()
    agent_id = AgentId.generate()
    store = _store_with_record(tmp_path, cli, agent_id, "renamed on the web", None)
    resolver = _resolver(agent_id, HostId.generate(), "old name", None, HostState.RUNNING)
    failing_caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="host unreachable"))
    writes = WorkspaceColorWrites()

    with capture_loguru(level="WARNING") as log_output:
        write_records_to_labels(
            store,
            [_USER_ID],
            mngr_caller=failing_caller,
            backend_resolver=resolver,
            color_writes=writes,
            workspace_routes=None,
        )
    assert f"Deferred the labels of {agent_id} that follow its record: host unreachable" in log_output.getvalue()
    assert resolver.get_workspace_name(agent_id) == "old name"
    working_caller = RecordingMngrCaller()
    write_records_to_labels(
        store,
        [_USER_ID],
        mngr_caller=working_caller,
        backend_resolver=resolver,
        color_writes=writes,
        workspace_routes=None,
    )

    assert len(failing_caller.calls) == 1
    assert len(working_caller.calls) == 1
    assert resolver.get_workspace_name(agent_id) == "renamed on the web"
