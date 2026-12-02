import json
from collections.abc import Mapping
from datetime import datetime
from datetime import timezone
from pathlib import Path

from flask import Flask
from flask.testing import FlaskClient
from pydantic import ConfigDict
from pydantic import Field
from pydantic import JsonValue
from pydantic import SecretStr
from pydantic import SkipValidation

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.minds.desktop_client.app import _build_requests_payload
from imbue.minds.desktop_client.app import _derive_ui_requests_and_notifications_messages
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.conftest import make_shared_with_me_store_for_test
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClientError
from imbue.minds.desktop_client.latchkey.gateway_client import StreamedPermissionRequest
from imbue.minds.desktop_client.latchkey.handlers.accounts import AccountsPermissionGrantHandler
from imbue.minds.desktop_client.latchkey.handlers.messaging import MngrMessageSender
from imbue.minds.desktop_client.latchkey.machine_access import MACHINE_NEWER_FAILURE
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_requests import MachineRequest
from imbue.minds.desktop_client.latchkey.machine_requests import MachineVerdict
from imbue.minds.desktop_client.latchkey.pending_requests import MachineAwarePendingRequests
from imbue.minds.desktop_client.latchkey.response_events import RequestStatus
from imbue.minds.desktop_client.latchkey.response_events import create_request_response_event
from imbue.minds.desktop_client.latchkey.response_events import load_response_events
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FakeLatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.testing import MACHINE_REQUEST_FILED_AT
from imbue.minds.desktop_client.latchkey.testing import OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
from imbue.minds.desktop_client.latchkey.testing import build_latchkey_access
from imbue.minds.desktop_client.latchkey.testing import build_machine_request
from imbue.minds.desktop_client.latchkey.testing import leave_permissions_on_this_computer
from imbue.minds.desktop_client.latchkey.testing import link_permissions_handle_to_host
from imbue.minds.desktop_client.latchkey.testing import machine_requests_held_for
from imbue.minds.desktop_client.mock_machine_operator_test import build_machine_operator_over
from imbue.minds.desktop_client.testing import DistinctWorkspacesResolver
from imbue.minds.desktop_client.testing import StaticPendingRequests
from imbue.minds.desktop_client.testing import WorkspaceOnOwnHost
from imbue.minds.desktop_client.testing import create_accounts_permission_request
from imbue.minds.desktop_client.testing import create_custom_service_permission_request
from imbue.minds.desktop_client.testing import create_predefined_permission_request
from imbue.minds.desktop_client.testing import script_exit_stdout
from imbue.minds.desktop_client.ui_api_inbox import workspaces_of_requests
from imbue.minds.desktop_client.workspace_color import DEFAULT_WORKSPACE_COLOR
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.remote._mirror import record_machine_as_newer
from imbue.mngr_latchkey.remote._mirror import store_machine_encryption_key
from imbue.mngr_latchkey.remote.credentials import record_operations_named_by_machine
from imbue.mngr_latchkey.store import load_permissions
from imbue.mngr_latchkey.store import permissions_path_for_host

_NOTICE = "Slack is yours to read. (resolution: granted, request_id: {request_id})"
_FILED_AT = datetime(2026, 11, 28, 0, 54, 44, 270000, tzinfo=timezone.utc)


class _WorkspaceResolver(StaticBackendResolver):
    """Places the known agents in one workspace on one host, whose primary agent is the first of them."""

    known_agent_ids: tuple[AgentId, ...] = Field(default=())
    host_id: HostId = Field(default_factory=HostId.generate)

    def list_known_agent_ids(self) -> tuple[AgentId, ...]:
        return self.known_agent_ids

    def list_known_workspace_ids(self) -> tuple[AgentId, ...]:
        return self.known_agent_ids[:1]

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        if agent_id not in self.known_agent_ids:
            return None
        return AgentDisplayInfo(agent_name=str(agent_id), host_id=str(self.host_id))

    def get_workspace_name(self, agent_id: AgentId) -> str | None:
        return "doorway-1" if agent_id in self.known_agent_ids else None


class _SameNameWorkspacesResolver(StaticBackendResolver):
    """Places each workspace on a host of its own, all under one name; a workspace's primary agent is its first."""

    agent_ids_by_host_id: dict[HostId, tuple[AgentId, ...]] = Field(default_factory=dict)

    def list_known_agent_ids(self) -> tuple[AgentId, ...]:
        return tuple(agent_id for agent_ids in self.agent_ids_by_host_id.values() for agent_id in agent_ids)

    def list_known_workspace_ids(self) -> tuple[AgentId, ...]:
        return tuple(agent_ids[0] for agent_ids in self.agent_ids_by_host_id.values())

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        for host_id, agent_ids in self.agent_ids_by_host_id.items():
            if agent_id in agent_ids:
                return AgentDisplayInfo(agent_name=str(agent_id), host_id=str(host_id))
        return None

    def get_workspace_name(self, agent_id: AgentId) -> str | None:
        return "doorway-1" if agent_id in self.list_known_agent_ids() else None


