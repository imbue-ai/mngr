"""Tests for the routes that grant and deny a pending permission request, wired into ``app.py``.

Drives the Flask app via the test client with a handler that records what it
was asked, so the dispatch is exercised without any handler's side effects.
"""

import uuid
from collections.abc import Callable
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest
from flask import Flask
from flask import Request
from flask import Response
from flask.testing import FlaskClient
from pydantic import ConfigDict
from pydantic import Field
from pydantic import JsonValue
from pydantic import SecretStr
from pydantic import SkipValidation

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.app import _build_requests_payload
from imbue.minds.desktop_client.app import create_desktop_client
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.cookie_manager import create_session_cookie
from imbue.minds.desktop_client.latchkey.gateway_client import AccountsRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import PermissionEffect
from imbue.minds.desktop_client.latchkey.gateway_client import StreamedPermissionRequest
from imbue.minds.desktop_client.latchkey.handlers.accounts import AccountsPermissionGrantHandler
from imbue.minds.desktop_client.latchkey.handlers.resolution import carry_grant_to_machine
from imbue.minds.desktop_client.latchkey.latchkey_access import LatchkeyAccess
from imbue.minds.desktop_client.latchkey.machine_access import MACHINE_NEWER_FAILURE
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_requests import HeldRequest
from imbue.minds.desktop_client.latchkey.machine_requests import MachineHeldRequests
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequest
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequestsReading
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import DoorwayAnswer
from imbue.minds.desktop_client.latchkey.mock_doorway_machine_test import DoorwayMachine
from imbue.minds.desktop_client.latchkey.mock_latchkey_binary_test import build_operator_over_one_machine
from imbue.minds.desktop_client.latchkey.pending_requests import MachineAwarePendingRequests
from imbue.minds.desktop_client.latchkey.response_events import RequestStatus
from imbue.minds.desktop_client.latchkey.response_events import create_request_response_event
from imbue.minds.desktop_client.latchkey.response_events import load_response_events
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FakeLatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.testing import build_latchkey_access
from imbue.minds.desktop_client.latchkey.testing import build_machine_request
from imbue.minds.desktop_client.latchkey.testing import link_permissions_handle_to_host
from imbue.minds.desktop_client.latchkey.testing import machine_requests_held_for
from imbue.minds.desktop_client.mock_machine_operator_test import RecordingMachineOperator
from imbue.minds.desktop_client.mock_machine_operator_test import build_machine_operator_over
from imbue.minds.desktop_client.mock_machine_operator_test import build_recording_machine_operator
from imbue.minds.desktop_client.request_handler import RequestDetailPayload
from imbue.minds.desktop_client.request_handler import RequestEventHandler
from imbue.minds.desktop_client.request_handler import UiUnsupportedDetail
from imbue.minds.desktop_client.responses import make_response
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.testing import DistinctWorkspacesResolver
from imbue.minds.desktop_client.testing import StaticPendingRequests
from imbue.minds.desktop_client.testing import WorkspaceOnOwnHost
from imbue.minds.desktop_client.testing import create_accounts_permission_request
from imbue.minds.desktop_client.testing import create_predefined_permission_request
from imbue.minds.desktop_client.testing import script_exit_stdout
from imbue.minds.desktop_client.ui_api_inbox import displayable_pending_requests
from imbue.minds.desktop_client.ui_api_inbox import workspaces_of_requests
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.computer_policy import has_taken_over_computer_policy
from imbue.mngr_latchkey.remote._mirror import record_machine_as_newer
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.store import load_permissions
from imbue.mngr_latchkey.store import permissions_path_for_host

_OTHER_REQUEST_TYPE = "OTHER"


def _make_other_request_event(agent_id: str) -> StreamedPermissionRequest:
    """Build a pending request of an unclaimed ``request_type`` for dispatcher tests."""
    return StreamedPermissionRequest(
        request_id=f"req-{uuid.uuid4().hex}",
        agent_id=agent_id,
        rationale="dispatcher test",
        request_type=_OTHER_REQUEST_TYPE,
        payload=AccountsRequestPayload(),
        target="/tmp/permissions.json",
        effect=PermissionEffect(),
    )


