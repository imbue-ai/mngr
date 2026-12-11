import json
from pathlib import Path
from typing import cast

import pytest
from flask.testing import FlaskClient
from pydantic import JsonValue
from pydantic import SecretStr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_shared_with_me_store_for_test
from imbue.minds.desktop_client.latchkey.local_doorway import LocalDoorway
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_state import STUDIO_API_PERMISSION_PREFIXES
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import DoorwayAnswer
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import DoorwayMachine
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import build_operator_over_one_machine
from imbue.minds.desktop_client.latchkey.permission_overview import SELF_SCOPE
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FakeLatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.latchkey.testing import OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
from imbue.minds.desktop_client.latchkey.testing import build_latchkey_access
from imbue.minds.desktop_client.latchkey.testing import build_local_doorway_for_test
from imbue.minds.desktop_client.latchkey.testing import read_desktop_egress_rules_copy
from imbue.minds.desktop_client.mock_machine_operator_test import RecordingMachineOperator
from imbue.minds.desktop_client.mock_machine_operator_test import build_machine_operator_over
from imbue.minds.desktop_client.mock_machine_operator_test import build_recording_machine_operator
from imbue.minds.desktop_client.testing import device_id_for_test
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.baseline_permissions import PERM_PERMISSION_REQUESTS_CHANGED
from imbue.mngr_latchkey.computer_policy import has_taken_over_computer_policy
from imbue.mngr_latchkey.computer_policy import take_over_computer_policy
from imbue.mngr_latchkey.desktop_egress import DesktopEgressRoute
from imbue.mngr_latchkey.desktop_egress import list_desktop_egress_grants
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_OWNER_PATH_PREFIX
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import load_permissions
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import save_permissions

_DEVICE_ID = "device-2b9d64"
_OTHER_DEVICE_ID = "device-7c41aa"
_ACCOUNT = "alice@example.com"


def _latchkey(tmp_path: Path) -> FakeAccountsLatchkey:
    return FakeAccountsLatchkey(
        latchkey_directory=tmp_path / "latchkey",
        latchkey_binary="/nonexistent",
        accounts_by_service={"slack": [_ACCOUNT]},
    )


def _client(
    tmp_path: Path,
    latchkey: FakeAccountsLatchkey,
    agent_id: AgentId,
    host_id: HostId,
    machine_operator: MachineOperator | None = None,
    device_id: str = _DEVICE_ID,
    is_authenticated: bool = True,
    local_doorway: LocalDoorway | None = None,
) -> FlaskClient:
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "app",
        is_authenticated=is_authenticated,
        backend_resolver=FixedHostBackendResolver(
            url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
        ),
        # The gateway mints a file-sharing grant for the computer it runs on, which is the one the app is on.
        latchkey_access=build_latchkey_access(
            tmp_path, latchkey, gateway_client=FakeLatchkeyGatewayClient(local_device_id=device_id)
        ),
        machine_operator=machine_operator,
        device_id=device_id,
        local_doorway=local_doorway,
        # As the app is built: its gate reads every request's body before the handler does.
        shared_with_me_store=make_shared_with_me_store_for_test(tmp_path / "shared", None),
    )
    return client


def _route(agent_id: AgentId, path: str) -> str:
    return f"/ui/api/workspaces/{agent_id}/machine/{path}"


def _granted_own_permissions(latchkey: FakeAccountsLatchkey, host_id: HostId) -> list[str]:
    config = load_permissions(permissions_path_for_host(latchkey.plugin_data_dir, host_id))
    return [name for rule in config.rules for name in rule.get(SELF_SCOPE, [])]


def _remote_operator(latchkey: FakeAccountsLatchkey, agent_id: AgentId, host_id: HostId) -> RecordingMachineOperator:
    """An operator that places the workspace on a machine of its own, and records what it is asked to carry there."""
    store_machine_encryption_key(latchkey.plugin_data_dir, host_id, SecretStr("machine-key-2208"))
    return build_recording_machine_operator(
        latchkey,
        backend_resolver=FixedHostBackendResolver(
            url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
        ),
    )


