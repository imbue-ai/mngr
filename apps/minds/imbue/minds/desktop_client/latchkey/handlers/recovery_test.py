from pathlib import Path

from imbue.imbue_common.model_update import to_update
from imbue.minds.desktop_client.latchkey.handlers.recovery import maybe_recover_host_permissions
from imbue.minds.desktop_client.latchkey.pending_requests import host_of_policy_path
from imbue.minds.desktop_client.latchkey.testing import link_permissions_handle_to_host
from imbue.minds.desktop_client.testing import DistinctWorkspacesResolver
from imbue.minds.desktop_client.testing import WorkspaceOnOwnHost
from imbue.minds.desktop_client.testing import create_file_sharing_permission_request
from imbue.mngr.primitives import AgentId
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.testing import make_full_fake_latchkey


def test_a_request_naming_another_hosts_agent_does_not_hand_that_host_the_filing_workspaces_handle(
    tmp_path: Path,
) -> None:
    latchkey = make_full_fake_latchkey(tmp_path / "latchkey")
    filer = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="filer-ws", accent="#1f7a4d")
    # A workspace this computer keeps no policy for, as one it did not create.
    named = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="named-ws", accent="#a13d63")
    handle = link_permissions_handle_to_host(latchkey.plugin_data_dir, filer.host_id)
    unfiled = create_file_sharing_permission_request(
        agent_id=str(named.agent_ids[0]), path="/home/user/notes", access="READ", rationale="r"
    )
    request = unfiled.model_copy_update(to_update(unfiled.field_ref().target, str(handle)))

    maybe_recover_host_permissions(
        latchkey, DistinctWorkspacesResolver(url_by_agent_and_service={}, workspaces=(filer, named)), request
    )

    assert host_of_policy_path(latchkey.plugin_data_dir, handle) == filer.host_id
    assert not permissions_path_for_host(latchkey.plugin_data_dir, named.host_id).exists()