class _HostKnownStaticResolver(StaticBackendResolver):
    """``StaticBackendResolver`` that reports a configurable ``host_id`` for every agent.

    Latchkey permissions are stored per-host (see
    :func:`permissions_path_for_host`), so the route layer maps the
    incoming agent_id to a host_id via the backend resolver before
    applying a grant. The default ``StaticBackendResolver`` reports
    ``host_id="localhost"`` which isn't a valid :class:`HostId`; this
    subclass lets tests pretend the resolver has seen the agent and
    knows its host so the grant POST does not 503.
    """

    fixed_host_id: HostId = Field(description="Host id the resolver reports for every agent.")
    known_agent_ids: tuple[AgentId, ...] = Field(
        default=(),
        description="Agents the resolver claims to know; others still return None.",
    )

    def list_known_agent_ids(self) -> tuple[AgentId, ...]:
        return self.known_agent_ids

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        if agent_id not in self.known_agent_ids:
            return None
        return AgentDisplayInfo(agent_name=str(agent_id), host_id=str(self.fixed_host_id))

    def get_workspace_name(self, agent_id: AgentId) -> str | None:
        # A name per known agent so the inbox attributes each
        # pending request to its workspace (via the shared workspace name).
        if agent_id not in self.known_agent_ids:
            return None
        return f"ws-{agent_id}"


def test_requests_payload_excludes_unresolvable_hosts(tmp_path: Path) -> None:
    """The SSE badge payload counts only requests whose host is resolvable.

    The badge count and the rendered cards are driven off the same filter,
    so a request from a since-stopped machine neither inflates the badge
    nor appears in the panel.
    """
    known_agent = AgentId()
    stopped_agent = AgentId()
    visible_request = create_predefined_permission_request(
        agent_id=str(known_agent),
        scope="slack-api",
        rationale="visible",
    )
    hidden_request = create_predefined_permission_request(
        agent_id=str(stopped_agent),
        scope="slack-api",
        rationale="hidden",
    )
    inbox = StaticPendingRequests(
        pending=(
            visible_request,
            hidden_request,
        )
    )
    backend_resolver = _HostKnownStaticResolver(
        url_by_agent_and_service={},
        fixed_host_id=HostId(),
        known_agent_ids=(known_agent,),
    )

    displayable = displayable_pending_requests(inbox, backend_resolver)
    payload = _build_requests_payload(displayable, workspaces_of_requests(displayable, inbox, backend_resolver, None))

    assert [req.request_id for req in displayable] == [visible_request.request_id]
    assert payload["count"] == 1
    assert payload["request_ids"] == [visible_request.request_id]


class _StubOtherHandler(RequestEventHandler):
    """Records the request events it is asked to grant or deny.

    Used to verify the unified ``/requests/{id}/{grant,deny}`` dispatcher
    forwards to the handler whose ``handles_request_type`` matches the
    event, without exercising any real handler side effects.
    """

    grant_event_ids: list[str] = Field(default_factory=list)
    deny_event_ids: list[str] = Field(default_factory=list)

    def handles_request_type(self) -> str:
        return _OTHER_REQUEST_TYPE

    def kind_label(self) -> str:
        return "other"

    def display_name_for_event(self, permission_request: StreamedPermissionRequest) -> str:
        return ""

    def build_request_detail_payload(
        self,
        permission_request: StreamedPermissionRequest,
        backend_resolver: BackendResolverInterface,
        workspace_agent_id: str,
        workspace_name: str,
    ) -> RequestDetailPayload:
        return UiUnsupportedDetail(message="stub")

    def apply_grant_request(
        self,
        request: Request,
        permission_request: StreamedPermissionRequest,
        is_kept_on_machine: bool,
        workspace_agent_id: str,
    ) -> Response:
        self.grant_event_ids.append(permission_request.request_id)
        return make_response(content="granted", status_code=200)

    def apply_deny_request(
        self, request: Request, permission_request: StreamedPermissionRequest, is_kept_on_machine: bool
    ) -> Response:
        self.deny_event_ids.append(permission_request.request_id)
        return make_response(content="denied", status_code=200)