def test_sharing_a_path_grants_it_for_this_computer_and_answers_the_snapshot(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "WRITE"}
    )

    assert response.status_code == 200
    name = f"minds-file-server-write-{_DEVICE_ID}:/home/me/notes"
    assert response.get_json()["snapshot"]["own_permissions"] == [
        {"name": name, "is_granted": True, "is_defined": True}
    ]
    assert _granted_own_permissions(latchkey, host_id) == [name]


def test_narrowing_a_shared_path_to_reading_takes_the_wider_grant_away(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(tmp_path, latchkey, agent_id, host_id)
    client.post(_route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "WRITE"})

    response = client.post(
        _route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "READ"}
    )

    assert response.status_code == 200
    assert _granted_own_permissions(latchkey, host_id) == [f"minds-file-server-read-{_DEVICE_ID}:/home/me/notes"]


def test_sharing_a_path_reads_the_machine_first_and_pushes_the_grant_to_it(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    operator = _remote_operator(latchkey, agent_id, host_id)
    client = _client(tmp_path, latchkey, agent_id, host_id, machine_operator=operator)

    response = client.post(
        _route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "READ"}
    )

    assert response.status_code == 200
    assert operator.refreshed_agent_ids == [str(agent_id)]
    assert operator.pushed_agent_ids == [str(agent_id)]


def test_a_write_by_this_computers_own_path_answers_no_snapshot_for_a_machine_whose_doorway_answers_its_own(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    operator = _remote_operator(latchkey, agent_id, host_id)
    record_operations_named_by_machine(latchkey.plugin_data_dir, host_id, frozenset({"snapshot", "policy.grant"}))
    client = _client(tmp_path, latchkey, agent_id, host_id, machine_operator=operator)

    response = client.post(
        _route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "READ"}
    )

    assert response.status_code == 200
    assert response.get_json() == {"snapshot": None, "own_permissions": None}
    assert operator.pushed_agent_ids == [str(agent_id)]


@pytest.mark.parametrize("is_this_computer_running_a_doorway", [True, False])
def test_a_write_for_a_workspace_on_this_computer_answers_the_snapshot_only_where_no_doorway_answers_it(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, is_this_computer_running_a_doorway: bool
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    resolver = FixedHostBackendResolver(
        url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
    )
    client = _client(
        tmp_path,
        latchkey,
        agent_id,
        host_id,
        machine_operator=build_machine_operator_over(latchkey, resolver),
        local_doorway=(
            build_local_doorway_for_test(tmp_path, root_concurrency_group, "doorway")
            if is_this_computer_running_a_doorway
            else None
        ),
    )

    response = client.post(
        _route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "READ"}
    )

    assert response.status_code == 200
    name = f"minds-file-server-read-{_DEVICE_ID}:/home/me/notes"
    assert _granted_own_permissions(latchkey, host_id) == [name]
    answered = response.get_json()
    if is_this_computer_running_a_doorway:
        # The page reads the workspace's state from the doorway, and reads it again after the write.
        assert answered == {"snapshot": None, "own_permissions": None}
    else:
        assert answered["own_permissions"] is None
        assert answered["snapshot"]["own_permissions"] == [{"name": name, "is_granted": True, "is_defined": True}]


def test_sharing_a_path_from_a_computer_with_no_device_id_is_refused(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id, device_id="")

    response = client.post(
        _route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "READ"}
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"