class _Arranged(FrozenModel):
    """An app with pending requests, and the stand-ins a verdict on one reaches."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: SkipValidation[FlaskClient]
    app: SkipValidation[Flask]
    inbox: SkipValidation[StaticPendingRequests]
    gateway_client: SkipValidation[FakeLatchkeyGatewayClient]
    mngr_caller: SkipValidation[RecordingMngrCaller]
    data_dir: Path


def _latchkey_of_the_app_under(tmp_path: Path) -> FakeAccountsLatchkey:
    """This computer's latchkey as :func:`_arrange` builds it, whose store holds each host's policy."""
    return FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent")


def _arrange(
    tmp_path: Path,
    pending: tuple[StreamedPermissionRequest, ...],
    agent_ids: tuple[AgentId, ...],
    concurrency_group: ConcurrencyGroup,
    is_authenticated: bool = True,
    # Where the agents are placed, or None for one workspace on one host that holds all of ``agent_ids``.
    backend_resolver: BackendResolverInterface | None = None,
    machine_operator: MachineOperator | None = None,
) -> _Arranged:
    data_dir = tmp_path / "data"
    gateway_client = FakeLatchkeyGatewayClient()
    # Answers as a chat that took the message, so the sender stops at its first attempt.
    mngr_caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=script_exit_stdout(0)))
    inbox = StaticPendingRequests(pending=pending)
    latchkey = _latchkey_of_the_app_under(tmp_path)
    access = build_latchkey_access(
        data_dir,
        latchkey,
        gateway_client=gateway_client,
        mngr_caller=mngr_caller,
        concurrency_group=concurrency_group,
    )
    client, app, _auth_store = build_desktop_client_for_test(
        tmp_path / "app",
        is_authenticated=is_authenticated,
        backend_resolver=(
            backend_resolver
            if backend_resolver is not None
            else _WorkspaceResolver(url_by_agent_and_service={}, known_agent_ids=agent_ids)
        ),
        pending_requests=inbox,
        latchkey_access=access,
        machine_operator=machine_operator,
        # As the app is built: its gate reads every request's body before the handler does.
        shared_with_me_store=make_shared_with_me_store_for_test(tmp_path / "shared", None),
        request_event_handlers=(
            AccountsPermissionGrantHandler(
                data_dir=data_dir,
                latchkey=latchkey,
                gateway_client=gateway_client,
                mngr_message_sender=MngrMessageSender(
                    mngr_caller=RecordingMngrCaller(), concurrency_group=concurrency_group
                ),
                push_permissions_to_machine=leave_permissions_on_this_computer,
            ),
        ),
    )
    return _Arranged(
        client=client,
        app=app,
        inbox=inbox,
        gateway_client=gateway_client,
        mngr_caller=mngr_caller,
        data_dir=data_dir,
    )


def _request_route(agent_id: AgentId, request_id: str, suffix: str = "") -> str:
    return f"/ui/api/workspaces/{agent_id}/machine/requests/{request_id}{suffix}"


def test_the_list_answers_each_displayable_request_in_the_shape_every_kind_shares(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    primary_agent_id, filing_agent_id = AgentId(), AgentId()
    unfiled_request = create_predefined_permission_request(
        agent_id=str(filing_agent_id), scope="slack-api", rationale="Needs the team channel."
    )
    slack_request = unfiled_request.model_copy_update(to_update(unfiled_request.field_ref().created_at, _FILED_AT))
    of_an_unknown_workspace = create_predefined_permission_request(
        agent_id=str(AgentId()), scope="slack-api", rationale="hidden"
    )
    arranged = _arrange(
        tmp_path, (slack_request, of_an_unknown_workspace), (primary_agent_id, filing_agent_id), root_concurrency_group
    )

    response = arranged.client.get("/ui/api/requests")

    assert response.status_code == 200
    (listed,) = response.get_json()["requests"]
    assert listed == {
        "request_id": slack_request.request_id,
        "workspace_id": str(primary_agent_id),
        "workspace_name": "doorway-1",
        "workspace_accent": DEFAULT_WORKSPACE_COLOR,
        "agent_id": str(filing_agent_id),
        "kind": "predefined",
        "payload": slack_request.payload.model_dump(mode="json"),
        "rationale": "Needs the team channel.",
        "created_at": "2026-11-28T00:54:44.270000Z",
        "refusal_notice": None,
        "is_kept_on_machine": False,
    }


def test_the_list_without_a_session_is_refused(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    arranged = _arrange(tmp_path, (), (), root_concurrency_group, is_authenticated=False)

    assert arranged.client.get("/ui/api/requests").status_code == 401


def test_a_request_for_a_third_party_service_is_answered_with_no_dialog_content(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    custom_request = create_custom_service_permission_request(
        agent_id=str(agent_id), domain="api.example.com", rationale="Needs the API."
    )
    arranged = _arrange(tmp_path, (custom_request,), (agent_id,), root_concurrency_group)

    answered = arranged.client.get(_request_route(agent_id, custom_request.request_id)).get_json()

    assert answered["request"]["kind"] == "custom-service"
    assert answered["request"]["payload"]["domain"] == "api.example.com"
    assert answered["detail"] is None


def test_a_request_for_a_computers_own_feature_is_answered_with_its_dialogs_content(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    accounts_request = create_accounts_permission_request(agent_id=str(agent_id), rationale="Hand off work.")
    arranged = _arrange(tmp_path, (accounts_request,), (agent_id,), root_concurrency_group)

    answered = arranged.client.get(_request_route(agent_id, accounts_request.request_id)).get_json()

    assert answered["request"]["kind"] == "accounts"
    assert answered["detail"]["kind"] == "accounts"
    assert answered["detail"]["rationale"] == "Hand off work."


def test_a_request_that_is_not_pending_is_unknown(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    agent_id = AgentId()
    answered_request = create_predefined_permission_request(agent_id=str(agent_id), scope="slack-api", rationale="r")
    arranged = _arrange(tmp_path, (answered_request,), (agent_id,), root_concurrency_group)
    arranged.inbox.record_response(
        create_request_response_event(
            request_event_id=answered_request.request_id, status=RequestStatus.DENIED, agent_id=str(agent_id)
        )
    )

    never_filed = arranged.client.get(_request_route(agent_id, "no-such-request"))
    already_answered = arranged.client.get(_request_route(agent_id, answered_request.request_id))

    for response in (never_filed, already_answered):
        assert response.status_code == 404
        assert response.get_json()["code"] == "UNKNOWN_REQUEST"


def test_resolving_records_the_verdict_drops_the_request_and_sends_the_notice_as_it_was_handed(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    slack_request = create_predefined_permission_request(agent_id=str(agent_id), scope="slack-api", rationale="r")
    arranged = _arrange(tmp_path, (slack_request,), (agent_id,), root_concurrency_group)
    notice = _NOTICE.format(request_id=slack_request.request_id)

    response = arranged.client.post(
        _request_route(agent_id, slack_request.request_id, "/resolve"), json={"verdict": "GRANTED", "notice": notice}
    )

    assert response.status_code == 200
    assert response.get_json() == {}
    assert arranged.gateway_client.deleted_request_ids == (slack_request.request_id,)
    assert [(event.request_event_id, event.status) for event in arranged.inbox.recorded] == [
        (slack_request.request_id, "GRANTED")
    ]
    assert [event.request_event_id for event in load_response_events(arranged.data_dir)] == [slack_request.request_id]
    assert arranged.mngr_caller.called_event.wait(10.0)
    assert notice in json.dumps(arranged.mngr_caller.calls[0])


def test_a_second_delivery_of_the_same_verdict_succeeds_and_sends_nothing_again(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    slack_request = create_predefined_permission_request(agent_id=str(agent_id), scope="slack-api", rationale="r")
    arranged = _arrange(tmp_path, (slack_request,), (agent_id,), root_concurrency_group)
    route = _request_route(agent_id, slack_request.request_id, "/resolve")
    arranged.client.post(route, json={"verdict": "DENIED", "notice": "denied"})

    again = arranged.client.post(route, json={"verdict": "DENIED", "notice": "denied"})
    the_other_verdict = arranged.client.post(route, json={"verdict": "GRANTED", "notice": "granted"})

    assert again.status_code == 200
    assert the_other_verdict.status_code == 404
    assert the_other_verdict.get_json()["code"] == "UNKNOWN_REQUEST"
    assert len(arranged.inbox.recorded) == 1
    assert arranged.gateway_client.deleted_request_ids == (slack_request.request_id,)


def test_a_request_for_a_computers_own_feature_is_not_resolved_this_way(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    accounts_request = create_accounts_permission_request(agent_id=str(agent_id), rationale="r")
    arranged = _arrange(tmp_path, (accounts_request,), (agent_id,), root_concurrency_group)

    response = arranged.client.post(
        _request_route(agent_id, accounts_request.request_id, "/resolve"), json={"verdict": "GRANTED", "notice": "n"}
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert arranged.inbox.recorded == []
    assert arranged.gateway_client.deleted_request_ids == ()


def test_a_verdict_that_is_neither_granted_nor_denied_is_a_bad_request(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    slack_request = create_predefined_permission_request(agent_id=str(agent_id), scope="slack-api", rationale="r")
    arranged = _arrange(tmp_path, (slack_request,), (agent_id,), root_concurrency_group)

    response = arranged.client.post(
        _request_route(agent_id, slack_request.request_id, "/resolve"), json={"verdict": "MAYBE", "notice": "n"}
    )

    assert response.status_code == 400
    assert arranged.inbox.recorded == []


def test_a_request_of_a_machine_recorded_as_newer_says_why_it_cannot_be_answered_here_and_is_not_resolved(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A verdict recorded here could not be carried to a machine this build leaves alone."""
    agent_id, host_id = AgentId(), HostId.generate()
    slack_request = create_predefined_permission_request(agent_id=str(agent_id), scope="slack-api", rationale="r")
    resolver = _WorkspaceResolver(url_by_agent_and_service={}, known_agent_ids=(agent_id,), host_id=host_id)
    machine_latchkey = FakeAccountsLatchkey(
        latchkey_directory=tmp_path / "machine-latchkey", latchkey_binary="/nonexistent"
    )
    record_machine_as_newer(machine_latchkey.plugin_data_dir, host_id)
    arranged = _arrange(
        tmp_path,
        (slack_request,),
        (agent_id,),
        root_concurrency_group,
        backend_resolver=resolver,
        machine_operator=build_machine_operator_over(machine_latchkey, resolver),
    )

    (listed,) = arranged.client.get("/ui/api/requests").get_json()["requests"]
    response = arranged.client.post(
        _request_route(agent_id, slack_request.request_id, "/resolve"), json={"verdict": "DENIED", "notice": "n"}
    )

    assert listed["refusal_notice"] == {
        "message": MACHINE_NEWER_FAILURE.message,
        "detail": f"The machine of workspace {agent_id} is recorded as newer than this build manages.",
        "remedy": "UPDATE_APP",
    }
    assert response.status_code == 502
    assert response.get_json()["error"] == MACHINE_NEWER_FAILURE.message
    assert response.get_json()["remedy"] == "UPDATE_APP"
    assert arranged.inbox.recorded == []
    assert arranged.gateway_client.deleted_request_ids == ()
    assert arranged.mngr_caller.calls == []
    assert [request.request_id for request in arranged.inbox.list_pending()] == [slack_request.request_id]