def _build_authenticated_client_with_handlers(
    tmp_path: Path,
    handlers: tuple[RequestEventHandler, ...],
    inbox: StaticPendingRequests,
    known_agent_ids: tuple[AgentId, ...] = (),
    host_id: HostId | None = None,
    machine_operator: MachineOperator | None = None,
    latchkey_access: LatchkeyAccess | None = None,
    is_authenticated: bool = True,
    # Where the agents are placed, or None for ``known_agent_ids`` on one host.
    backend_resolver: BackendResolverInterface | None = None,
) -> FlaskClient:
    auth_dir = tmp_path / "auth"
    auth_store = FileAuthStore(data_directory=auth_dir)
    if backend_resolver is None:
        backend_resolver = (
            _HostKnownStaticResolver(
                url_by_agent_and_service={},
                fixed_host_id=host_id or HostId(),
                known_agent_ids=known_agent_ids,
            )
            if known_agent_ids
            else StaticBackendResolver(url_by_agent_and_service={})
        )
    paths = InstallationPaths(data_dir=tmp_path)
    app = create_desktop_client(
        auth_store=auth_store,
        backend_resolver=backend_resolver,
        http_client=None,
        paths=paths,
        pending_requests=inbox,
        request_event_handlers=handlers,
        machine_operator=machine_operator,
        latchkey_access=latchkey_access,
    )
    client = app.test_client()
    if is_authenticated:
        client.set_cookie(SESSION_COOKIE_NAME, create_session_cookie(signing_key=auth_store.get_signing_key()))
    return client


def _client_with_one_pending_request(
    tmp_path: Path,
    machine_operator: MachineOperator | None = None,
    is_authenticated: bool = True,
) -> tuple[FlaskClient, _StubOtherHandler, StreamedPermissionRequest, StaticPendingRequests]:
    agent_id = AgentId()
    pending_request = _make_other_request_event(agent_id=str(agent_id))
    inbox = StaticPendingRequests(pending=(pending_request,))
    handler = _StubOtherHandler()
    client = _build_authenticated_client_with_handlers(
        tmp_path,
        handlers=(handler,),
        inbox=inbox,
        known_agent_ids=(agent_id,),
        machine_operator=machine_operator,
        is_authenticated=is_authenticated,
    )
    return client, handler, pending_request, inbox


def test_dispatcher_routes_a_verdict_to_the_handler_that_claims_the_requests_kind(tmp_path: Path) -> None:
    client, handler, pending_request, _inbox = _client_with_one_pending_request(tmp_path)

    granted = client.post(f"/requests/{pending_request.request_id}/grant")
    denied = client.post(f"/requests/{pending_request.request_id}/deny")

    assert (granted.status_code, denied.status_code) == (200, 200)
    assert handler.grant_event_ids == [pending_request.request_id]
    assert handler.deny_event_ids == [pending_request.request_id]


def test_dispatcher_refuses_a_kind_no_handler_claims(tmp_path: Path) -> None:
    """A request for a third-party service has no handler: the front end approves it as operations."""
    agent_id = AgentId()
    third_party_request = create_predefined_permission_request(
        agent_id=str(agent_id), scope="slack-api", rationale="reason"
    )
    handler = _StubOtherHandler()
    client = _build_authenticated_client_with_handlers(
        tmp_path,
        handlers=(handler,),
        inbox=StaticPendingRequests(pending=(third_party_request,)),
        known_agent_ids=(agent_id,),
    )

    response = client.post(f"/requests/{third_party_request.request_id}/grant")

    assert response.status_code == 400
    assert handler.grant_event_ids == []