def test_sharing_a_path_this_computers_gateway_refuses_is_a_bad_request(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(_route(agent_id, "device-grants/share-path"), json={"path": "notes", "access": "READ"})

    assert response.status_code == 400
    answered = response.get_json()
    assert answered["code"] == "BAD_REQUEST"
    assert "must be absolute" in answered["detail"]
    assert not permissions_path_for_host(latchkey.plugin_data_dir, host_id).exists()


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("device-grants/share-path", {"path": "", "access": "READ"}),
        ("device-grants/stop-sharing-path", {"path": ""}),
    ],
)
def test_an_empty_path_is_a_bad_request(tmp_path: Path, path: str, body: dict[str, JsonValue]) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(_route(agent_id, path), json=body)

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert not permissions_path_for_host(latchkey.plugin_data_dir, host_id).exists()


def test_stopping_to_share_a_path_takes_both_accesses_away(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(tmp_path, latchkey, agent_id, host_id)
    client.post(_route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "WRITE"})

    response = client.post(_route(agent_id, "device-grants/stop-sharing-path"), json={"path": "/home/me/notes"})

    assert response.status_code == 200
    assert _granted_own_permissions(latchkey, host_id) == []
    # The definition stays, which is what lets the page offer to share the path again.
    assert response.get_json()["snapshot"]["own_permissions"] == [
        {"name": f"minds-file-server-write-{_DEVICE_ID}:/home/me/notes", "is_granted": False, "is_defined": True}
    ]