def test_a_request_of_a_workspace_whose_machine_keeps_its_own_requests_is_sent_to_its_doorway(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Such a machine records every verdict itself, whether or not this computer has read the request from it."""
    agent_id, host_id = AgentId(), HostId.generate()
    slack_request = create_predefined_permission_request(agent_id=str(agent_id), scope="slack-api", rationale="r")
    resolver = _WorkspaceResolver(url_by_agent_and_service={}, known_agent_ids=(agent_id,), host_id=host_id)
    machine_latchkey = FakeAccountsLatchkey(
        latchkey_directory=tmp_path / "machine-latchkey", latchkey_binary="/nonexistent"
    )
    store_machine_encryption_key(machine_latchkey.plugin_data_dir, host_id, SecretStr("machine-key-5520"))
    record_operations_named_by_machine(
        machine_latchkey.plugin_data_dir, host_id, OPERATIONS_OF_A_MACHINE_THAT_KEEPS_ITS_OWN_POLICY
    )
    arranged = _arrange(
        tmp_path,
        (slack_request,),
        (agent_id,),
        root_concurrency_group,
        backend_resolver=resolver,
        machine_operator=build_machine_operator_over(machine_latchkey, resolver),
    )

    response = arranged.client.post(
        _request_route(agent_id, slack_request.request_id, "/resolve"), json={"verdict": "GRANTED", "notice": "n"}
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert "send requests/resolve to its doorway" in response.get_json()["error"]
    assert arranged.inbox.recorded == []
    assert arranged.gateway_client.deleted_request_ids == ()
    assert arranged.mngr_caller.calls == []


def test_a_request_belongs_to_the_workspace_on_its_agents_host_whatever_other_workspace_shares_the_name(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    first_primary_id, second_primary_id, second_chat_id = AgentId(), AgentId(), AgentId()
    slack_request = create_predefined_permission_request(
        agent_id=str(second_chat_id), scope="slack-api", rationale="r"
    )
    arranged = _arrange(
        tmp_path,
        (slack_request,),
        (),
        root_concurrency_group,
        backend_resolver=_SameNameWorkspacesResolver(
            url_by_agent_and_service={},
            agent_ids_by_host_id={
                HostId.generate(): (first_primary_id,),
                HostId.generate(): (second_primary_id, second_chat_id),
            },
        ),
    )

    (listed,) = arranged.client.get("/ui/api/requests").get_json()["requests"]
    answered = arranged.client.get(_request_route(second_primary_id, slack_request.request_id))

    assert listed["workspace_id"] == str(second_primary_id)
    assert answered.status_code == 200
    assert answered.get_json()["request"]["workspace_id"] == str(second_primary_id)


def test_the_list_draws_a_chats_request_with_the_name_and_the_accent_of_its_own_workspace(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    first = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="first-ws", accent="#1f7a4d")
    second = WorkspaceOnOwnHost(agent_ids=(AgentId(), AgentId()), name="second-ws", accent="#a13d63")
    slack_request = create_predefined_permission_request(
        agent_id=str(second.agent_ids[1]), scope="slack-api", rationale="r"
    )
    arranged = _arrange(
        tmp_path,
        (slack_request,),
        (),
        root_concurrency_group,
        backend_resolver=DistinctWorkspacesResolver(url_by_agent_and_service={}, workspaces=(first, second)),
    )

    (listed,) = arranged.client.get("/ui/api/requests").get_json()["requests"]

    assert listed["workspace_id"] == str(second.agent_ids[0])
    assert listed["workspace_name"] == "second-ws"
    assert listed["workspace_accent"] == "#a13d63"


def test_the_feed_names_the_workspace_a_request_is_read_through_among_workspaces_of_one_name() -> None:
    first_primary_id, second_primary_id, second_chat_id = AgentId(), AgentId(), AgentId()
    slack_request = create_predefined_permission_request(
        agent_id=str(second_chat_id), scope="slack-api", rationale="r"
    )
    backend_resolver = _SameNameWorkspacesResolver(
        url_by_agent_and_service={},
        agent_ids_by_host_id={
            HostId.generate(): (first_primary_id,),
            HostId.generate(): (second_primary_id, second_chat_id),
        },
    )

    payload = _build_requests_payload(
        (slack_request,),
        workspaces_of_requests(
            (slack_request,), StaticPendingRequests(pending=(slack_request,)), backend_resolver, None
        ),
    )

    assert payload["workspace_agent_id_by_request_id"] == {slack_request.request_id: str(second_primary_id)}
    assert payload["workspace_agent_ids"] == [str(second_primary_id)]


def test_a_requests_notification_names_the_workspace_the_feed_names_among_workspaces_of_one_name(
    tmp_path: Path,
) -> None:
    first_primary_id, second_primary_id, second_chat_id = AgentId(), AgentId(), AgentId()
    slack_request = create_predefined_permission_request(
        agent_id=str(second_chat_id), scope="slack-api", rationale="r"
    )
    backend_resolver = _SameNameWorkspacesResolver(
        url_by_agent_and_service={},
        agent_ids_by_host_id={
            HostId.generate(): (first_primary_id,),
            HostId.generate(): (second_primary_id, second_chat_id),
        },
    )
    _client, app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        backend_resolver=backend_resolver,
        pending_requests=StaticPendingRequests(pending=(slack_request,)),
    )

    requests_message, notifications_message = _derive_ui_requests_and_notifications_messages(app, backend_resolver)

    (entry,) = notifications_message.entries
    assert requests_message.workspace_agent_id_by_request_id == {slack_request.request_id: str(second_primary_id)}
    assert entry.workspace_agent_id == str(second_primary_id)


def test_the_feed_names_the_workspace_whose_machine_keeps_a_request_whatever_agent_the_request_names(
    tmp_path: Path,
) -> None:
    keeper_primary_id, other_primary_id = AgentId(), AgentId()
    keeper_host_id = HostId.generate()
    # A machine's doorway checks the agent a request names for its form alone.
    kept = build_machine_request(str(other_primary_id), "predefined", {"scope": "slack-api"}, devices=None)
    backend_resolver = _SameNameWorkspacesResolver(
        url_by_agent_and_service={},
        agent_ids_by_host_id={HostId.generate(): (other_primary_id,), keeper_host_id: (keeper_primary_id,)},
    )
    pending = MachineAwarePendingRequests(
        own_queue=StaticPendingRequests(),
        held_requests=machine_requests_held_for(keeper_host_id, pending=(kept,)),
        plugin_data_dir=tmp_path,
        device_id="device-6b0f12",
    )

    listed = pending.list_pending()
    payload = _build_requests_payload(listed, workspaces_of_requests(listed, pending, backend_resolver, None))

    assert payload["workspace_agent_id_by_request_id"] == {kept.request_id: str(keeper_primary_id)}


def test_a_request_is_unknown_to_another_workspace_of_the_same_name_which_records_nothing(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    first_primary_id, second_primary_id, second_chat_id = AgentId(), AgentId(), AgentId()
    slack_request = create_predefined_permission_request(
        agent_id=str(second_chat_id), scope="slack-api", rationale="r"
    )
    arranged = _arrange(
        tmp_path,
        (slack_request,),
        (),
        root_concurrency_group,
        backend_resolver=_SameNameWorkspacesResolver(
            url_by_agent_and_service={},
            agent_ids_by_host_id={
                HostId.generate(): (first_primary_id,),
                HostId.generate(): (second_primary_id, second_chat_id),
            },
        ),
    )

    read = arranged.client.get(_request_route(first_primary_id, slack_request.request_id))
    resolved = arranged.client.post(
        _request_route(first_primary_id, slack_request.request_id, "/resolve"),
        json={"verdict": "GRANTED", "notice": "n"},
    )

    for response in (read, resolved):
        assert response.status_code == 404
        assert response.get_json()["code"] == "UNKNOWN_REQUEST"
    assert arranged.inbox.recorded == []
    assert load_response_events(arranged.data_dir) == []
    assert arranged.gateway_client.deleted_request_ids == ()
    assert arranged.mngr_caller.calls == []
    assert [request["request_id"] for request in arranged.client.get("/ui/api/requests").get_json()["requests"]] == [
        slack_request.request_id
    ]


def test_a_recorded_verdict_is_answered_for_its_agents_workspace_and_not_for_another_of_the_same_name(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    first_primary_id, second_primary_id, second_chat_id = AgentId(), AgentId(), AgentId()
    arranged = _arrange(
        tmp_path,
        (),
        (),
        root_concurrency_group,
        backend_resolver=_SameNameWorkspacesResolver(
            url_by_agent_and_service={},
            agent_ids_by_host_id={
                HostId.generate(): (first_primary_id,),
                HostId.generate(): (second_primary_id, second_chat_id),
            },
        ),
    )
    arranged.inbox.record_response(
        create_request_response_event(
            request_event_id="r-of-the-second", status=RequestStatus.GRANTED, agent_id=str(second_chat_id)
        )
    )

    for_the_first = arranged.client.get(f"/ui/api/inbox/resolutions?workspace={first_primary_id}").get_json()
    for_the_second = arranged.client.get(f"/ui/api/inbox/resolutions?workspace={second_primary_id}").get_json()

    assert for_the_first == {"resolutions": []}
    assert for_the_second == {"resolutions": [{"request_id": "r-of-the-second", "resolution": "granted"}]}


def test_a_verdict_already_recorded_is_not_confirmed_to_another_workspace_of_the_same_name(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    first_primary_id, second_primary_id = AgentId(), AgentId()
    slack_request = create_predefined_permission_request(
        agent_id=str(second_primary_id), scope="slack-api", rationale="r"
    )
    arranged = _arrange(
        tmp_path,
        (slack_request,),
        (),
        root_concurrency_group,
        backend_resolver=_SameNameWorkspacesResolver(
            url_by_agent_and_service={},
            agent_ids_by_host_id={HostId.generate(): (first_primary_id,), HostId.generate(): (second_primary_id,)},
        ),
    )
    body = {"verdict": "DENIED", "notice": "denied"}
    arranged.client.post(_request_route(second_primary_id, slack_request.request_id, "/resolve"), json=body)

    through_the_other = arranged.client.post(
        _request_route(first_primary_id, slack_request.request_id, "/resolve"), json=body
    )
    through_its_own = arranged.client.post(
        _request_route(second_primary_id, slack_request.request_id, "/resolve"), json=body
    )

    assert through_the_other.status_code == 404
    assert through_the_other.get_json()["code"] == "UNKNOWN_REQUEST"
    assert through_its_own.status_code == 200
    assert len(arranged.inbox.recorded) == 1


class _ArrangedOverAMachine(FrozenModel):
    """An app whose pending requests are the ones a machine keeps, and the stand-ins a verdict on one reaches."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: SkipValidation[FlaskClient]
    app: SkipValidation[Flask]
    own_queue: SkipValidation[StaticPendingRequests]
    gateway_client: SkipValidation[FakeLatchkeyGatewayClient]
    # What the handlers' sender and the resolve route's sender were asked to send.
    mngr_caller: SkipValidation[RecordingMngrCaller]
    data_dir: Path
    policy_path: Path


def _arrange_over_a_machine(
    tmp_path: Path,
    agent_id: AgentId,
    concurrency_group: ConcurrencyGroup,
    pending: tuple[MachineRequest, ...] = (),
    resolved: tuple[MachineVerdict, ...] = (),
    # Another workspace of the same name, on a host of its own whose machine keeps nothing.
    other_workspace_agent_id: AgentId | None = None,
    # This computer's gateway, or None for one that takes everything it is asked.
    gateway_client: FakeLatchkeyGatewayClient | None = None,
    # The workspace whose machine keeps the requests, among the others its resolver places; None for the
    # workspace of ``agent_id`` on a host of its own.
    keeper_among_workspaces: tuple[WorkspaceOnOwnHost, DistinctWorkspacesResolver] | None = None,
) -> _ArrangedOverAMachine:
    """An app over one workspace whose machine keeps its own requests: ``pending`` and ``resolved``."""
    data_dir = tmp_path / "data"
    backend_resolver: BackendResolverInterface
    if keeper_among_workspaces is not None:
        host_id, backend_resolver = keeper_among_workspaces[0].host_id, keeper_among_workspaces[1]
    elif other_workspace_agent_id is None:
        host_id = HostId.generate()
        backend_resolver = _WorkspaceResolver(
            url_by_agent_and_service={}, known_agent_ids=(agent_id,), host_id=host_id
        )
    else:
        host_id = HostId.generate()
        backend_resolver = _SameNameWorkspacesResolver(
            url_by_agent_and_service={},
            agent_ids_by_host_id={HostId.generate(): (other_workspace_agent_id,), host_id: (agent_id,)},
        )
    gateway_client = gateway_client if gateway_client is not None else FakeLatchkeyGatewayClient()
    mngr_caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=script_exit_stdout(0)))
    latchkey = FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent")
    own_queue = StaticPendingRequests()
    access = build_latchkey_access(
        data_dir, latchkey, gateway_client=gateway_client, mngr_caller=mngr_caller, concurrency_group=concurrency_group
    )
    client, app, _auth_store = build_desktop_client_for_test(
        tmp_path / "app",
        is_authenticated=True,
        backend_resolver=backend_resolver,
        pending_requests=MachineAwarePendingRequests(
            own_queue=own_queue,
            held_requests=machine_requests_held_for(host_id, pending=pending, resolved=resolved),
            plugin_data_dir=latchkey.plugin_data_dir,
            device_id="device-6b0f12",
        ),
        latchkey_access=access,
        request_event_handlers=(
            AccountsPermissionGrantHandler(
                data_dir=data_dir,
                latchkey=latchkey,
                gateway_client=gateway_client,
                mngr_message_sender=access.mngr_message_sender,
                push_permissions_to_machine=leave_permissions_on_this_computer,
            ),
        ),
    )
    return _ArrangedOverAMachine(
        client=client,
        app=app,
        own_queue=own_queue,
        gateway_client=gateway_client,
        mngr_caller=mngr_caller,
        data_dir=data_dir,
        policy_path=permissions_path_for_host(latchkey.plugin_data_dir, host_id),
    )