def test_a_grant_reads_the_machine_before_the_handler_runs_and_a_denial_does_not(tmp_path: Path) -> None:
    operator = build_recording_machine_operator(
        FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent")
    )
    client, _handler, pending_request, _inbox = _client_with_one_pending_request(tmp_path, machine_operator=operator)

    client.post(f"/requests/{pending_request.request_id}/deny")
    assert operator.refreshed_agent_ids == []

    client.post(f"/requests/{pending_request.request_id}/grant")
    assert operator.refreshed_agent_ids == [pending_request.agent_id]


def _client_and_operator_over_workspaces(
    tmp_path: Path,
    latchkey: FakeAccountsLatchkey,
    workspaces: tuple[WorkspaceOnOwnHost, ...],
    inbox: StaticPendingRequests,
) -> tuple[FlaskClient, RecordingMachineOperator]:
    """An app over workspaces on hosts of their own, whose operator records the machines a verdict reaches."""
    backend_resolver = DistinctWorkspacesResolver(url_by_agent_and_service={}, workspaces=workspaces)
    operator = build_recording_machine_operator(latchkey, backend_resolver=backend_resolver)
    client = _build_authenticated_client_with_handlers(
        tmp_path,
        handlers=(_StubOtherHandler(),),
        inbox=inbox,
        machine_operator=operator,
        latchkey_access=build_latchkey_access(tmp_path / "data", latchkey),
        backend_resolver=backend_resolver,
    )
    return client, operator


def test_a_grant_reads_the_machine_of_the_workspace_a_request_was_filed_from_whatever_agent_it_names(
    tmp_path: Path,
) -> None:
    """Nothing holds the agent a request names to the workspace that files it, and the grant is the filer's."""
    filer = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="filer-ws", accent="#1f7a4d")
    named = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="named-ws", accent="#a13d63")
    latchkey = FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent")
    # This computer's gateway records the file the filing agent's own token names.
    handle = link_permissions_handle_to_host(latchkey.plugin_data_dir, filer.host_id)
    unfiled = _make_other_request_event(agent_id=str(named.agent_ids[0]))
    pending_request = unfiled.model_copy_update(to_update(unfiled.field_ref().target, str(handle)))
    client, operator = _client_and_operator_over_workspaces(
        tmp_path, latchkey, (named, filer), StaticPendingRequests(pending=(pending_request,))
    )

    response = client.post(f"/requests/{pending_request.request_id}/grant")

    assert response.status_code == 200
    assert operator.refreshed_agent_ids == [str(filer.agent_ids[0])]


def test_a_grant_of_a_request_its_machine_keeps_takes_over_the_keeping_workspaces_policy_whatever_agent_it_names(
    tmp_path: Path,
) -> None:
    keeper = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="keeper-ws", accent="#1f7a4d")
    named = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="named-ws", accent="#a13d63")
    latchkey = FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent")
    latchkey.latchkey_directory.mkdir()
    # The keeper's machine keeps a policy of its own; the named workspace has no machine at all.
    store_machine_encryption_key(latchkey.plugin_data_dir, keeper.host_id, SecretStr("machine-key-4471"))
    record_operations_named_by_machine(
        latchkey.plugin_data_dir, keeper.host_id, frozenset({"snapshot", "policy.route", "requests"})
    )
    pending_request = _make_other_request_event(agent_id=str(named.agent_ids[0]))
    unlisted = build_machine_request(pending_request.agent_id, "accounts", {}, devices="*")
    kept = unlisted.model_copy_update(to_update(unlisted.field_ref().request_id, pending_request.request_id))
    client, _operator = _client_and_operator_over_workspaces(
        tmp_path,
        latchkey,
        (named, keeper),
        StaticPendingRequests(pending=(pending_request,), held=(HeldRequest(host_id=keeper.host_id, request=kept),)),
    )
    assert not has_taken_over_computer_policy(latchkey.plugin_data_dir, keeper.host_id)

    response = client.post(f"/requests/{pending_request.request_id}/grant")

    assert response.status_code == 200
    assert has_taken_over_computer_policy(latchkey.plugin_data_dir, keeper.host_id)