def test_an_own_permission_is_turned_off_and_back_on_while_the_policy_defines_it(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    save_permissions(
        permissions_path_for_host(latchkey.plugin_data_dir, host_id),
        LatchkeyPermissionsConfig(
            rules=({SELF_SCOPE: ["minds-api-proxy-per-agent", "minds-workspaces-read"]},),
            schemas={"minds-workspaces-read": {"type": "object"}},
        ),
    )
    client = _client(tmp_path, latchkey, agent_id, host_id)
    route = _route(agent_id, "device-grants/set-own-permission")

    turned_off = client.post(route, json={"permission": "minds-workspaces-read", "is_enabled": False})
    assert turned_off.status_code == 200
    # A name this route does not own stays on the rule.
    assert _granted_own_permissions(latchkey, host_id) == ["minds-api-proxy-per-agent"]

    turned_on = client.post(route, json={"permission": "minds-workspaces-read", "is_enabled": True})
    assert turned_on.status_code == 200
    assert _granted_own_permissions(latchkey, host_id) == ["minds-api-proxy-per-agent", "minds-workspaces-read"]


@pytest.mark.witnesses(
    "remote-execution.revoke-from-permissions", partial="does not cover that a program grant is a row of its own"
)
def test_a_grant_to_run_commands_is_turned_off_and_cannot_be_turned_back_on(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    grant = f"remote-execution-{_DEVICE_ID}"
    save_permissions(
        permissions_path_for_host(latchkey.plugin_data_dir, host_id),
        LatchkeyPermissionsConfig(
            rules=({SELF_SCOPE: ["minds-api-proxy-per-agent", grant]},), schemas={grant: {"type": "object"}}
        ),
    )
    client = _client(tmp_path, latchkey, agent_id, host_id)
    route = _route(agent_id, "device-grants/set-own-permission")

    turned_off = client.post(route, json={"permission": grant, "is_enabled": False})
    assert turned_off.status_code == 200
    assert _granted_own_permissions(latchkey, host_id) == ["minds-api-proxy-per-agent"]

    # The definition is still in the policy, and only a new request grants it again.
    turned_on = client.post(route, json={"permission": grant, "is_enabled": True})
    assert turned_on.status_code == 400
    assert turned_on.get_json()["code"] == "BAD_REQUEST"
    assert _granted_own_permissions(latchkey, host_id) == ["minds-api-proxy-per-agent"]


def test_an_own_permission_whose_definition_is_gone_cannot_be_turned_on(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    response = client.post(
        _route(agent_id, "device-grants/set-own-permission"),
        json={"permission": "minds-workspaces-read", "is_enabled": True},
    )

    assert response.status_code == 404
    assert response.get_json()["code"] == "NOT_FOUND"


def test_a_path_another_computer_shares_is_not_changed_from_this_one(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    name = f"minds-file-server-read-{_OTHER_DEVICE_ID}:/home/me/notes"
    save_permissions(
        permissions_path_for_host(latchkey.plugin_data_dir, host_id),
        LatchkeyPermissionsConfig(rules=({SELF_SCOPE: [name]},), schemas={name: {"type": "object"}}),
    )
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "device-grants/set-own-permission"), json={"permission": name, "is_enabled": False}
    )

    assert response.status_code == 400
    assert _granted_own_permissions(latchkey, host_id) == [name]


def test_a_route_through_this_computer_writes_the_rules_and_the_grant_that_lets_it_forward(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    operator = _remote_operator(latchkey, agent_id, host_id)
    client = _client(tmp_path, latchkey, agent_id, host_id, machine_operator=operator)

    response = client.post(_route(agent_id, "policy/route"), json={"service": "slack", "route": [_DEVICE_ID, "self"]})

    assert response.status_code == 200
    assert response.get_json()["snapshot"]["routes"] == [{"service": "slack", "route": [_DEVICE_ID, "self"]}]
    assert read_desktop_egress_rules_copy(latchkey.plugin_data_dir, host_id) == {
        "slack": DesktopEgressRoute(hops=(_DEVICE_ID, "self"))
    }
    grants = list_desktop_egress_grants(load_permissions(permissions_path_for_host(latchkey.plugin_data_dir, host_id)))
    assert [(grant.scope, grant.device_id) for grant in grants] == [("slack-api", _DEVICE_ID)]
    assert operator.pushed_with_desktop_egress_rules_agent_ids == [str(agent_id)]


def test_a_route_that_is_not_one_is_refused(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(
        tmp_path, latchkey, agent_id, host_id, machine_operator=_remote_operator(latchkey, agent_id, host_id)
    )

    self_first = client.post(
        _route(agent_id, "policy/route"), json={"service": "slack", "route": ["self", _DEVICE_ID]}
    )
    named_twice = client.post(
        _route(agent_id, "policy/route"), json={"service": "slack", "route": [_DEVICE_ID, _DEVICE_ID]}
    )

    for response in (self_first, named_twice):
        assert response.status_code == 422
        assert response.get_json()["code"] == "INVALID_ROUTE"


def test_a_route_for_a_service_that_is_not_known_is_refused_for_the_service_whatever_the_route(
    tmp_path: Path,
) -> None:
    """A doorway looks the service up before it reads the route, so the two refuse such a request alike."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(
        tmp_path, latchkey, agent_id, host_id, machine_operator=_remote_operator(latchkey, agent_id, host_id)
    )

    response = client.post(_route(agent_id, "policy/route"), json={"service": "no-such-service", "route": []})

    assert response.status_code == 404
    assert response.get_json()["code"] == "UNKNOWN_SERVICE"


def test_a_route_through_a_computer_for_a_workspace_on_this_computer_is_refused(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    response = client.post(_route(agent_id, "policy/route"), json={"service": "slack", "route": [_DEVICE_ID]})

    assert response.status_code == 422
    assert response.get_json()["code"] == "INVALID_ROUTE"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("device-grants/set-own-permission", {"permission": "minds-workspaces-read", "is_enabled": "false"}),
        ("device-grants/set-own-permission", {"permission": "minds-workspaces-read", "is_enabled": 0}),
        ("device-grants/route-agreement", {"service": "slack", "is_agreed": "yes"}),
        ("device-grants/route-agreement", {"service": "", "is_agreed": True}),
        ("policy/route", {"service": "", "route": ["self"]}),
    ],
)
def test_a_member_that_is_not_what_a_doorway_takes_is_a_bad_request(
    tmp_path: Path, path: str, body: dict[str, JsonValue]
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    policy_path = permissions_path_for_host(latchkey.plugin_data_dir, host_id)
    policy = LatchkeyPermissionsConfig(
        rules=({SELF_SCOPE: ["minds-workspaces-read"]},), schemas={"minds-workspaces-read": {"type": "object"}}
    )
    save_permissions(policy_path, policy)
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(_route(agent_id, path), json=body)

    assert response.status_code == 400
    answered = response.get_json()
    assert answered["code"] == "BAD_REQUEST"
    assert answered["error"].startswith("The body is not what this operation takes")
    assert load_permissions(policy_path) == policy


def test_the_writes_without_a_session_are_refused(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(tmp_path, latchkey, agent_id, host_id, is_authenticated=False)

    response = client.post(
        _route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "READ"}
    )

    assert response.status_code == 401
    assert not permissions_path_for_host(latchkey.plugin_data_dir, host_id).exists()


def test_this_computer_answers_what_a_page_reads_a_machines_grants_with(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    answered = json.loads(client.get("/ui/api/this-computer").data)

    assert answered["device_id"] == _DEVICE_ID
    assert answered["hostname"]
    assert answered["home_dir"] == str(Path.home())
    assert answered["is_command_execution_enabled"] is False
    assert answered["is_folder_sync_supported"] is False
    assert "google-gmail" in answered["account_choosing_sign_in_services"]
    assert "slack" not in answered["account_choosing_sign_in_services"]


# The computer an operator over one machine is built as, which is the one its app has to be.
_OWN_POLICY_DEVICE_ID = str(device_id_for_test("stand-in-desktop"))


def _machine_that_keeps_its_own_policy(grants_before_split: JsonValue = None) -> DoorwayMachine:
    """A machine whose doorway answers its snapshot, with what its policy held for the user's computers before."""
    return DoorwayMachine(
        answer_by_path={
            "doorway/v1/snapshot": DoorwayAnswer(
                status_code=200, body={"catalog_version": "v", "grants_before_split": grants_before_split}
            )
        }
    )


def _own_policy_client(
    tmp_path: Path,
    latchkey: FakeAccountsLatchkey,
    agent_id: AgentId,
    host_id: HostId,
    machine: DoorwayMachine,
) -> FlaskClient:
    """An app over one remote workspace whose machine keeps a policy of its own, reached through ``machine``."""
    store_machine_encryption_key(latchkey.plugin_data_dir, host_id, SecretStr("machine-key-7731"))
    record_operations_named_by_machine(
        latchkey.plugin_data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
    )
    operator, _resolver = build_operator_over_one_machine(
        latchkey, host_id, agent_id, cast(OuterHostInterface, machine)
    )
    return _client(tmp_path, latchkey, agent_id, host_id, machine_operator=operator, device_id=_OWN_POLICY_DEVICE_ID)


def test_this_computers_grants_are_answered_for_a_machine_that_keeps_its_own_policy(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    shared_here = f"minds-file-server-read-{_OWN_POLICY_DEVICE_ID}:/home/me/notes"
    machine = _machine_that_keeps_its_own_policy()
    client = _own_policy_client(tmp_path, latchkey, agent_id, host_id, machine)
    client.post(_route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "READ"})

    response = client.get(_route(agent_id, "device-grants"))

    assert response.status_code == 200
    assert response.get_json() == {"own_permissions": [{"name": shared_here, "is_granted": True, "is_defined": True}]}


def test_the_grants_of_a_machine_that_holds_them_itself_are_answered_as_null(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    local_client = _client(tmp_path / "local", latchkey, agent_id, host_id)
    remote_latchkey = _latchkey(tmp_path / "remote")
    remote_client = _client(
        tmp_path / "remote",
        remote_latchkey,
        agent_id,
        host_id,
        machine_operator=_remote_operator(remote_latchkey, agent_id, host_id),
    )

    for client in (local_client, remote_client):
        response = client.get(_route(agent_id, "device-grants"))
        assert (response.status_code, response.get_json()) == (200, {"own_permissions": None})


def test_the_grants_of_a_workspace_the_app_has_not_located_are_not_answered(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    response = client.get(_route(AgentId(), "device-grants"))

    assert response.status_code == 404


def test_the_first_read_of_this_computers_grants_takes_over_the_ones_the_machine_held_for_it(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    shared_here = f"minds-file-server-read-{_OWN_POLICY_DEVICE_ID}:/home/me/notes"
    shared_elsewhere = f"minds-file-server-read-{_OTHER_DEVICE_ID}:/home/them/notes"
    machine = _machine_that_keeps_its_own_policy(
        {
            "rules": [{SELF_SCOPE: [shared_here, shared_elsewhere, "minds-workspaces-read"]}],
            "schemas": {
                shared_here: {"type": "object"},
                shared_elsewhere: {"type": "object"},
                "minds-workspaces-read": {"type": "object"},
            },
        }
    )
    client = _own_policy_client(tmp_path, latchkey, agent_id, host_id, machine)

    first = client.get(_route(agent_id, "device-grants"))
    second = client.get(_route(agent_id, "device-grants"))

    expected = {
        "own_permissions": [
            {"name": shared_here, "is_granted": True, "is_defined": True},
            {"name": "minds-workspaces-read", "is_granted": True, "is_defined": True},
        ]
    }
    assert (first.status_code, first.get_json()) == (200, expected)
    assert second.get_json() == expected
    assert has_taken_over_computer_policy(latchkey.plugin_data_dir, host_id)
    # The machine is asked once, and the route its doorway calls on this computer is allowed from then on.
    assert [request.path for request in machine.received] == ["doorway/v1/snapshot"]
    assert PERM_PERMISSION_REQUESTS_CHANGED in _granted_own_permissions(latchkey, host_id)


def test_a_machine_that_cannot_be_asked_for_its_old_grants_fails_the_read_of_this_computers(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    machine = DoorwayMachine(answer_by_path={}, is_running_a_doorway=False)
    client = _own_policy_client(tmp_path, latchkey, agent_id, host_id, machine)

    response = client.get(_route(agent_id, "device-grants"))

    assert response.status_code == 502
    assert not has_taken_over_computer_policy(latchkey.plugin_data_dir, host_id)


def test_the_writes_change_this_computers_file_alone_for_a_machine_that_keeps_its_own_policy(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    machine = _machine_that_keeps_its_own_policy()
    client = _own_policy_client(tmp_path, latchkey, agent_id, host_id, machine)
    name = f"minds-file-server-write-{_OWN_POLICY_DEVICE_ID}:/home/me/notes"

    shared = client.post(
        _route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "WRITE"}
    )
    turned_off = client.post(
        _route(agent_id, "device-grants/set-own-permission"), json={"permission": name, "is_enabled": False}
    )
    turned_on = client.post(
        _route(agent_id, "device-grants/set-own-permission"), json={"permission": name, "is_enabled": True}
    )
    stopped = client.post(_route(agent_id, "device-grants/stop-sharing-path"), json={"path": "/home/me/notes"})

    granted = {"snapshot": None, "own_permissions": [{"name": name, "is_granted": True, "is_defined": True}]}
    only_defined = {"snapshot": None, "own_permissions": [{"name": name, "is_granted": False, "is_defined": True}]}
    assert [response.status_code for response in (shared, turned_off, turned_on, stopped)] == [200, 200, 200, 200]
    assert shared.get_json() == granted
    assert turned_off.get_json() == only_defined
    assert turned_on.get_json() == granted
    assert stopped.get_json() == only_defined
    # The machine was asked for its old grants once, and nothing was read from it or pushed to it after.
    assert [request.path for request in machine.received] == ["doorway/v1/snapshot"]


# The computer a recording operator is built as, which is the one its app has to be for a takeover to keep its grants.
_RECORDING_OPERATOR_DEVICE_ID = str(device_id_for_test("permissions"))


def _client_of_a_machine_found_to_keep_its_own_policy(
    tmp_path: Path, latchkey: FakeAccountsLatchkey, agent_id: AgentId, host_id: HostId
) -> tuple[FlaskClient, RecordingMachineOperator]:
    """An app whose record of the workspace's machine says a copy, and whose next read of it finds otherwise."""
    operator = _remote_operator(latchkey, agent_id, host_id)
    operator.operations_named_on_read = OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
    client = _client(
        tmp_path, latchkey, agent_id, host_id, machine_operator=operator, device_id=_RECORDING_OPERATOR_DEVICE_ID
    )
    return client, operator


def _save_copy_of_machine_policy(latchkey: FakeAccountsLatchkey, host_id: HostId, *granted: str) -> None:
    save_permissions(
        permissions_path_for_host(latchkey.plugin_data_dir, host_id),
        LatchkeyPermissionsConfig(
            rules=({SELF_SCOPE: list(granted)},), schemas={name: {"type": "object"} for name in granted}
        ),
    )


def test_sharing_a_path_on_a_machine_found_to_keep_its_own_policy_changes_this_computers_file_alone(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client, operator = _client_of_a_machine_found_to_keep_its_own_policy(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "device-grants/share-path"), json={"path": "/home/me/notes", "access": "READ"}
    )

    name = f"minds-file-server-read-{_RECORDING_OPERATOR_DEVICE_ID}:/home/me/notes"
    assert (response.status_code, response.get_json()) == (
        200,
        {"snapshot": None, "own_permissions": [{"name": name, "is_granted": True, "is_defined": True}]},
    )
    assert operator.refreshed_agent_ids == [str(agent_id)]
    assert operator.pushed_agent_ids == []
    # The machine is asked once more, for the grants its policy held for this computer before.
    assert [request.path for request in operator.doorway_requests] == [f"{DOORWAY_OWNER_PATH_PREFIX}snapshot"]
    assert has_taken_over_computer_policy(latchkey.plugin_data_dir, host_id)


def test_stopping_to_share_a_path_on_a_machine_found_to_keep_its_own_policy_changes_this_computers_file_alone(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    shared_here = f"minds-file-server-read-{_RECORDING_OPERATOR_DEVICE_ID}:/home/me/notes"
    _save_copy_of_machine_policy(
        latchkey, host_id, shared_here, f"minds-file-server-read-{_OTHER_DEVICE_ID}:/home/them/notes"
    )
    client, operator = _client_of_a_machine_found_to_keep_its_own_policy(tmp_path, latchkey, agent_id, host_id)

    response = client.post(_route(agent_id, "device-grants/stop-sharing-path"), json={"path": "/home/me/notes"})

    assert (response.status_code, response.get_json()) == (
        200,
        {"snapshot": None, "own_permissions": [{"name": shared_here, "is_granted": False, "is_defined": True}]},
    )
    assert operator.refreshed_agent_ids == [str(agent_id)]
    assert operator.pushed_agent_ids == []


def test_an_own_permission_on_a_machine_found_to_keep_its_own_policy_changes_this_computers_file_alone(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    _save_copy_of_machine_policy(latchkey, host_id, "minds-workspaces-read")
    client, operator = _client_of_a_machine_found_to_keep_its_own_policy(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "device-grants/set-own-permission"),
        json={"permission": "minds-workspaces-read", "is_enabled": False},
    )

    assert (response.status_code, response.get_json()) == (
        200,
        {
            "snapshot": None,
            "own_permissions": [{"name": "minds-workspaces-read", "is_granted": False, "is_defined": True}],
        },
    )
    assert operator.refreshed_agent_ids == [str(agent_id)]
    assert operator.pushed_agent_ids == []
    # The machine is asked once more, for the grants its policy held for this computer before.
    assert [request.path for request in operator.doorway_requests] == [f"{DOORWAY_OWNER_PATH_PREFIX}snapshot"]
    assert has_taken_over_computer_policy(latchkey.plugin_data_dir, host_id)


def test_the_backends_route_write_is_refused_for_a_machine_found_to_set_its_own_routes(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client, operator = _client_of_a_machine_found_to_keep_its_own_policy(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "policy/route"), json={"service": "slack", "route": [_RECORDING_OPERATOR_DEVICE_ID, "self"]}
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert operator.pushed_with_desktop_egress_rules_agent_ids == []
    assert not permissions_path_for_host(latchkey.plugin_data_dir, host_id).exists()


def test_agreeing_to_a_route_writes_the_grant_for_each_scope_and_withdrawing_removes_them(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    machine = _machine_that_keeps_its_own_policy()
    client = _own_policy_client(tmp_path, latchkey, agent_id, host_id, machine)
    policy_path = permissions_path_for_host(latchkey.plugin_data_dir, host_id)

    agreed = client.post(
        _route(agent_id, "device-grants/route-agreement"), json={"service": "slack", "is_agreed": True}
    )
    grants_after_agreeing = list_desktop_egress_grants(load_permissions(policy_path))
    withdrawn = client.post(
        _route(agent_id, "device-grants/route-agreement"), json={"service": "slack", "is_agreed": False}
    )

    assert (agreed.status_code, agreed.get_json()) == (200, {"snapshot": None, "own_permissions": []})
    assert [(grant.scope, grant.device_id) for grant in grants_after_agreeing] == [
        ("slack-api", _OWN_POLICY_DEVICE_ID)
    ]
    assert (withdrawn.status_code, withdrawn.get_json()) == (200, {"snapshot": None, "own_permissions": []})
    assert list_desktop_egress_grants(load_permissions(policy_path)) == ()
    assert [request.path for request in machine.received] == ["doorway/v1/snapshot"]


def test_a_route_agreement_for_a_machine_that_holds_its_grants_itself_is_refused(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    operator = _remote_operator(latchkey, agent_id, host_id)
    client = _client(tmp_path, latchkey, agent_id, host_id, machine_operator=operator)

    response = client.post(
        _route(agent_id, "device-grants/route-agreement"), json={"service": "slack", "is_agreed": True}
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert operator.pushed_agent_ids == []
    assert not permissions_path_for_host(latchkey.plugin_data_dir, host_id).exists()


def test_a_route_agreement_for_a_service_nobody_knows_is_refused_once_the_machine_was_asked(tmp_path: Path) -> None:
    """The machine may have registered a service since this computer last read which ones it has."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    operator = _remote_operator(latchkey, agent_id, host_id)
    record_operations_named_by_machine(
        latchkey.plugin_data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
    )
    take_over_computer_policy(
        latchkey.plugin_data_dir, host_id, DesktopDeviceId(_DEVICE_ID), None, STUDIO_API_PERMISSION_PREFIXES
    )
    client = _client(tmp_path, latchkey, agent_id, host_id, machine_operator=operator)

    response = client.post(
        _route(agent_id, "device-grants/route-agreement"), json={"service": "no-such-service", "is_agreed": True}
    )

    assert response.status_code == 404
    assert response.get_json()["code"] == "UNKNOWN_SERVICE"
    assert operator.read_agent_ids == [str(agent_id)]
    assert operator.pushed_agent_ids == []


def test_the_backends_route_write_is_refused_for_a_machine_that_sets_its_own_routes(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    machine = _machine_that_keeps_its_own_policy()
    client = _own_policy_client(tmp_path, latchkey, agent_id, host_id, machine)

    response = client.post(
        _route(agent_id, "policy/route"), json={"service": "slack", "route": [_OWN_POLICY_DEVICE_ID, "self"]}
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert machine.received == []
