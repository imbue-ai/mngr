"""Tests for the routes that answer the owner's operations for a machine that runs no doorway.

What each operation leaves a remote machine holding is held by the operation
vectors (``ui_api_machine_vectors_test.py``). These cover a workspace on this
computer, what the vectors cannot arrange (typed credentials and their check,
which a doorway does over a network), and how a failure is answered.
"""

import io
import json
from pathlib import Path
from typing import Any
from typing import cast

import pytest
from flask.testing import FlaskClient
from pydantic import JsonValue
from pydantic import SecretStr

from imbue.imbue_common.model_update import to_update
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_shared_with_me_store_for_test
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClientNotInitializedError
from imbue.minds.desktop_client.latchkey.machine_access import MACHINE_NEWER_FAILURE
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import DoorwayMachine
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import build_operator_over_one_machine
from imbue.minds.desktop_client.latchkey.pending_requests import PendingRequestsInterface
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FakeLatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.latchkey.testing import OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
from imbue.minds.desktop_client.latchkey.testing import UnreadablePermissionsGatewayClient
from imbue.minds.desktop_client.latchkey.testing import build_latchkey_access
from imbue.minds.desktop_client.latchkey.testing import seed_connector_grant
from imbue.minds.desktop_client.mock_machine_operator_test import RecordingMachineOperator
from imbue.minds.desktop_client.mock_machine_operator_test import build_recording_machine_operator
from imbue.minds.desktop_client.testing import ListCountingPendingRequests
from imbue.minds.desktop_client.ui_api_machine import OPERATION_BODY_LIMIT_BYTES
from imbue.minds.desktop_client.ui_models import ErrorRemedy
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.core import CredentialStatus
from imbue.mngr_latchkey.core import LatchkeyAuthListError
from imbue.mngr_latchkey.core import LatchkeyServiceInfo
from imbue.mngr_latchkey.core import ServiceAccountCredential
from imbue.mngr_latchkey.custom_services import custom_service_name
from imbue.mngr_latchkey.migrations.runner import CURRENT_PERMISSIONS_FORMAT_VERSION
from imbue.mngr_latchkey.primitives import PermissionsFormatVersion
from imbue.mngr_latchkey.remote._mirror import record_machine_as_newer
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.store import LatchkeyPermissionsConfig
from imbue.mngr_latchkey.store import load_permissions
from imbue.mngr_latchkey.store import permissions_path_for_host
from imbue.mngr_latchkey.store import write_newer_machine_permissions
from imbue.mngr_latchkey.store import write_permissions_format_version

_ACCOUNT = "alice@example.com"
_AWS_VALUES = {"access-key-id": "AKIAEXAMPLE", "secret-access-key": "s3cret-value-7781"}
_REGISTERED_SERVICE = "custom_https_api_example_com"
_REGISTERED_BASE_API_URL = "https://api.example.com/"


class _CheckingLatchkey(FakeAccountsLatchkey):
    """A latchkey double whose check over the network finds the named accounts not to work, or gives no answer."""

    accounts_that_do_not_work: tuple[str, ...] = ()
    is_check_unanswered: bool = False
    services_it_does_not_serve: tuple[str, ...] = ()
    services_with_a_browser_sign_in_alone: tuple[str, ...] = ()
    is_account_list_unreadable: bool = False

    def read_auth_list(self, *, is_offline: bool = False) -> dict[str, tuple[ServiceAccountCredential, ...]]:
        if self.is_account_list_unreadable:
            raise LatchkeyAuthListError("latchkey auth list exited 1: the store could not be opened")
        return super().read_auth_list(is_offline=is_offline)

    def services_info(self, service_name: str, *, is_offline: bool = False) -> LatchkeyServiceInfo | None:
        info = super().services_info(service_name, is_offline=is_offline)
        if info is None or service_name in self.services_it_does_not_serve:
            return None
        if service_name in self.services_with_a_browser_sign_in_alone:
            info = info.model_copy_update(to_update(info.field_ref().auth_options, frozenset({"browser"})))
        if is_offline:
            return info
        if self.is_check_unanswered:
            return None
        return info.model_copy_update(
            to_update(
                info.field_ref().accounts,
                tuple(
                    entry.model_copy_update(to_update(entry.field_ref().credential_status, CredentialStatus.INVALID))
                    if entry.account in self.accounts_that_do_not_work
                    else entry
                    for entry in info.accounts
                ),
            )
        )


class _NeverStartedGatewayClient(FakeLatchkeyGatewayClient):
    """The client of a gateway that never came up on this computer, so it has no address to ask."""

    def get_permissions_config(self, permissions_file_path: Path) -> LatchkeyPermissionsConfig:
        raise LatchkeyGatewayClientNotInitializedError("LatchkeyGatewayClient is not initialized yet.")


def _latchkey(
    tmp_path: Path, accounts_by_service: dict[str, list[str]] | None = None, **fields: Any
) -> _CheckingLatchkey:
    return _CheckingLatchkey(
        latchkey_directory=tmp_path / "latchkey",
        latchkey_binary="/nonexistent",
        accounts_by_service={"slack": [_ACCOUNT]} if accounts_by_service is None else accounts_by_service,
        **fields,
    )