def test_a_grant_whose_machine_cannot_be_read_answers_502_and_leaves_the_request_to_the_user(tmp_path: Path) -> None:
    operator = build_recording_machine_operator(
        FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent"),
        refresh_refusal="the machine did not answer",
    )
    client, handler, pending_request, _inbox = _client_with_one_pending_request(tmp_path, machine_operator=operator)

    response = client.post(f"/requests/{pending_request.request_id}/grant")

    assert response.status_code == 502
    assert handler.grant_event_ids == []


class _GatewayApprovingWhileTheMachineIsReadAgain(FakeLatchkeyGatewayClient):
    """A gateway client that runs ``on_approve`` as it approves: where a test has something happen in the middle of a grant."""

    on_approve: Callable[[], object] = Field(description="Called before each approval is applied")

    def approve_permission_request(
        self,
        request_id: str,
        override_body: Mapping[str, JsonValue] | None = None,
    ) -> None:
        self.on_approve()
        super().approve_permission_request(request_id, override_body=override_body)


class _ArrangedOverOwnPolicy(FrozenModel):
    """An app over one workspace whose machine keeps its own policy and one pending request, with its stand-ins."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    app: SkipValidation[Flask]
    client: SkipValidation[FlaskClient]
    operator: SkipValidation[MachineOperator]
    machine: SkipValidation[DoorwayMachine]
    access: SkipValidation[LatchkeyAccess]
    held_requests: SkipValidation[MachineHeldRequests]
    own_queue: SkipValidation[StaticPendingRequests]
    mngr_caller: SkipValidation[RecordingMngrCaller]
    kept: MachineRequest
    host_id: HostId
    data_dir: Path
    policy_path: Path


def _arrange_over_a_machine_that_keeps_its_own_policy(
    tmp_path: Path,
    concurrency_group: ConcurrencyGroup,
    # Run with what this computer holds of the machine's requests, as this computer's gateway approves the request.
    on_approve: Callable[[MachineHeldRequests, HostId], object],
) -> _ArrangedOverOwnPolicy:
    agent_id, host_id = AgentId(), HostId.generate()
    latchkey = FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent")
    latchkey.latchkey_directory.mkdir()
    store_machine_encryption_key(latchkey.plugin_data_dir, host_id, SecretStr("machine-key-4471"))
    record_operations_named_by_machine(
        latchkey.plugin_data_dir, host_id, frozenset({"snapshot", "policy.route", "requests"})
    )
    machine = DoorwayMachine(
        answer_by_path={"doorway/v1/snapshot": DoorwayAnswer(status_code=200, body={"grants_before_split": None})}
    )
    operator, backend_resolver = build_operator_over_one_machine(
        latchkey, host_id, agent_id, cast(OuterHostInterface, machine)
    )
    kept = build_machine_request(str(agent_id), "accounts", {}, devices="*")
    held_requests = machine_requests_held_for(host_id, pending=(kept,))
    gateway_client = _GatewayApprovingWhileTheMachineIsReadAgain(on_approve=lambda: on_approve(held_requests, host_id))
    own_queue = StaticPendingRequests()
    mngr_caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=script_exit_stdout(0)))
    data_dir = tmp_path / "data"
    access = build_latchkey_access(
        data_dir, latchkey, gateway_client=gateway_client, mngr_caller=mngr_caller, concurrency_group=concurrency_group
    )
    auth_store = FileAuthStore(data_directory=tmp_path / "auth")
    app = create_desktop_client(
        auth_store=auth_store,
        backend_resolver=backend_resolver,
        http_client=None,
        paths=InstallationPaths(data_dir=data_dir),
        pending_requests=MachineAwarePendingRequests(
            own_queue=own_queue,
            held_requests=held_requests,
            plugin_data_dir=latchkey.plugin_data_dir,
            device_id="device-6b0f12",
        ),
        request_event_handlers=(
            AccountsPermissionGrantHandler(
                data_dir=data_dir,
                latchkey=latchkey,
                gateway_client=gateway_client,
                mngr_message_sender=access.mngr_message_sender,
                push_permissions_to_machine=operator.push_permissions,
            ),
        ),
        machine_operator=operator,
        latchkey_access=access,
    )
    client = app.test_client()
    client.set_cookie(SESSION_COOKIE_NAME, create_session_cookie(signing_key=auth_store.get_signing_key()))
    return _ArrangedOverOwnPolicy(
        app=app,
        client=client,
        operator=operator,
        machine=machine,
        access=access,
        held_requests=held_requests,
        own_queue=own_queue,
        mngr_caller=mngr_caller,
        kept=kept,
        host_id=host_id,
        data_dir=data_dir,
        policy_path=permissions_path_for_host(latchkey.plugin_data_dir, host_id),
    )


def _stop_listing_every_request(held_requests: MachineHeldRequests, host_id: HostId) -> None:
    """What the reader does when another of the user's computers answered the machine's last pending request."""
    held_requests.record(host_id, MachineRequestsReading())


def test_a_grant_of_a_request_its_machine_stops_listing_meanwhile_is_still_a_grant(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Whether a request is its machine's to record is decided once, however this computer's reading of it moves."""
    arranged = _arrange_over_a_machine_that_keeps_its_own_policy(
        tmp_path, root_concurrency_group, on_approve=_stop_listing_every_request
    )

    response = arranged.client.post(f"/requests/{arranged.kept.request_id}/grant")

    assert response.status_code == 200
    assert response.get_json()["outcome"] == "GRANTED"
    assert f"request_id: {arranged.kept.request_id}" in response.get_json()["message"]
    policy = load_permissions(arranged.policy_path)
    assert "minds-accounts-read" in [name for rule in policy.rules for name in rule.get("latchkey-self", [])]
    # The grant is in this computer's own policy: nothing is pushed to the machine, and no verdict is recorded here.
    assert [request.path for request in arranged.machine.received] == ["doorway/v1/snapshot"]
    assert arranged.own_queue.recorded == []
    assert load_response_events(arranged.data_dir) == []
    assert arranged.mngr_caller.calls == []