def test_the_list_answers_a_request_its_machine_keeps_in_the_shape_every_kind_shares(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    kept = build_machine_request(str(agent_id), "accounts", {}, devices="*")
    arranged = _arrange_over_a_machine(tmp_path, agent_id, root_concurrency_group, pending=(kept,))

    (listed,) = arranged.client.get("/ui/api/requests").get_json()["requests"]

    assert listed == {
        "request_id": kept.request_id,
        "workspace_id": str(agent_id),
        "workspace_name": "doorway-1",
        "workspace_accent": DEFAULT_WORKSPACE_COLOR,
        "agent_id": str(agent_id),
        "kind": "accounts",
        "payload": {},
        "rationale": "The agent's reason.",
        "created_at": "2026-11-28T00:54:44.270000Z",
        "refusal_notice": None,
        "is_kept_on_machine": True,
    }


def test_a_request_its_machine_keeps_is_answered_with_its_dialogs_content(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    kept = build_machine_request(str(agent_id), "accounts", {}, devices="*")
    arranged = _arrange_over_a_machine(tmp_path, agent_id, root_concurrency_group, pending=(kept,))

    answered = arranged.client.get(_request_route(agent_id, kept.request_id)).get_json()

    assert answered["request"]["request_id"] == kept.request_id
    assert answered["detail"]["kind"] == "accounts"
    assert answered["detail"]["rationale"] == "The agent's reason."


def test_a_request_its_machine_keeps_is_not_resolved_by_the_backend(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The page sends the verdict to the machine's doorway, which records it."""
    agent_id = AgentId()
    kept = build_machine_request(str(agent_id), "predefined", {"scope": "slack-api"}, devices=None)
    arranged = _arrange_over_a_machine(tmp_path, agent_id, root_concurrency_group, pending=(kept,))

    response = arranged.client.post(
        _request_route(agent_id, kept.request_id, "/resolve"), json={"verdict": "GRANTED", "notice": "n"}
    )

    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_REQUEST"
    assert arranged.own_queue.recorded == []
    assert arranged.gateway_client.deleted_request_ids == ()
    assert arranged.mngr_caller.calls == []


def test_a_request_its_machine_keeps_is_unknown_to_a_workspace_on_another_host(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id, other_workspace_agent_id = AgentId(), AgentId()
    kept = build_machine_request(str(agent_id), "predefined", {"scope": "slack-api"}, devices=None)
    arranged = _arrange_over_a_machine(
        tmp_path,
        agent_id,
        root_concurrency_group,
        pending=(kept,),
        other_workspace_agent_id=other_workspace_agent_id,
    )

    (listed,) = arranged.client.get("/ui/api/requests").get_json()["requests"]
    read = arranged.client.get(_request_route(other_workspace_agent_id, kept.request_id))
    resolved = arranged.client.post(
        _request_route(other_workspace_agent_id, kept.request_id, "/resolve"),
        json={"verdict": "GRANTED", "notice": "n"},
    )

    assert listed["workspace_id"] == str(agent_id)
    for response in (read, resolved):
        assert response.status_code == 404
        assert response.get_json()["code"] == "UNKNOWN_REQUEST"
    assert arranged.own_queue.recorded == []
    assert arranged.mngr_caller.calls == []


class _FiledNamingAnotherWorkspace(FrozenModel):
    """An app whose one pending request this computer's gateway keeps: filed from one workspace, naming another's agent."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    arranged: _Arranged
    backend_resolver: SkipValidation[DistinctWorkspacesResolver]
    filer: WorkspaceOnOwnHost
    named: WorkspaceOnOwnHost
    request: StreamedPermissionRequest


def _arrange_a_gateway_kept_request_naming_another_workspace(
    tmp_path: Path,
    concurrency_group: ConcurrencyGroup,
    # The request as created for the agent it names, before the gateway records where a grant of it is written.
    unfiled: StreamedPermissionRequest,
    filer: WorkspaceOnOwnHost,
    named: WorkspaceOnOwnHost,
    machine_operator_over: Latchkey | None = None,
) -> _FiledNamingAnotherWorkspace:
    backend_resolver = DistinctWorkspacesResolver(url_by_agent_and_service={}, workspaces=(named, filer))
    # The gateway records the file the filing agent's own token names, and checks the agent a request names
    # for its form alone.
    handle = link_permissions_handle_to_host(_latchkey_of_the_app_under(tmp_path).plugin_data_dir, filer.host_id)
    request = unfiled.model_copy_update(to_update(unfiled.field_ref().target, str(handle)))
    arranged = _arrange(
        tmp_path,
        (request,),
        (),
        concurrency_group,
        backend_resolver=backend_resolver,
        machine_operator=(
            None
            if machine_operator_over is None
            else build_machine_operator_over(machine_operator_over, backend_resolver)
        ),
    )
    return _FiledNamingAnotherWorkspace(
        arranged=arranged, backend_resolver=backend_resolver, filer=filer, named=named, request=request
    )


def _filing_workspace() -> WorkspaceOnOwnHost:
    return WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="filer-ws", accent="#1f7a4d")


def _named_workspace() -> WorkspaceOnOwnHost:
    return WorkspaceOnOwnHost(agent_ids=(AgentId(), AgentId()), name="named-ws", accent="#a13d63")


def test_the_list_draws_a_request_this_computers_gateway_keeps_as_the_filing_workspaces_whatever_agent_it_names(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    filer, named = _filing_workspace(), _named_workspace()
    filed = _arrange_a_gateway_kept_request_naming_another_workspace(
        tmp_path,
        root_concurrency_group,
        create_accounts_permission_request(agent_id=str(named.agent_ids[1]), rationale="r"),
        filer,
        named,
    )

    (listed,) = filed.arranged.client.get("/ui/api/requests").get_json()["requests"]

    assert listed["request_id"] == filed.request.request_id
    assert listed["workspace_id"] == str(filer.agent_ids[0])
    assert listed["workspace_name"] == "filer-ws"
    assert listed["workspace_accent"] == "#1f7a4d"
    assert listed["agent_id"] == str(named.agent_ids[1])
    assert listed["is_kept_on_machine"] is False


def test_a_request_this_computers_gateway_keeps_is_answered_as_the_filing_workspaces_with_a_dialog_that_names_it(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    filer, named = _filing_workspace(), _named_workspace()
    filed = _arrange_a_gateway_kept_request_naming_another_workspace(
        tmp_path,
        root_concurrency_group,
        create_accounts_permission_request(agent_id=str(named.agent_ids[1]), rationale="r"),
        filer,
        named,
    )
    client = filed.arranged.client

    through_the_filer = client.get(_request_route(filer.agent_ids[0], filed.request.request_id))
    through_the_named = client.get(_request_route(named.agent_ids[0], filed.request.request_id))

    assert through_the_filer.status_code == 200
    answered = through_the_filer.get_json()
    assert answered["request"]["workspace_id"] == str(filer.agent_ids[0])
    assert answered["request"]["workspace_name"] == "filer-ws"
    assert answered["request"]["workspace_accent"] == "#1f7a4d"
    assert answered["detail"]["ws_name"] == "filer-ws"
    assert through_the_named.status_code == 404
    assert through_the_named.get_json()["code"] == "UNKNOWN_REQUEST"


def test_the_feed_and_the_notification_draw_a_gateway_kept_request_as_the_filing_workspaces_and_warn_of_it(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    filer, named = _filing_workspace(), _named_workspace()
    filed = _arrange_a_gateway_kept_request_naming_another_workspace(
        tmp_path,
        root_concurrency_group,
        create_accounts_permission_request(agent_id=str(named.agent_ids[1]), rationale="r"),
        filer,
        named,
    )

    with capture_loguru(level="WARNING") as log_output:
        requests_message, notifications_message = _derive_ui_requests_and_notifications_messages(
            filed.arranged.app, filed.backend_resolver
        )

    filer_primary_id = str(filer.agent_ids[0])
    assert requests_message.workspace_agent_id_by_request_id == {filed.request.request_id: filer_primary_id}
    (entry,) = notifications_message.entries
    assert entry.workspace_agent_id == filer_primary_id
    assert entry.workspace_name == "filer-ws"
    assert entry.workspace_accent == "#1f7a4d"
    (warning,) = [line for line in log_output.getvalue().splitlines() if filed.request.request_id in line]
    assert str(named.agent_ids[1]) in warning


def test_a_gateway_kept_request_is_resolved_through_the_filing_workspace_and_is_unknown_to_the_one_it_names(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    filer, named = _filing_workspace(), _named_workspace()
    filed = _arrange_a_gateway_kept_request_naming_another_workspace(
        tmp_path,
        root_concurrency_group,
        create_predefined_permission_request(agent_id=str(named.agent_ids[1]), scope="slack-api", rationale="r"),
        filer,
        named,
    )
    client, request_id = filed.arranged.client, filed.request.request_id
    verdict = {"verdict": "GRANTED", "notice": _NOTICE.format(request_id=request_id)}

    through_the_named = client.post(_request_route(named.agent_ids[0], request_id, "/resolve"), json=verdict)
    recorded_through_the_named = list(filed.arranged.inbox.recorded)
    through_the_filer = client.post(_request_route(filer.agent_ids[0], request_id, "/resolve"), json=verdict)

    assert through_the_named.status_code == 404
    assert through_the_named.get_json()["code"] == "UNKNOWN_REQUEST"
    assert recorded_through_the_named == []
    assert through_the_filer.status_code == 200
    assert [(event.request_event_id, event.status) for event in filed.arranged.inbox.recorded] == [
        (request_id, "GRANTED")
    ]
    assert filed.arranged.gateway_client.deleted_request_ids == (request_id,)


def test_a_request_filed_from_a_workspace_whose_machine_is_newer_is_refused_whatever_agent_it_names(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """What stops a verdict is what is on record of the filing workspace's machine, not of the named agent's."""
    filer, named = _filing_workspace(), _named_workspace()
    machine_latchkey = FakeAccountsLatchkey(
        latchkey_directory=tmp_path / "machine-latchkey", latchkey_binary="/nonexistent"
    )
    record_machine_as_newer(machine_latchkey.plugin_data_dir, filer.host_id)
    filed = _arrange_a_gateway_kept_request_naming_another_workspace(
        tmp_path,
        root_concurrency_group,
        create_accounts_permission_request(agent_id=str(named.agent_ids[1]), rationale="r"),
        filer,
        named,
        machine_operator_over=machine_latchkey,
    )

    (listed,) = filed.arranged.client.get("/ui/api/requests").get_json()["requests"]
    denied = filed.arranged.client.post(f"/requests/{filed.request.request_id}/deny")

    assert listed["refusal_notice"] == {
        "message": MACHINE_NEWER_FAILURE.message,
        "detail": f"The machine of workspace {filer.agent_ids[0]} is recorded as newer than this build manages.",
        "remedy": "UPDATE_APP",
    }
    assert denied.status_code == 502
    assert denied.get_json()["error"] == MACHINE_NEWER_FAILURE.message
    assert filed.arranged.inbox.recorded == []
    assert filed.arranged.gateway_client.deleted_request_ids == ()


class _KeptNamingAnotherWorkspace(FrozenModel):
    """An app whose one pending request a workspace's machine keeps, and names an agent of another workspace."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    arranged: _ArrangedOverAMachine
    backend_resolver: SkipValidation[DistinctWorkspacesResolver]
    keeper: WorkspaceOnOwnHost
    other: WorkspaceOnOwnHost
    kept: MachineRequest


def _arrange_a_kept_request_naming_another_workspace(
    tmp_path: Path, concurrency_group: ConcurrencyGroup
) -> _KeptNamingAnotherWorkspace:
    keeper = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="keeper-ws", accent="#1f7a4d")
    other = WorkspaceOnOwnHost(agent_ids=(AgentId(), AgentId()), name="other-ws", accent="#a13d63")
    # A machine's doorway checks the agent a request names for its form alone.
    kept = build_machine_request(str(other.agent_ids[1]), "accounts", {}, devices="*")
    backend_resolver = DistinctWorkspacesResolver(url_by_agent_and_service={}, workspaces=(other, keeper))
    arranged = _arrange_over_a_machine(
        tmp_path,
        keeper.agent_ids[0],
        concurrency_group,
        pending=(kept,),
        keeper_among_workspaces=(keeper, backend_resolver),
    )
    return _KeptNamingAnotherWorkspace(
        arranged=arranged, backend_resolver=backend_resolver, keeper=keeper, other=other, kept=kept
    )


def test_the_list_draws_a_request_its_machine_keeps_as_the_keeping_workspaces_whatever_agent_it_names(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    naming = _arrange_a_kept_request_naming_another_workspace(tmp_path, root_concurrency_group)

    (listed,) = naming.arranged.client.get("/ui/api/requests").get_json()["requests"]

    assert listed["request_id"] == naming.kept.request_id
    assert listed["workspace_id"] == str(naming.keeper.agent_ids[0])
    assert listed["workspace_name"] == "keeper-ws"
    assert listed["workspace_accent"] == "#1f7a4d"
    assert listed["agent_id"] == str(naming.other.agent_ids[1])


def test_a_request_its_machine_keeps_is_answered_as_the_keeping_workspaces_with_a_dialog_that_names_it(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    naming = _arrange_a_kept_request_naming_another_workspace(tmp_path, root_concurrency_group)
    client = naming.arranged.client

    through_the_keeper = client.get(_request_route(naming.keeper.agent_ids[0], naming.kept.request_id))
    through_the_named = client.get(_request_route(naming.other.agent_ids[0], naming.kept.request_id))

    assert through_the_keeper.status_code == 200
    answered = through_the_keeper.get_json()
    assert answered["request"]["workspace_id"] == str(naming.keeper.agent_ids[0])
    assert answered["request"]["workspace_name"] == "keeper-ws"
    assert answered["request"]["workspace_accent"] == "#1f7a4d"
    assert answered["detail"]["ws_name"] == "keeper-ws"
    assert through_the_named.status_code == 404
    assert through_the_named.get_json()["code"] == "UNKNOWN_REQUEST"


def test_the_feed_and_the_notification_draw_a_kept_request_as_the_keeping_workspaces_whatever_agent_it_names(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    naming = _arrange_a_kept_request_naming_another_workspace(tmp_path, root_concurrency_group)

    requests_message, notifications_message = _derive_ui_requests_and_notifications_messages(
        naming.arranged.app, naming.backend_resolver
    )

    keeper_primary_id = str(naming.keeper.agent_ids[0])
    assert requests_message.workspace_agent_id_by_request_id == {naming.kept.request_id: keeper_primary_id}
    assert requests_message.workspace_agent_ids == (keeper_primary_id,)
    (entry,) = notifications_message.entries
    assert entry.request_id == naming.kept.request_id
    assert entry.workspace_agent_id == keeper_primary_id
    assert entry.workspace_name == "keeper-ws"
    assert entry.workspace_accent == "#1f7a4d"


def test_a_request_naming_an_agent_of_another_workspace_is_warned_about_once_however_often_it_is_shown(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    naming = _arrange_a_kept_request_naming_another_workspace(tmp_path, root_concurrency_group)

    with capture_loguru(level="WARNING") as log_output:
        for _pass in range(3):
            _derive_ui_requests_and_notifications_messages(naming.arranged.app, naming.backend_resolver)

    warnings = [line for line in log_output.getvalue().splitlines() if naming.kept.request_id in line]
    assert len(warnings) == 1
    assert "keeper-ws" in warnings[0]
    assert str(naming.keeper.agent_ids[0]) in warnings[0]
    assert str(naming.other.agent_ids[1]) in warnings[0]


def test_a_request_naming_an_agent_of_its_own_workspace_is_not_warned_about(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    keeper = WorkspaceOnOwnHost(agent_ids=(AgentId(), AgentId()), name="keeper-ws", accent="#1f7a4d")
    other = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="other-ws", accent="#a13d63")
    kept = build_machine_request(str(keeper.agent_ids[1]), "accounts", {}, devices="*")
    backend_resolver = DistinctWorkspacesResolver(url_by_agent_and_service={}, workspaces=(other, keeper))
    arranged = _arrange_over_a_machine(
        tmp_path,
        keeper.agent_ids[0],
        root_concurrency_group,
        pending=(kept,),
        keeper_among_workspaces=(keeper, backend_resolver),
    )

    with capture_loguru(level="WARNING") as log_output:
        requests_message, _notifications = _derive_ui_requests_and_notifications_messages(
            arranged.app, backend_resolver
        )

    assert requests_message.request_ids == (kept.request_id,)
    assert kept.request_id not in log_output.getvalue()


def test_a_verdict_a_machine_keeps_is_answered_for_the_keeping_workspace_whatever_agent_its_request_named(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    keeper = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="keeper-ws", accent="#1f7a4d")
    other = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="other-ws", accent="#a13d63")
    on_the_machine = MachineVerdict(
        request_id="r-naming-another-workspace",
        agent_id=str(other.agent_ids[0]),
        kind="predefined",
        verdict=RequestStatus.GRANTED,
        resolved_at=MACHINE_REQUEST_FILED_AT,
    )
    arranged = _arrange_over_a_machine(
        tmp_path,
        keeper.agent_ids[0],
        root_concurrency_group,
        resolved=(on_the_machine,),
        keeper_among_workspaces=(
            keeper,
            DistinctWorkspacesResolver(url_by_agent_and_service={}, workspaces=(other, keeper)),
        ),
    )

    for_the_keeper = arranged.client.get(f"/ui/api/inbox/resolutions?workspace={keeper.agent_ids[0]}").get_json()
    for_the_named = arranged.client.get(f"/ui/api/inbox/resolutions?workspace={other.agent_ids[0]}").get_json()

    assert for_the_keeper == {"resolutions": [{"request_id": "r-naming-another-workspace", "resolution": "granted"}]}
    assert for_the_named == {"resolutions": []}


def test_granting_a_request_its_machine_keeps_writes_this_computers_policy_and_answers_the_notice_to_send(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    kept = build_machine_request(str(agent_id), "accounts", {}, devices="*")
    arranged = _arrange_over_a_machine(tmp_path, agent_id, root_concurrency_group, pending=(kept,))

    response = arranged.client.post(f"/requests/{kept.request_id}/grant")

    assert response.status_code == 200
    assert response.get_json() == {
        "outcome": "GRANTED",
        "message": (
            "Your request to list this device's signed-in accounts was granted. "
            f"(resolution: granted, request_id: {kept.request_id})"
        ),
    }
    # Filed with this computer's own gateway under the machine's id, as the agent sent it, and approved there.
    assert arranged.gateway_client.filed_elsewhere == {
        kept.request_id: (
            {"agent_id": str(agent_id), "rationale": "The agent's reason.", "type": "accounts", "payload": {}},
            arranged.policy_path,
        )
    }
    assert arranged.gateway_client.approved_request_ids == (kept.request_id,)
    assert arranged.gateway_client.deleted_request_ids == ()
    granted = [name for rule in load_permissions(arranged.policy_path).rules for name in rule.get("latchkey-self", [])]
    assert granted == ["minds-accounts-read"]
    # The verdict is the machine's to record and the notice the page's to send.
    assert arranged.own_queue.recorded == []
    assert load_response_events(arranged.data_dir) == []
    assert arranged.mngr_caller.calls == []


def test_a_request_its_machine_keeps_that_this_computers_gateway_refuses_is_not_granted(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    kept = build_machine_request(str(agent_id), "accounts", {}, devices="*")
    arranged = _arrange_over_a_machine(tmp_path, agent_id, root_concurrency_group, pending=(kept,))
    arranged.gateway_client.refused_request_ids = (kept.request_id,)

    response = arranged.client.post(f"/requests/{kept.request_id}/grant")

    assert response.status_code == 400
    assert arranged.gateway_client.approved_request_ids == ()
    assert not arranged.policy_path.exists()


class _ApprovalFailingGatewayClient(FakeLatchkeyGatewayClient):
    """A gateway that files a request and then cannot approve it."""

    def approve_permission_request(
        self, request_id: str, override_body: Mapping[str, JsonValue] | None = None
    ) -> None:
        raise LatchkeyGatewayClientError("the gateway could not write the grant")


def test_a_grant_of_a_request_its_machine_keeps_that_stops_leaves_no_record_in_this_computers_gateway(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A record left there would be listed as the gateway's own request once the machine's list is not known here."""
    agent_id = AgentId()
    kept = build_machine_request(str(agent_id), "accounts", {}, devices="*")
    arranged = _arrange_over_a_machine(
        tmp_path, agent_id, root_concurrency_group, pending=(kept,), gateway_client=_ApprovalFailingGatewayClient()
    )

    response = arranged.client.post(f"/requests/{kept.request_id}/grant")

    assert response.status_code == 502
    assert list(arranged.gateway_client.filed_elsewhere) == [kept.request_id]
    assert arranged.gateway_client.deleted_request_ids == (kept.request_id,)


def test_a_grant_that_stops_leaves_the_record_this_computers_gateway_already_held(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """For a workspace on a computer whose own doorway keeps its requests, that record is the pending request."""
    agent_id = AgentId()
    kept = build_machine_request(str(agent_id), "accounts", {}, devices="*")
    arranged = _arrange_over_a_machine(
        tmp_path,
        agent_id,
        root_concurrency_group,
        pending=(kept,),
        gateway_client=_ApprovalFailingGatewayClient(already_pending_request_ids=(kept.request_id,)),
    )

    response = arranged.client.post(f"/requests/{kept.request_id}/grant")

    assert response.status_code == 502
    assert arranged.gateway_client.deleted_request_ids == ()


def test_denying_a_request_its_machine_keeps_only_answers_the_notice_to_send(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    kept = build_machine_request(str(agent_id), "accounts", {}, devices="*")
    arranged = _arrange_over_a_machine(tmp_path, agent_id, root_concurrency_group, pending=(kept,))

    response = arranged.client.post(f"/requests/{kept.request_id}/deny")

    assert response.status_code == 200
    assert response.get_json() == {
        "outcome": "DENIED",
        "message": (
            "Your request to list this device's signed-in accounts was denied. "
            f"(resolution: denied, request_id: {kept.request_id})"
        ),
    }
    assert arranged.gateway_client.filed_elsewhere == {}
    assert arranged.gateway_client.deleted_request_ids == ()
    assert arranged.own_queue.recorded == []
    assert arranged.mngr_caller.calls == []


def test_a_request_its_machine_has_a_verdict_for_is_not_answered_again(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    verdict = MachineVerdict(
        request_id="r-answered-on-the-machine",
        agent_id=str(agent_id),
        kind="accounts",
        verdict=RequestStatus.DENIED,
        resolved_at=MACHINE_REQUEST_FILED_AT,
    )
    arranged = _arrange_over_a_machine(tmp_path, agent_id, root_concurrency_group, resolved=(verdict,))

    grant = arranged.client.post(f"/requests/{verdict.request_id}/grant")
    read = arranged.client.get(_request_route(agent_id, verdict.request_id))

    assert grant.status_code == 409
    assert read.status_code == 404
    assert arranged.gateway_client.filed_elsewhere == {}


def test_the_verdicts_a_machine_keeps_are_answered_for_its_workspaces_chat_cards(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    on_the_machine = MachineVerdict(
        request_id="r-answered-on-the-machine",
        agent_id=str(agent_id),
        kind="predefined",
        verdict=RequestStatus.GRANTED,
        resolved_at=MACHINE_REQUEST_FILED_AT,
    )
    arranged = _arrange_over_a_machine(tmp_path, agent_id, root_concurrency_group, resolved=(on_the_machine,))
    arranged.own_queue.record_response(
        create_request_response_event(
            request_event_id="r-answered-here", status=RequestStatus.DENIED, agent_id=str(agent_id)
        )
    )

    answered = arranged.client.get(f"/ui/api/inbox/resolutions?workspace={agent_id}").get_json()
    of_another_workspace = arranged.client.get(f"/ui/api/inbox/resolutions?workspace={AgentId()}").get_json()

    assert answered == {
        "resolutions": [
            {"request_id": "r-answered-here", "resolution": "denied"},
            {"request_id": "r-answered-on-the-machine", "resolution": "granted"},
        ]
    }
    assert of_another_workspace == {"resolutions": []}