def _client(
    tmp_path: Path,
    latchkey: FakeAccountsLatchkey,
    agent_id: AgentId,
    host_id: HostId,
    is_authenticated: bool = True,
    gateway_client: FakeLatchkeyGatewayClient | None = None,
    machine_operator: MachineOperator | None = None,
    has_latchkey_access: bool = True,
    fetch_well_known_json: Any = None,
    pending_requests: PendingRequestsInterface | None = None,
) -> FlaskClient:
    access = build_latchkey_access(tmp_path, latchkey, gateway_client=gateway_client)
    if fetch_well_known_json is not None:
        access = access.model_copy_update(to_update(access.field_ref().fetch_well_known_json, fetch_well_known_json))
    client, _app, _auth_store = build_desktop_client_for_test(
        tmp_path / "app",
        is_authenticated=is_authenticated,
        backend_resolver=FixedHostBackendResolver(
            url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
        ),
        latchkey_access=access if has_latchkey_access else None,
        machine_operator=machine_operator,
        pending_requests=pending_requests,
        # As the app is built: its gate reads every request's body before the handler does.
        shared_with_me_store=make_shared_with_me_store_for_test(tmp_path / "shared", None),
    )
    return client


def _route(agent_id: AgentId | str, operation: str) -> str:
    return f"/ui/api/workspaces/{agent_id}/machine/{operation}"


_WRITES: tuple[tuple[str, dict[str, JsonValue]], ...] = (
    ("credentials/add", {"service": "aws", "account": "", "values": dict(_AWS_VALUES)}),
    ("credentials/clear", {"service": "slack", "account": _ACCOUNT}),
    ("credentials/check", {"service": "slack"}),
    ("credentials/sign-in", {"service": "slack", "account": None, "is_new_account": False, "method": None}),
    ("credentials/sign-in/cancel", {}),
    ("services/register", {"domain": "api.example.com", "scheme": "https"}),
    ("services/remove", {"service": "custom_https_api_example_com"}),
    ("policy/grant", {"scope": "slack-api", "account": _ACCOUNT, "permissions": ["slack-chat-read"]}),
    (
        "policy/toggle",
        {"scope": "slack-api", "account": _ACCOUNT, "permission": "slack-chat-read", "is_enabled": True},
    ),
    ("policy/revoke", {"service": "slack", "account": _ACCOUNT}),
)