def test_a_grant_into_a_policy_that_is_this_computers_own_is_carried_to_no_machine(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A request this computer's gateway keeps for such a host, from before its machine kept its own."""
    arranged = _arrange_over_a_machine_that_keeps_its_own_policy(
        tmp_path, root_concurrency_group, on_approve=lambda held_requests, host_id: None
    )
    arranged.operator.take_over_own_policy(arranged.kept.agent_id)
    kept_by_this_computers_gateway = create_accounts_permission_request(
        agent_id=arranged.kept.agent_id, rationale="reason"
    )

    with arranged.app.app_context():
        failure = carry_grant_to_machine(
            arranged.operator.push_permissions,
            arranged.access.mngr_message_sender,
            arranged.data_dir,
            kept_by_this_computers_gateway,
            is_kept_on_machine=False,
            workspace_agent_id=arranged.kept.agent_id,
        )

    assert arranged.policy_path.is_file()
    assert failure is None
    assert arranged.own_queue.recorded == []
    assert [request.path for request in arranged.machine.received] == ["doorway/v1/snapshot"]


@pytest.mark.witnesses("remote-compatibility.newer-machine-request-stays-pending")
@pytest.mark.parametrize("action", ["grant", "deny"])
def test_a_verdict_on_a_request_of_a_machine_recorded_as_newer_names_the_update_and_keeps_it_pending(
    tmp_path: Path, action: str
) -> None:
    """This build leaves such a machine alone, so neither verdict is applied: an updated computer answers it.

    A denial recorded here could not be carried to the machine, which would
    go on showing the request as open to the user's other computers.
    """
    agent_id, host_id = AgentId(), HostId()
    pending_request = _make_other_request_event(agent_id=str(agent_id))
    inbox = StaticPendingRequests(pending=(pending_request,))
    handler = _StubOtherHandler()
    latchkey = FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent")
    record_machine_as_newer(latchkey.plugin_data_dir, host_id)
    operator = build_machine_operator_over(
        latchkey,
        _HostKnownStaticResolver(url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)),
    )
    client = _build_authenticated_client_with_handlers(
        tmp_path,
        handlers=(handler,),
        inbox=inbox,
        known_agent_ids=(agent_id,),
        host_id=host_id,
        machine_operator=operator,
    )

    response = client.post(f"/requests/{pending_request.request_id}/{action}")

    assert response.status_code == 502
    body = response.get_json()
    assert body["error"] == MACHINE_NEWER_FAILURE.message
    assert body["remedy"] == "UPDATE_APP"
    assert handler.grant_event_ids == []
    assert handler.deny_event_ids == []
    assert [request.request_id for request in inbox.list_pending()] == [pending_request.request_id]


