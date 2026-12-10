import json
from pathlib import Path

import pytest

from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import associate_hosted_workspace
from imbue.minds.desktop_client.conftest import make_agents_json
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_resolver_with_data
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.share_materials_injection import ShareStateReader
from imbue.minds.desktop_client.shared_workspaces import clear_materials_of_shares_retired_elsewhere
from imbue.minds.desktop_client.shared_workspaces import hosted_workspace_ids_of_account
from imbue.minds.desktop_client.shared_workspaces import stop_sharing_hosted_workspace
from imbue.minds.desktop_client.sharing_handler import SharingError
from imbue.minds.desktop_client.sharing_handler import SharingFailureReason
from imbue.minds.desktop_client.testing import too_new_workspace_routes_client
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId

_EMAIL = "owner@example.com"
_USER_ID = "11111111-1111-1111-1111-111111111111"


def _signed_in_device(
    tmp_path: Path, agents_json: str
) -> tuple[FakeImbueCloudCli, MultiAccountSessionStore, BackendResolverInterface]:
    """A device with the test account signed in and discovering the workspaces in ``agents_json``."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    store = make_session_store_for_test(tmp_path, cli=cli)
    return cli, store, make_resolver_with_data(agents_json)


def test_a_share_whose_workspace_is_not_here_is_left_to_the_caller(tmp_path: Path) -> None:
    host_id = "host-" + "a" * 32
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_USER_ID, email=_EMAIL)
    cli.add_share(_EMAIL, host_id)
    store = make_session_store_for_test(tmp_path, cli=cli)
    resolver = StaticBackendResolver(url_by_agent_and_service={})

    is_stopped = stop_sharing_hosted_workspace(
        _EMAIL, host_id, cli, store, resolver, None, None, None, ShareStateReader()
    )

    assert is_stopped is False
    assert cli.deleted_share_host_ids == []
    assert hosted_workspace_ids_of_account(_EMAIL, store, resolver) == []


def test_the_hosted_workspaces_of_an_account_are_the_ones_this_device_runs_for_it(tmp_path: Path) -> None:
    own_id, unlinked_id = AgentId.generate(), AgentId.generate()
    _cli, store, resolver = _signed_in_device(tmp_path, make_agents_json(own_id, unlinked_id))
    associate_hosted_workspace(store, own_id, resolver, _USER_ID)

    assert hosted_workspace_ids_of_account(_EMAIL, store, resolver) == [str(own_id)]
    assert hosted_workspace_ids_of_account("someone-else@example.com", store, resolver) == []


def test_stop_sharing_unpublishes_a_workspace_this_device_runs(tmp_path: Path) -> None:
    agent_id = AgentId.generate()
    cli, store, resolver = _signed_in_device(tmp_path, make_agents_json(agent_id))
    host_id = associate_hosted_workspace(store, agent_id, resolver, _USER_ID)
    cli.add_share(_EMAIL, host_id)

    is_stopped = stop_sharing_hosted_workspace(
        _EMAIL, host_id, cli, store, resolver, None, None, None, ShareStateReader()
    )

    assert is_stopped is True
    assert cli.deleted_share_host_ids == [host_id]
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    # The unpublish took the materials out of the workspace before deleting the share.
    assert any(call and call[0] == "exec" and "share.env" in call[2] for call in caller.calls)


def test_the_accounts_share_of_a_hosted_workspace_it_does_not_own_is_left_to_the_caller(
    tmp_path: Path,
) -> None:
    # An unpublish acts for the workspace's own account; with no account
    # associated it would refuse, and the row could never be removed.
    agent_id = AgentId.generate()
    cli, store, resolver = _signed_in_device(tmp_path, make_agents_json(agent_id))
    display_info = resolver.get_agent_display_info(agent_id)
    assert display_info is not None
    host_id = str(display_info.host_id)
    cli.add_share(_EMAIL, host_id)

    is_stopped = stop_sharing_hosted_workspace(
        _EMAIL, host_id, cli, store, resolver, None, None, None, ShareStateReader()
    )

    assert is_stopped is False
    assert cli.deleted_share_host_ids == []
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    assert [call for call in caller.calls if call and call[0] == "exec"] == []


def test_stop_sharing_retires_a_suspended_share_of_a_workspace_this_device_runs(tmp_path: Path) -> None:
    # The page lists a suspended share so its owner can remove it; the hosted
    # path has to delete it too, or the row would outlive every "Stop sharing".
    agent_id = AgentId.generate()
    cli, store, resolver = _signed_in_device(tmp_path, make_agents_json(agent_id))
    host_id = associate_hosted_workspace(store, agent_id, resolver, _USER_ID)
    cli.shares_by_account[_EMAIL] = {host_id: "suspended"}

    is_stopped = stop_sharing_hosted_workspace(
        _EMAIL, host_id, cli, store, resolver, None, None, None, ShareStateReader()
    )

    assert is_stopped is True
    assert cli.deleted_share_host_ids == [host_id]


def test_clear_materials_of_shares_retired_elsewhere_acts_only_on_hosted_workspaces_the_connector_confirms(
    tmp_path: Path,
) -> None:
    retired_agent_id = AgentId.generate()
    still_shared_agent_id = AgentId.generate()
    # Two workspaces on two machines (the canned agents JSON would put them on one).
    cli, store, resolver = _signed_in_device(
        tmp_path,
        json.dumps(
            {
                "agents": [
                    {"id": str(agent_id), "labels": {"is_primary": "true"}, "host": {"id": str(HostId.generate())}}
                    for agent_id in (retired_agent_id, still_shared_agent_id)
                ]
            }
        ),
    )
    still_shared_info = resolver.get_agent_display_info(still_shared_agent_id)
    assert still_shared_info is not None
    host_id = str(still_shared_info.host_id)
    # The pass says both dropped out of the shared set; the connector still holds the second one's share.
    cli.add_share(_EMAIL, host_id)

    cleared = clear_materials_of_shares_retired_elsewhere(
        {_USER_ID: [str(retired_agent_id), str(still_shared_agent_id), str(AgentId.generate())]},
        cli,
        store,
        resolver,
    )

    assert cleared == [str(retired_agent_id)]
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    exec_commands = [call[2] for call in caller.calls if call and call[0] == "exec"]
    assert len(exec_commands) == 1 and "share.env" in exec_commands[0]


def test_clear_materials_of_shares_retired_elsewhere_does_not_count_a_workspace_whose_exec_failed(
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    cli, store, resolver = _signed_in_device(tmp_path, make_agents_json(agent_id))
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = MngrCallResult(returncode=1, stderr="container is not running")

    cleared = clear_materials_of_shares_retired_elsewhere({_USER_ID: [str(agent_id)]}, cli, store, resolver)

    # The connector confirmed the share is gone, so the removal was attempted, but a failed exec is not a clear.
    assert len([call for call in caller.calls if call and call[0] == "exec"]) == 1
    assert cleared == []


def test_clear_materials_of_shares_retired_elsewhere_leaves_everything_when_the_connector_is_unreachable(
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    cli, store, resolver = _signed_in_device(tmp_path, make_agents_json(agent_id))
    cli.is_share_lookup_failing = True

    cleared = clear_materials_of_shares_retired_elsewhere({_USER_ID: [str(agent_id)]}, cli, store, resolver)

    assert cleared == []
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    assert [call for call in caller.calls if call and call[0] == "exec"] == []


def test_stop_sharing_refuses_a_hosted_workspace_that_is_too_new_and_leaves_its_share(
    tmp_path: Path,
) -> None:
    agent_id = AgentId.generate()
    cli, store, resolver = _signed_in_device(tmp_path, make_agents_json(agent_id))
    host_id = associate_hosted_workspace(store, agent_id, resolver, _USER_ID)
    cli.add_share(_EMAIL, host_id)
    requests, too_new_routes = too_new_workspace_routes_client()

    with pytest.raises(SharingError) as raised:
        stop_sharing_hosted_workspace(
            _EMAIL, host_id, cli, store, resolver, None, None, too_new_routes, ShareStateReader()
        )

    assert raised.value.reason is SharingFailureReason.NEWER_WORKSPACE
    assert str(raised.value) == NEWER_WORKSPACE_SENTENCE
    assert cli.deleted_share_host_ids == []
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    assert caller.calls == []
    assert workspace_route_requests(requests) == []


def test_the_materials_of_a_retired_share_are_left_in_a_workspace_that_is_too_new(tmp_path: Path) -> None:
    agent_id = AgentId.generate()
    cli, store, resolver = _signed_in_device(tmp_path, make_agents_json(agent_id))
    requests, too_new_routes = too_new_workspace_routes_client()

    cleared = clear_materials_of_shares_retired_elsewhere(
        {_USER_ID: [str(agent_id)]}, cli, store, resolver, too_new_routes
    )

    assert cleared == []
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    assert caller.calls == []
    assert workspace_route_requests(requests) == []