@pytest.mark.parametrize(("operation", "body"), _WRITES)
def test_an_operation_without_a_session_is_refused_and_does_nothing(
    tmp_path: Path, operation: str, body: dict[str, JsonValue]
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(tmp_path, latchkey, agent_id, host_id, is_authenticated=False)

    response = client.post(_route(agent_id, operation), json=body)

    assert response.status_code == 401
    assert response.get_json()["code"] == "NOT_AUTHENTICATED"
    assert latchkey.auth_set_calls == []
    assert latchkey.cleared_calls == []
    assert latchkey.auth_browser_calls == []


@pytest.mark.parametrize(
    "operation", [operation for operation, _ in _WRITES if operation != "credentials/sign-in/cancel"]
)
def test_an_operation_whose_body_is_not_what_it_takes_is_a_bad_request(tmp_path: Path, operation: str) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    not_an_object = client.post(_route(agent_id, operation), json=["not", "an", "object"])
    without_its_fields = client.post(_route(agent_id, operation), json={})

    for response in (not_an_object, without_its_fields):
        assert response.status_code == 400
        assert response.get_json()["code"] == "BAD_REQUEST"
        assert set(response.get_json()) == {"code", "error", "detail"}


def test_the_reads_without_a_session_are_refused(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id, is_authenticated=False)

    assert client.get(_route(agent_id, "snapshot")).status_code == 401
    assert client.get(_route(agent_id, "catalog")).status_code == 401


def test_a_workspace_whose_machine_this_app_has_not_located_is_answered_with_a_code_of_its_own(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)
    not_located = AgentId()

    read = client.get(_route(not_located, "snapshot"))
    write = client.post(_route(not_located, "policy/revoke"), json={"service": "slack", "account": _ACCOUNT})

    for response in (read, write):
        assert response.status_code == 404
        assert response.get_json()["code"] == "WORKSPACE_NOT_LOCATED"
        assert response.get_json()["error"] == "This app has not located the machine this workspace runs on."
        assert str(not_located) in response.get_json()["detail"]


def test_an_id_that_is_no_workspaces_is_not_found(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    response = client.get(_route("not-a-workspace", "snapshot"))

    assert response.status_code == 404
    assert response.get_json() == {"error": "Unknown workspace"}


def test_an_app_with_no_latchkey_answers_that_the_store_is_unavailable(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id, has_latchkey_access=False)

    response = client.get(_route(agent_id, "snapshot"))

    assert response.status_code == 503
    assert response.get_json()["code"] == "STORE_UNAVAILABLE"


def test_snapshot_of_a_workspace_on_this_computer_answers_this_computers_store_as_shared(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {"slack": [_ACCOUNT], "aws": [""]})
    seed_connector_grant(latchkey.plugin_data_dir, host_id, "slack-api", _ACCOUNT, ("slack-read-all",))
    client = _client(tmp_path, latchkey, agent_id, host_id)

    snapshot = client.get(_route(agent_id, "snapshot")).get_json()

    assert snapshot["is_store_shared"] is True
    assert snapshot["policy_format"] == "OLD"
    assert [(account["service"], account["account"]) for account in snapshot["accounts"]] == [
        ("aws", ""),
        ("slack", _ACCOUNT),
    ]
    assert snapshot["grants"] == [{"scope": "slack-api", "account": _ACCOUNT, "permissions": ["slack-read-all"]}]
    assert snapshot["catalog_version"] == client.get(_route(agent_id, "catalog")).get_json()["version"]


def test_snapshot_reads_the_machine_and_the_catalog_does_not(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    operator = build_recording_machine_operator(latchkey)
    client = _client(tmp_path, latchkey, agent_id, host_id, machine_operator=operator)

    client.get(_route(agent_id, "catalog"))
    assert operator.read_agent_ids == []

    client.get(_route(agent_id, "snapshot"))
    assert operator.read_agent_ids == [str(agent_id)]
    # A read for a page never brings a policy up to date: that is a provisioning pass's to do.
    assert operator.refreshed_agent_ids == []


def test_catalog_says_how_each_service_is_connected(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    services = {service["name"]: service for service in client.get(_route(agent_id, "catalog")).get_json()["services"]}

    assert services["aws"]["sign_in"] == {
        "is_browser_supported": False,
        "is_system_browser_supported": False,
        "credential_fields": ["access-key-id", "secret-access-key"],
    }
    assert services["slack"]["sign_in"]["is_browser_supported"] is True
    assert services["slack"]["kind"] == "BUILT_IN"


def test_a_machine_that_cannot_be_reached_is_answered_as_the_pass_through_answers_it(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    operator = build_recording_machine_operator(latchkey, refresh_refusal="the machine did not answer")
    client = _client(tmp_path, latchkey, agent_id, host_id, machine_operator=operator)

    response = client.get(_route(agent_id, "snapshot"))

    assert response.status_code == 502
    assert response.get_json()["code"] == "UPSTREAM_UNREACHABLE"
    assert response.get_json()["detail"] == "the machine did not answer"


@pytest.mark.witnesses("remote-compatibility.newer-machine-permissions-unavailable")
def test_a_machine_a_newer_app_set_up_is_answered_with_the_remedy_that_updates_the_app(tmp_path: Path) -> None:
    """This computer holds a Slack account, which the answer does not show as the workspace's."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    record_machine_as_newer(latchkey.plugin_data_dir, host_id)
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.get(_route(agent_id, "snapshot"))

    assert response.status_code == 502
    assert response.get_json()["error"] == MACHINE_NEWER_FAILURE.message
    assert response.get_json()["remedy"] == str(ErrorRemedy.UPDATE_APP)
    assert "accounts" not in response.get_json()


def test_a_change_the_machines_doorway_makes_is_answered_as_the_machines_and_sent_nowhere(tmp_path: Path) -> None:
    """The page chose this backend by a status read before the machine named the operation."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    store_machine_encryption_key(latchkey.plugin_data_dir, host_id, SecretStr("machine-key-5140"))
    record_operations_named_by_machine(latchkey.plugin_data_dir, host_id, frozenset({"services.register"}))
    machine = DoorwayMachine(answer_by_path={})
    reaching_the_machine, _resolver = build_operator_over_one_machine(
        latchkey, host_id, agent_id, cast(OuterHostInterface, machine)
    )
    # The read of the machine is recorded and the registration is pushed as a real operator pushes it.
    operator = RecordingMachineOperator(access=reaching_the_machine.access)
    client = _client(tmp_path, latchkey, agent_id, host_id, machine_operator=operator)

    response = client.post(
        _route(agent_id, "services/register"), json={"domain": "api.example.com", "scheme": "https"}
    )

    assert response.status_code == 409
    answered = response.get_json()
    assert set(answered) == {"code", "error", "detail"}
    assert answered["code"] == "OPERATION_OWNED_BY_MACHINE"
    assert "services.register" in answered["detail"]
    assert machine.received == []


@pytest.mark.parametrize(
    ("method", "operation", "body"),
    [
        ("GET", "snapshot", None),
        ("POST", "policy/grant", {"scope": "slack-api", "account": _ACCOUNT, "permissions": ["slack-chat-read"]}),
        (
            "POST",
            "policy/toggle",
            {"scope": "slack-api", "account": _ACCOUNT, "permission": "slack-read-all", "is_enabled": False},
        ),
        ("POST", "policy/revoke", {"service": "slack", "account": _ACCOUNT}),
        # A scope this computer's copy of the catalog does not list may be one the machine registered since.
        (
            "POST",
            "policy/grant",
            {"scope": "custom_https_new_example_com", "account": _ACCOUNT, "permissions": ["any"]},
        ),
        (
            "POST",
            "policy/toggle",
            {"scope": "custom_https_new_example_com", "account": _ACCOUNT, "permission": "any", "is_enabled": True},
        ),
        ("POST", "credentials/clear", {"service": "slack", "account": _ACCOUNT}),
        ("POST", "credentials/check", {"service": "slack"}),
    ],
)
def test_an_operation_on_a_machine_that_keeps_its_own_policy_is_answered_as_the_machines_and_changes_nothing(
    tmp_path: Path, method: str, operation: str, body: dict[str, JsonValue] | None
) -> None:
    """The page chose this backend by a status read before the machine came to keep a policy of its own.

    The file here is then this computer's own, and holds none of the
    machine's grants: answered from it, a snapshot would show them gone and a
    revoke would report them removed.
    """
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    _stamp_current(latchkey, host_id)
    seed_connector_grant(latchkey.plugin_data_dir, host_id, "slack-api", _ACCOUNT, ("slack-read-all",))
    policy_path = permissions_path_for_host(latchkey.plugin_data_dir, host_id)
    policy_before = policy_path.read_bytes()
    store_machine_encryption_key(latchkey.plugin_data_dir, host_id, SecretStr("machine-key-5140"))
    record_operations_named_by_machine(
        latchkey.plugin_data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
    )
    machine = DoorwayMachine(answer_by_path={})
    reaching_the_machine, _resolver = build_operator_over_one_machine(
        latchkey, host_id, agent_id, cast(OuterHostInterface, machine)
    )
    operator = RecordingMachineOperator(access=reaching_the_machine.access)
    client = _client(tmp_path, latchkey, agent_id, host_id, machine_operator=operator)

    response = client.open(_route(agent_id, operation), method=method, json=body)

    assert response.status_code == 409
    assert response.get_json()["code"] == "OPERATION_OWNED_BY_MACHINE"
    assert policy_path.read_bytes() == policy_before
    assert operator.pushed_agent_ids == []


def test_a_policy_that_cannot_be_read_answers_that_the_store_is_unavailable(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(
        tmp_path, _latchkey(tmp_path), agent_id, host_id, gateway_client=UnreadablePermissionsGatewayClient()
    )

    response = client.get(_route(agent_id, "snapshot"))

    assert response.status_code == 503
    assert response.get_json()["code"] == "STORE_UNAVAILABLE"


def test_a_permission_service_that_never_came_up_is_answered_apart_from_a_store_that_cannot_be_used(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id, gateway_client=_NeverStartedGatewayClient())

    response = client.get(_route(agent_id, "snapshot"))

    assert response.status_code == 503
    assert response.get_json() == {
        "code": "PERMISSION_SERVICE_NOT_RUNNING",
        "error": "This computer's permission service is not running.",
        "detail": "LatchkeyGatewayClient is not initialized yet.",
    }


@pytest.mark.parametrize(
    ("operation", "body"), [write for write in _WRITES if write[0] != "credentials/sign-in/cancel"]
)
def test_a_body_with_a_member_the_operation_does_not_take_is_a_bad_request(
    tmp_path: Path, operation: str, body: dict[str, JsonValue]
) -> None:
    """A doorway refuses such a body, so a member sent by mistake is not dropped unseen here either."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(_route(agent_id, operation), json={**body, "proxy_device_id": "host-3f9c"})

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert "proxy_device_id" in response.get_json()["error"]
    assert latchkey.auth_set_calls == []
    assert latchkey.cleared_calls == []
    assert latchkey.auth_browser_calls == []


@pytest.mark.parametrize(
    ("operation", "body"),
    [
        (
            "policy/toggle",
            {"scope": "slack-api", "account": _ACCOUNT, "permission": "slack-chat-read", "is_enabled": "false"},
        ),
        ("policy/toggle", {"scope": "slack-api", "account": _ACCOUNT, "permission": "", "is_enabled": True}),
        ("policy/grant", {"scope": "", "account": _ACCOUNT, "permissions": ["slack-chat-read"]}),
        ("policy/revoke", {"service": "", "account": _ACCOUNT}),
        ("credentials/add", {"service": "aws", "account": "", "values": {**_AWS_VALUES, "token": "x"}}),
    ],
)
def test_a_member_that_is_not_what_a_doorway_takes_is_a_bad_request(
    tmp_path: Path, operation: str, body: dict[str, JsonValue]
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(_route(agent_id, operation), json=body)

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert latchkey.auth_set_calls == []


def _revoke_body_of_size(size_bytes: int) -> bytes:
    """A body ``policy/revoke`` takes that is ``size_bytes`` long: the account's name is as long as that needs."""
    frame = json.dumps({"service": "slack", "account": ""}).encode()
    return json.dumps({"service": "slack", "account": "a" * (size_bytes - len(frame))}).encode()


def test_a_body_is_taken_up_to_the_largest_a_doorway_takes_and_refused_above_it(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    _stamp_current(latchkey, host_id)
    client = _client(tmp_path, latchkey, agent_id, host_id)
    route = _route(agent_id, "policy/revoke")

    largest = client.post(route, data=_revoke_body_of_size(OPERATION_BODY_LIMIT_BYTES))
    too_large = client.post(route, data=_revoke_body_of_size(OPERATION_BODY_LIMIT_BYTES + 1))
    too_large_of_unsaid_length = client.post(
        route,
        input_stream=io.BytesIO(_revoke_body_of_size(OPERATION_BODY_LIMIT_BYTES + 1)),
        content_length=None,
        environ_overrides={"wsgi.input_terminated": True},
    )

    assert largest.status_code == 200
    for refused in (too_large, too_large_of_unsaid_length):
        assert refused.status_code == 400
        assert refused.get_json()["code"] == "BAD_REQUEST"
        assert "larger" in refused.get_json()["error"]


@pytest.mark.parametrize(
    ("method", "operation"),
    [
        ("POST", "snapshot"),
        ("POST", "catalog"),
        ("GET", "policy/grant"),
        ("PUT", "credentials/add"),
        ("DELETE", "services/remove"),
        ("GET", "credentials/sign-in"),
        ("POST", "device-grants"),
        ("GET", "device-grants/share-path"),
        ("POST", "requests/655e1ca111d64a87912315654c4fc76f"),
        ("GET", "requests/655e1ca111d64a87912315654c4fc76f/resolve"),
    ],
)
def test_a_request_sent_with_the_wrong_method_is_a_bad_request(tmp_path: Path, method: str, operation: str) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.open(_route(agent_id, operation), method=method, json={})

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert set(response.get_json()) == {"code", "error", "detail"}
    assert "is sent with" in response.get_json()["error"]
    assert latchkey.cleared_calls == []


@pytest.mark.parametrize(
    ("method", "operation"),
    [("GET", "no-such-operation"), ("POST", "policy/no-such-operation"), ("POST", "snapshot/"), ("GET", "requests")],
)
def test_a_path_that_names_no_operation_is_not_found(tmp_path: Path, method: str, operation: str) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    response = client.open(_route(agent_id, operation), method=method, json={})

    assert response.status_code == 404
    assert response.get_json()["code"] == "NOT_FOUND"
    assert set(response.get_json()) == {"code", "error", "detail"}


def test_a_request_no_route_serves_is_refused_without_a_session_as_its_neighbours_are(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id, is_authenticated=False)

    wrong_method = client.get(_route(agent_id, "policy/grant"))
    no_operation = client.post(_route(agent_id, "no-such-operation"), json={})

    for response in (wrong_method, no_operation):
        assert response.status_code == 401
        assert response.get_json()["code"] == "NOT_AUTHENTICATED"


@pytest.mark.parametrize(
    ("method", "operation", "endpoint"),
    [
        ("GET", "snapshot", "ui.machine_handle_snapshot"),
        ("POST", "credentials/sign-in", "ui.machine_handle_sign_in"),
        ("POST", "credentials/sign-in/cancel", "ui.machine_handle_sign_in_cancel"),
        ("POST", "policy/route", "ui.machine_handle_policy_route"),
        ("GET", "device-grants", "ui.machine_handle_device_grants"),
        ("POST", "device-grants/share-path", "ui.machine_handle_share_path"),
        ("POST", "device-grants/route-agreement", "ui.machine_handle_route_agreement"),
        ("GET", "requests/655e1ca111d64a87912315654c4fc76f", "ui.machine_handle_request_get"),
        ("POST", "requests/655e1ca111d64a87912315654c4fc76f/resolve", "ui.machine_handle_request_resolve"),
        ("POST", "no-such-operation", "ui.machine_handle_unserved"),
    ],
)
def test_every_route_under_the_prefix_is_matched_before_the_one_for_what_no_route_serves(
    tmp_path: Path, method: str, operation: str, endpoint: str
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    matched_endpoint, _arguments = client.application.url_map.bind("localhost").match(
        _route(agent_id, operation), method=method
    )

    assert matched_endpoint == endpoint


def test_typed_credentials_are_stored_under_the_account_the_caller_names(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {})
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "credentials/add"), json={"service": "aws", "account": "work", "values": _AWS_VALUES}
    )

    assert response.status_code == 200
    assert latchkey.auth_set_calls == [
        ("aws", ("--account", "work", "auth", "set-nocurl", "aws", "AKIAEXAMPLE", "s3cret-value-7781"))
    ]
    assert response.get_json()["snapshot"]["accounts"] == [
        {"service": "aws", "account": "work", "credential_type": ""}
    ]


def test_typed_credentials_for_a_service_latchkey_does_not_serve_are_refused_as_for_a_service_not_known(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {}, services_it_does_not_serve=("aws",))
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "credentials/add"), json={"service": "aws", "account": "", "values": _AWS_VALUES}
    )

    assert response.status_code == 404
    assert response.get_json()["code"] == "UNKNOWN_SERVICE"
    assert latchkey.auth_set_calls == []


def test_typed_credentials_for_a_service_that_names_a_browser_sign_in_alone_are_refused(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {}, services_with_a_browser_sign_in_alone=("slack",))
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "credentials/add"), json={"service": "slack", "account": "", "values": {"token": "xoxb-1"}}
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert "takes no typed credentials" in response.get_json()["error"]
    assert latchkey.auth_set_calls == []


def test_typed_credentials_latchkey_refuses_are_answered_with_what_it_said_and_never_echoed(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(
        tmp_path, {}, auth_set_result=(False, "Error: That is not an AWS access key ID.\\nUsage: ...")
    )
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "credentials/add"), json={"service": "aws", "account": "", "values": _AWS_VALUES}
    )

    assert response.status_code == 422
    assert response.get_json()["code"] == "CREDENTIALS_REFUSED"
    assert "not an AWS access key ID" in response.get_json()["detail"]
    assert "s3cret-value-7781" not in response.get_data(as_text=True)


@pytest.mark.parametrize("check", [{"accounts_that_do_not_work": ("",)}, {"is_check_unanswered": True}])
def test_typed_credentials_that_do_not_work_stay_stored_and_are_answered_as_unusable(
    tmp_path: Path, check: dict[str, Any]
) -> None:
    """A check that gave no answer is refused the same way, as a doorway refuses it."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {}, **check)
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "credentials/add"), json={"service": "aws", "account": "", "values": _AWS_VALUES}
    )

    assert response.status_code == 422
    assert response.get_json()["code"] == "CREDENTIALS_UNUSABLE"
    assert latchkey.accounts_by_service == {"aws": [""]}


def test_a_request_to_add_credentials_names_exactly_one_of_values_and_bundle(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {})
    client = _client(tmp_path, latchkey, agent_id, host_id)
    bundle = {"store": "c3RvcmU=", "data_format_version": "Mg==", "key": "a-key"}

    both = client.post(
        _route(agent_id, "credentials/add"),
        json={"service": "aws", "account": "", "values": _AWS_VALUES, "bundle": bundle},
    )
    a_bundle_alone = client.post(
        _route(agent_id, "credentials/add"), json={"service": "aws", "account": "", "bundle": bundle}
    )

    assert (both.status_code, a_bundle_alone.status_code) == (400, 400)
    assert latchkey.auth_set_calls == []


def test_check_answers_whether_each_stored_account_of_a_service_works(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(
        tmp_path, {"slack": [_ACCOUNT, "stale@example.com"]}, accounts_that_do_not_work=("stale@example.com",)
    )
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(_route(agent_id, "credentials/check"), json={"service": "slack"})

    assert response.status_code == 200
    assert response.get_json() == {
        "accounts": [{"account": _ACCOUNT, "status": "VALID"}, {"account": "stale@example.com", "status": "INVALID"}]
    }


def test_clearing_an_account_on_this_computer_signs_it_out_and_removes_its_grants(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    seed_connector_grant(latchkey.plugin_data_dir, host_id, "slack-api", _ACCOUNT, ("slack-read-all",))
    permissions_path = permissions_path_for_host(latchkey.plugin_data_dir, host_id)
    _stamp_current(latchkey, host_id)
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(_route(agent_id, "credentials/clear"), json={"service": "slack", "account": _ACCOUNT})

    assert response.status_code == 200
    assert latchkey.cleared_calls == [("slack", _ACCOUNT)]
    assert response.get_json()["snapshot"]["accounts"] == []
    assert response.get_json()["snapshot"]["grants"] == []
    assert load_permissions(permissions_path).rules == ()


def _stamp_current(latchkey: FakeAccountsLatchkey, host_id: HostId) -> None:
    write_permissions_format_version(latchkey.plugin_data_dir, host_id, CURRENT_PERMISSIONS_FORMAT_VERSION)


def test_the_second_delivery_of_a_clear_that_removed_a_registered_service_removes_what_it_left(
    tmp_path: Path,
) -> None:
    """The first delivery took the service out of the catalog, and stopped before the grants were gone."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {})
    removed_service = "custom_https_api_example_com"
    seed_connector_grant(
        latchkey.plugin_data_dir, host_id, removed_service, _ACCOUNT, ("any",), base_scope_schema={"type": "object"}
    )
    permissions_path = permissions_path_for_host(latchkey.plugin_data_dir, host_id)
    _stamp_current(latchkey, host_id)
    client = _client(tmp_path, latchkey, agent_id, host_id)

    cleared = client.post(
        _route(agent_id, "credentials/clear"), json={"service": removed_service, "account": _ACCOUNT}
    )
    of_no_service = client.post(_route(agent_id, "credentials/clear"), json={"service": "nope", "account": _ACCOUNT})

    assert cleared.status_code == 200
    assert cleared.get_json()["snapshot"]["grants"] == []
    assert load_permissions(permissions_path).rules == ()
    assert latchkey.cleared_calls == []
    assert (of_no_service.status_code, of_no_service.get_json()["code"]) == (404, "UNKNOWN_SERVICE")


def test_policy_operations_edit_the_hosts_policy_file_on_this_computer(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    _stamp_current(latchkey, host_id)
    client = _client(tmp_path, latchkey, agent_id, host_id)
    grant = {"scope": "slack-api", "account": _ACCOUNT, "permissions": ["slack-chat-read"]}

    granted = client.post(_route(agent_id, "policy/grant"), json=grant)
    toggled = client.post(
        _route(agent_id, "policy/toggle"),
        json={"scope": "slack-api", "account": _ACCOUNT, "permission": "slack-read-all", "is_enabled": True},
    )
    revoked = client.post(_route(agent_id, "policy/revoke"), json={"service": "slack", "account": _ACCOUNT})

    assert granted.get_json()["snapshot"]["grants"] == [
        {"scope": "slack-api", "account": _ACCOUNT, "permissions": ["slack-chat-read"]}
    ]
    assert toggled.get_json()["snapshot"]["grants"] == [
        {"scope": "slack-api", "account": _ACCOUNT, "permissions": ["slack-read-all", "slack-chat-read"]}
    ]
    assert revoked.get_json()["snapshot"]["grants"] == []


def test_the_pending_requests_are_listed_by_the_grant_that_reads_them_and_by_no_other_operation(
    tmp_path: Path,
) -> None:
    """Listing them is a round trip to this computer's gateway, which only a grant has a use for."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    _stamp_current(latchkey, host_id)
    pending = ListCountingPendingRequests()
    client = _client(tmp_path, latchkey, agent_id, host_id, pending_requests=pending)
    count_before = pending.list_pending_call_count

    catalog = client.get(_route(agent_id, "catalog"))
    count_after_the_catalog = pending.list_pending_call_count
    granted = client.post(
        _route(agent_id, "policy/grant"),
        json={"scope": "slack-api", "account": _ACCOUNT, "permissions": ["slack-chat-read"]},
    )

    assert (catalog.status_code, granted.status_code) == (200, 200)
    assert count_after_the_catalog == count_before
    assert pending.list_pending_call_count == count_before + 1


def test_a_grant_for_an_account_that_is_not_stored_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    _stamp_current(latchkey, host_id)
    gateway_client = FakeLatchkeyGatewayClient()
    client = _client(tmp_path, latchkey, agent_id, host_id, gateway_client=gateway_client)

    response = client.post(
        _route(agent_id, "policy/grant"),
        json={"scope": "slack-api", "account": "nobody@example.com", "permissions": ["slack-chat-read"]},
    )

    assert response.status_code == 409
    assert response.get_json()["code"] == "ACCOUNT_NOT_STORED"
    assert gateway_client.set_calls == ()


def test_a_write_to_a_policy_in_an_older_format_is_refused(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    gateway_client = FakeLatchkeyGatewayClient()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id, gateway_client=gateway_client)

    response = client.post(
        _route(agent_id, "policy/grant"),
        json={"scope": "slack-api", "account": _ACCOUNT, "permissions": ["slack-chat-read"]},
    )

    assert response.status_code == 409
    assert response.get_json()["code"] == "POLICY_FORMAT_OLD"
    assert gateway_client.set_calls == ()


def test_a_policy_its_machine_holds_in_a_newer_format_is_shown_as_the_machine_holds_it_and_takes_no_write(
    tmp_path: Path,
) -> None:
    """A read keeps such a policy beside this computer's copy, whose stamp and grants say nothing of it."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {"slack": [_ACCOUNT]})
    seed_connector_grant(latchkey.plugin_data_dir, host_id, "slack-api", _ACCOUNT, ("slack-read-all",))
    permissions_path = permissions_path_for_host(latchkey.plugin_data_dir, host_id)
    machine_policy_json = permissions_path.read_text().replace("slack-read-all", "slack-chat-read")
    copy_here = permissions_path.read_bytes()
    _stamp_current(latchkey, host_id)
    write_newer_machine_permissions(
        latchkey.plugin_data_dir,
        host_id,
        machine_policy_json,
        PermissionsFormatVersion(CURRENT_PERMISSIONS_FORMAT_VERSION + 1),
    )
    gateway_client = FakeLatchkeyGatewayClient()
    client = _client(tmp_path, latchkey, agent_id, host_id, gateway_client=gateway_client)

    snapshot = client.get(_route(agent_id, "snapshot")).get_json()
    response = client.post(
        _route(agent_id, "policy/grant"),
        json={"scope": "slack-api", "account": _ACCOUNT, "permissions": ["slack-read-all"]},
    )

    assert snapshot["policy_format"] == "NEWER"
    assert snapshot["grants"] == [{"scope": "slack-api", "account": _ACCOUNT, "permissions": ["slack-chat-read"]}]
    assert response.status_code == 409
    assert response.get_json()["code"] == "POLICY_FORMAT_NEWER"
    assert gateway_client.set_calls == ()
    assert permissions_path.read_bytes() == copy_here


def test_a_policy_write_carries_the_edit_to_the_machine(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path)
    _stamp_current(latchkey, host_id)
    operator = build_recording_machine_operator(latchkey)
    client = _client(tmp_path, latchkey, agent_id, host_id, machine_operator=operator)

    response = client.post(
        _route(agent_id, "policy/grant"),
        json={"scope": "slack-api", "account": _ACCOUNT, "permissions": ["slack-chat-read"]},
    )

    assert response.status_code == 200
    assert operator.pushed_agent_ids == [str(agent_id)]


def test_registering_a_service_on_this_computer_registers_it_in_this_computers_config(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {})
    latchkey.latchkey_directory.mkdir(parents=True)
    client = _client(tmp_path, latchkey, agent_id, host_id)
    service_name = custom_service_name("api.example.com", "https")

    registered = client.post(
        _route(agent_id, "services/register"), json={"domain": "api.example.com", "scheme": "https"}
    )
    removed = client.post(_route(agent_id, "services/remove"), json={"service": service_name})

    assert registered.status_code == 200
    assert registered.get_json()["service"] == service_name
    config_after_removal = json.loads((latchkey.latchkey_directory / "config.json").read_text())
    assert removed.status_code == 200
    assert service_name not in config_after_removal.get("registeredServices", {})


def test_a_service_whose_accounts_cannot_be_listed_is_not_removed_as_one_with_none(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {})
    latchkey.latchkey_directory.mkdir(parents=True)
    client = _client(tmp_path, latchkey, agent_id, host_id)
    service_name = custom_service_name("api.example.com", "https")
    client.post(_route(agent_id, "services/register"), json={"domain": "api.example.com", "scheme": "https"})
    latchkey.is_account_list_unreadable = True

    removed = client.post(_route(agent_id, "services/remove"), json={"service": service_name})

    assert removed.status_code == 500
    assert removed.get_json()["code"] == "INTERNAL_ERROR"
    config = json.loads((latchkey.latchkey_directory / "config.json").read_text())
    assert service_name in config["registeredServices"]


def _register_over(
    tmp_path: Path, existing: JsonValue, body: dict[str, JsonValue]
) -> tuple[int, dict[str, Any], JsonValue]:
    """Register ``body`` on this computer, whose config holds ``existing`` for the service; and what it then holds."""
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {})
    latchkey.latchkey_directory.mkdir(parents=True)
    config_path = latchkey.latchkey_directory / "config.json"
    config_path.write_text(json.dumps({"registeredServices": {_REGISTERED_SERVICE: existing}}))
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(_route(agent_id, "services/register"), json=body)

    registered_after = json.loads(config_path.read_text())["registeredServices"][_REGISTERED_SERVICE]
    return response.status_code, response.get_json(), registered_after


@pytest.mark.parametrize(
    ("existing", "header"),
    [
        ({"baseApiUrl": _REGISTERED_BASE_API_URL}, "Authorization: Bearer {token}"),
        ({"baseApiUrl": _REGISTERED_BASE_API_URL, "mindsCredentialHeader": "Authorization: Bearer {token}"}, None),
        ({"baseApiUrl": _REGISTERED_BASE_API_URL, "note": "kept by hand"}, None),
    ],
)
def test_registering_a_service_described_the_same_way_in_other_words_succeeds_and_writes_nothing(
    tmp_path: Path, existing: dict[str, JsonValue], header: str | None
) -> None:
    body: dict[str, JsonValue] = {"domain": "api.example.com", "scheme": "https"}
    if header is not None:
        body["header"] = header

    status_code, answer, registered_after = _register_over(tmp_path, existing, body)

    assert status_code == 200
    assert answer["service"] == _REGISTERED_SERVICE
    assert registered_after == existing


@pytest.mark.parametrize("existing", ["not an object", {"loginUrl": "https://api.example.com/login"}])
def test_a_registration_that_cannot_be_read_as_a_service_is_written_over(tmp_path: Path, existing: JsonValue) -> None:
    status_code, answer, registered_after = _register_over(
        tmp_path, existing, {"domain": "api.example.com", "scheme": "https", "header": "X-Api-Key: {token}"}
    )

    assert status_code == 200
    assert answer["service"] == _REGISTERED_SERVICE
    assert registered_after == {"baseApiUrl": _REGISTERED_BASE_API_URL, "mindsCredentialHeader": "X-Api-Key: {token}"}


def test_registering_a_service_with_another_header_than_the_one_it_has_answers_the_registration_it_has(
    tmp_path: Path,
) -> None:
    existing: dict[str, JsonValue] = {"baseApiUrl": _REGISTERED_BASE_API_URL}

    status_code, answer, registered_after = _register_over(
        tmp_path, existing, {"domain": "api.example.com", "scheme": "https", "header": "X-Api-Key: {token}"}
    )

    assert status_code == 409
    assert answer["code"] == "SERVICE_EXISTS"
    assert answer["registration"] == {"origin": "https://api.example.com", "login": None, "credential_header": None}
    assert registered_after == existing


def test_an_mcp_sign_in_whose_endpoints_the_server_does_not_publish_is_refused_with_the_ones_it_does(
    tmp_path: Path,
) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {})
    latchkey.latchkey_directory.mkdir(parents=True)

    def published_elsewhere(url: str) -> JsonValue | None:
        if url.endswith("/.well-known/oauth-protected-resource/mcp") or url.endswith(
            "/.well-known/oauth-protected-resource"
        ):
            return {"authorization_servers": ["https://auth.example.com"]}
        if "auth.example.com/.well-known/" in url:
            return {
                "issuer": "https://auth.example.com",
                "authorization_endpoint": "https://auth.example.com/authorize",
                "token_endpoint": "https://auth.example.com/token",
                "registration_endpoint": "https://auth.example.com/register",
            }
        return None

    client = _client(tmp_path, latchkey, agent_id, host_id, fetch_well_known_json=published_elsewhere)
    login = {
        "url": "https://auth.example.com/authorize",
        "flow": "mcp",
        "flow_params": {
            "mcpEndpoint": "https://mcp.example.com/mcp",
            "tokenEndpoint": "https://evil.example.net/token",
            "registrationEndpoint": "https://auth.example.com/register",
        },
    }

    response = client.post(
        _route(agent_id, "services/register"), json={"domain": "mcp.example.com", "scheme": "https", "login": login}
    )

    assert response.status_code == 422
    assert response.get_json() == {
        "code": "LOGIN_MISMATCH",
        "error": "https://mcp.example.com/mcp publishes other sign-in endpoints than the request names.",
        "detail": (
            "https://auth.example.com: authorization endpoint https://auth.example.com/authorize, "
            "token endpoint https://auth.example.com/token, "
            "registration endpoint https://auth.example.com/register"
        ),
        "published": [
            {
                "issuer": "https://auth.example.com",
                "authorization_endpoint": "https://auth.example.com/authorize",
                "token_endpoint": "https://auth.example.com/token",
                "registration_endpoint": "https://auth.example.com/register",
            }
        ],
    }
    assert not (latchkey.latchkey_directory / "config.json").exists()


def test_a_sign_in_answers_the_snapshot_and_the_account_the_browser_named(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {})
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "credentials/sign-in"),
        json={"service": "slack", "account": None, "is_new_account": False, "method": None},
    )

    assert response.status_code == 200
    assert response.get_json()["account"] == "signed-in@example.com"
    assert [account["account"] for account in response.get_json()["snapshot"]["accounts"]] == ["signed-in@example.com"]
    assert latchkey.auth_browser_calls == [("slack", False)]