def test_a_verdict_on_an_answered_request_is_refused(tmp_path: Path) -> None:
    client, handler, pending_request, inbox = _client_with_one_pending_request(tmp_path)
    inbox.record_response(
        create_request_response_event(
            request_event_id=pending_request.request_id, status=RequestStatus.DENIED, agent_id=pending_request.agent_id
        )
    )

    granted = client.post(f"/requests/{pending_request.request_id}/grant")
    denied = client.post(f"/requests/{pending_request.request_id}/deny")

    assert (granted.status_code, denied.status_code) == (409, 409)
    assert granted.get_json()["is_request_resolved"] is True
    assert handler.grant_event_ids == []
    assert handler.deny_event_ids == []


def test_a_verdict_without_a_session_is_refused(tmp_path: Path) -> None:
    client, handler, pending_request, _inbox = _client_with_one_pending_request(tmp_path, is_authenticated=False)

    response = client.post(f"/requests/{pending_request.request_id}/grant")

    assert response.status_code == 403
    assert handler.grant_event_ids == []


def test_notifications_snapshot_tracks_a_request_from_arrival_to_approval(tmp_path: Path) -> None:
    """The channel snapshot's notifications frame is derived end-to-end from the pending requests."""
    agent_id = AgentId()
    request = create_predefined_permission_request(
        agent_id=str(agent_id), scope="slack-api", rationale="Needs to read the team channel."
    )
    inbox = StaticPendingRequests(pending=(request,))
    client = _build_authenticated_client_with_handlers(
        tmp_path,
        handlers=(),
        inbox=inbox,
        known_agent_ids=(agent_id,),
        latchkey_access=build_latchkey_access(
            tmp_path, FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent")
        ),
    )
    publisher = get_state(client.application).ui_publisher
    assert publisher is not None

    snapshot = publisher.build_snapshot(LOCAL_PROFILE_USER_ID)

    assert snapshot.notifications.unresolved_count == 1
    (entry,) = snapshot.notifications.entries
    assert entry.request_id == request.request_id
    assert entry.is_resolved is False
    assert entry.title == "Slack"
    assert entry.body == "Needs to read the team channel."
    assert entry.workspace_name == f"ws-{agent_id}"
    assert entry.service_name == "slack"

    inbox.record_response(
        create_request_response_event(
            request_event_id=request.request_id, status=RequestStatus.GRANTED, agent_id=str(agent_id)
        )
    )

    resolved_snapshot = publisher.build_snapshot(LOCAL_PROFILE_USER_ID)
    assert resolved_snapshot.notifications.unresolved_count == 0
    (resolved_entry,) = resolved_snapshot.notifications.entries
    assert resolved_entry.is_resolved is True
    assert resolved_entry.outcome == "approved"