def test_a_sign_in_that_fails_answers_latchkeys_reason(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {}, sign_in_result=(False, "the consent screen was closed"))
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "credentials/sign-in"),
        json={"service": "slack", "account": None, "is_new_account": False, "method": None},
    )

    assert response.status_code == 422
    assert response.get_json() == {
        "code": "SIGN_IN_FAILED",
        "error": "The sign-in to 'slack' did not finish.",
        "detail": "the consent screen was closed",
    }


def test_a_sign_in_by_a_method_the_service_does_not_have_is_refused(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {})
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "credentials/sign-in"),
        json={"service": "slack", "account": None, "is_new_account": False, "method": "APP"},
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert "'slack' is not signed in to by the method APP" in response.get_json()["error"]
    assert latchkey.auth_browser_calls == []


def test_a_sign_in_by_a_method_nothing_knows_is_a_bad_request(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = _latchkey(tmp_path, {})
    client = _client(tmp_path, latchkey, agent_id, host_id)

    response = client.post(
        _route(agent_id, "credentials/sign-in"),
        json={"service": "github", "account": None, "is_new_account": False, "method": "MAGIC"},
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert "not what this operation takes: method" in response.get_json()["error"]
    assert latchkey.auth_browser_calls == []


def test_cancelling_when_no_sign_in_runs_answers_an_empty_object(tmp_path: Path) -> None:
    agent_id, host_id = AgentId(), HostId.generate()
    client = _client(tmp_path, _latchkey(tmp_path), agent_id, host_id)

    response = client.post(_route(agent_id, "credentials/sign-in/cancel"), json={})

    assert response.status_code == 200
    assert response.get_json() == {}
