"""Unit tests for :class:`WorkspacePermissionGrantHandler`."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Final

import httpx2
import pytest
from flask.testing import FlaskClient
from pydantic import Field

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.app import create_desktop_client
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.cookie_manager import create_session_cookie
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_WORKSPACE
from imbue.minds.desktop_client.latchkey.handlers.messaging import MngrMessageSender
from imbue.minds.desktop_client.latchkey.handlers.workspace import WorkspacePermissionGrantHandler
from imbue.minds.desktop_client.latchkey.response_events import load_response_events
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.latchkey.testing import leave_permissions_on_this_computer
from imbue.minds.desktop_client.request_handler import UiWorkspacePermissionDetail
from imbue.minds.desktop_client.testing import StaticPendingRequests
from imbue.minds.desktop_client.testing import create_workspace_permission_request
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.testing import make_full_fake_latchkey

_HttpxHandler: Final = Callable[[httpx2.Request], httpx2.Response]

# Verb permission names referenced by these tests (the catalog lives in the
# shared ``workspace_permissions.json``).
PERM_WORKSPACES_DESTROY: Final = "minds-workspaces-destroy"
PERM_WORKSPACES_READ: Final = "minds-workspaces-read"


class _RecordingMessageSender(MngrMessageSender):
    """Test double for ``MngrMessageSender`` that records calls instead of running mngr."""

    sent_messages: list[tuple[str, str]] = Field(default_factory=list)

    def send(self, chat_id: AgentId, text: str, exec_agent_address: str) -> None:
        self.sent_messages.append((str(chat_id), text))


class _NamingBackendResolver(StaticBackendResolver):
    """Static resolver that maps agent ids to machine names (for display)."""

    workspace_name_by_agent: dict[str, str] = Field(default_factory=dict)

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        return AgentDisplayInfo(agent_name=str(agent_id), host_id="localhost")

    def get_workspace_name(self, agent_id: AgentId) -> str | None:
        return self.workspace_name_by_agent.get(str(agent_id))


def _build_gateway_client(handler: _HttpxHandler) -> LatchkeyGatewayClient:
    return LatchkeyGatewayClient.from_credentials(
        transport=httpx2.MockTransport(handler),
        base_url="http://gateway.invalid:1989",
        password="hunter2",
        admin_jwt="admin-jwt-token",
    )


def _make_handler(
    tmp_path: Path,
    gateway_handler: _HttpxHandler,
    push_permissions_to_machine: Callable[[str], None] = leave_permissions_on_this_computer,
) -> tuple[WorkspacePermissionGrantHandler, _RecordingMessageSender]:
    sender = _RecordingMessageSender(
        concurrency_group=ConcurrencyGroup(name="recording-message-sender-unused"), sent_messages=[]
    )
    return (
        WorkspacePermissionGrantHandler(
            data_dir=tmp_path,
            latchkey=make_full_fake_latchkey(tmp_path),
            gateway_client=_build_gateway_client(gateway_handler),
            mngr_message_sender=sender,
            push_permissions_to_machine=push_permissions_to_machine,
        ),
        sender,
    )


def _build_authenticated_client(
    tmp_path: Path,
    handler: WorkspacePermissionGrantHandler,
    inbox: StaticPendingRequests,
    backend_resolver: BackendResolverInterface,
) -> FlaskClient:
    auth_store = FileAuthStore(data_directory=tmp_path / "auth")
    paths = InstallationPaths(data_dir=tmp_path)
    app = create_desktop_client(
        auth_store=auth_store,
        backend_resolver=backend_resolver,
        http_client=None,
        paths=paths,
        pending_requests=inbox,
        request_event_handlers=(handler,),
    )
    client = app.test_client()
    client.set_cookie(SESSION_COOKIE_NAME, create_session_cookie(signing_key=auth_store.get_signing_key()))
    return client


# handles_request_type / labels


def test_handler_claims_workspace_request_type(tmp_path: Path) -> None:
    handler, _sender = _make_handler(tmp_path, lambda r: httpx2.Response(204))
    assert handler.handles_request_type() == REQUEST_TYPE_WORKSPACE
    assert handler.kind_label() == "workspace access"


# apply_grant_request


def test_grant_selected_sends_override_with_target(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["content"] = request.content
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    handler, sender = _make_handler(tmp_path, _gateway_handler)
    requester = AgentId()
    target = AgentId()
    event = create_workspace_permission_request(
        agent_id=str(requester),
        rationale="destroy sibling",
        permissions=(PERM_WORKSPACES_DESTROY,),
        target_workspace_id=str(target),
    )
    inbox = StaticPendingRequests(pending=(event,))
    resolver = _NamingBackendResolver(
        url_by_agent_and_service={},
        workspace_name_by_agent={str(target): "Target WS"},
    )
    client = _build_authenticated_client(tmp_path, handler, inbox, resolver)

    response = client.post(
        f"/requests/{event.request_id}/grant",
        data={"permissions": PERM_WORKSPACES_DESTROY, "target_scope": "selected"},
    )
    assert response.status_code == 200, response.text
    assert response.get_json()["outcome"] == "GRANTED"
    # The gateway received an approve POST with the verbs + selected target.
    assert captured["method"] == "POST"
    assert str(captured["path"]).endswith(f"/permission-requests/approve/{event.request_id}")
    sent_body = captured["content"]
    assert isinstance(sent_body, bytes)
    assert json.loads(sent_body) == {
        "permissions": [PERM_WORKSPACES_DESTROY],
        "target_workspace_id": str(target),
    }
    # The grant message names the selected workspace, a response event is
    # written, and the requesting agent is notified.
    assert "Target WS" in response.get_json()["message"]
    response_events = load_response_events(tmp_path)
    assert len(response_events) == 1 and response_events[0].status == "GRANTED"
    assert sender.sent_messages and sender.sent_messages[0][0] == str(requester)


def test_grant_all_sends_override_with_null_target(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        captured["content"] = request.content
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    handler, _sender = _make_handler(tmp_path, _gateway_handler)
    target = AgentId()
    event = create_workspace_permission_request(
        agent_id=str(AgentId()),
        rationale="destroy anything",
        permissions=(PERM_WORKSPACES_DESTROY,),
        target_workspace_id=str(target),
    )
    inbox = StaticPendingRequests(pending=(event,))
    resolver = _NamingBackendResolver(url_by_agent_and_service={})
    client = _build_authenticated_client(tmp_path, handler, inbox, resolver)

    response = client.post(
        f"/requests/{event.request_id}/grant",
        data={"permissions": PERM_WORKSPACES_DESTROY, "target_scope": "all"},
    )
    assert response.status_code == 200, response.text
    sent_body = captured["content"]
    assert isinstance(sent_body, bytes)
    assert json.loads(sent_body) == {
        "permissions": [PERM_WORKSPACES_DESTROY],
        "target_workspace_id": None,
    }
    assert "all workspaces" in response.get_json()["message"]


def test_grant_rejects_empty_permissions(tmp_path: Path) -> None:
    gateway_called = False

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal gateway_called
        gateway_called = True
        del request
        return httpx2.Response(200, json={"request_id": "evt-abc"})

    handler, sender = _make_handler(tmp_path, _gateway_handler)
    event = create_workspace_permission_request(
        agent_id=str(AgentId()),
        rationale="x",
        permissions=(PERM_WORKSPACES_DESTROY,),
        target_workspace_id=str(AgentId()),
    )
    inbox = StaticPendingRequests(pending=(event,))
    resolver = _NamingBackendResolver(url_by_agent_and_service={})
    client = _build_authenticated_client(tmp_path, handler, inbox, resolver)

    response = client.post(f"/requests/{event.request_id}/grant", data={})
    assert response.status_code == 400
    assert gateway_called is False
    assert load_response_events(tmp_path) == []
    assert sender.sent_messages == []


def test_grant_returns_502_when_gateway_rejects(tmp_path: Path) -> None:
    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(500, json={"error": "boom"})

    handler, sender = _make_handler(tmp_path, _gateway_handler)
    event = create_workspace_permission_request(
        agent_id=str(AgentId()),
        rationale="x",
        permissions=(PERM_WORKSPACES_DESTROY,),
        target_workspace_id=str(AgentId()),
    )
    inbox = StaticPendingRequests(pending=(event,))
    resolver = _NamingBackendResolver(url_by_agent_and_service={})
    client = _build_authenticated_client(tmp_path, handler, inbox, resolver)

    response = client.post(f"/requests/{event.request_id}/grant", data={"permissions": PERM_WORKSPACES_DESTROY})
    assert response.status_code == 502
    assert response.get_json()["error"].startswith("Imbue Studio couldn't record this permission just now.")
    assert "returned" in response.get_json()["detail"]
    # The request stays pending: no response event, no agent notification.
    assert load_response_events(tmp_path) == []
    assert sender.sent_messages == []


# apply_deny_request


def test_deny_calls_gateway_delete_writes_response_notifies(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        return httpx2.Response(204)

    handler, sender = _make_handler(tmp_path, _gateway_handler)
    requester = AgentId()
    event = create_workspace_permission_request(
        agent_id=str(requester),
        rationale="please",
        permissions=(PERM_WORKSPACES_DESTROY,),
        target_workspace_id=str(AgentId()),
    )
    inbox = StaticPendingRequests(pending=(event,))
    resolver = _NamingBackendResolver(url_by_agent_and_service={})
    client = _build_authenticated_client(tmp_path, handler, inbox, resolver)

    response = client.post(f"/requests/{event.request_id}/deny")
    assert response.status_code == 200
    assert response.get_json()["outcome"] == "DENIED"
    assert captured["method"] == "DELETE"
    assert str(captured["path"]).endswith(f"/permission-requests/{event.request_id}")
    response_events = load_response_events(tmp_path)
    assert len(response_events) == 1 and response_events[0].status == "DENIED"
    assert sender.sent_messages and sender.sent_messages[0][0] == str(requester)


def test_build_request_detail_payload_mirrors_the_fragment_data(tmp_path: Path) -> None:
    handler, _sender = _make_handler(tmp_path, lambda r: httpx2.Response(204))
    target = AgentId()
    event = create_workspace_permission_request(
        agent_id=str(AgentId()),
        rationale="manage my sibling machine",
        permissions=(PERM_WORKSPACES_DESTROY,),
        target_workspace_id=str(target),
    )
    resolver = _NamingBackendResolver(
        url_by_agent_and_service={},
        workspace_name_by_agent={str(target): "Target WS"},
    )

    payload = handler.build_request_detail_payload(
        permission_request=event,
        backend_resolver=resolver,
        workspace_agent_id=event.agent_id,
        workspace_name="asking-ws",
    )

    if not isinstance(payload, UiWorkspacePermissionDetail):
        pytest.fail(f"expected a workspace detail payload, got {payload!r}")
    assert payload.request_id == event.request_id
    assert payload.rationale == "manage my sibling machine"
    assert payload.checked_permissions == (PERM_WORKSPACES_DESTROY,)
    assert payload.target_workspace_id == str(target)
    assert payload.target_workspace_name == "Target WS"
    assert payload.show_target_choice is True
    verb_permissions = [verb.permission for verb in payload.verbs]
    assert PERM_WORKSPACES_DESTROY in verb_permissions
    assert PERM_WORKSPACES_READ in verb_permissions


def test_build_request_detail_payload_without_target_disables_target_choice(tmp_path: Path) -> None:
    handler, _sender = _make_handler(tmp_path, lambda r: httpx2.Response(204))
    event = create_workspace_permission_request(
        agent_id=str(AgentId()),
        rationale="broad access",
        permissions=(PERM_WORKSPACES_DESTROY,),
        target_workspace_id=None,
    )

    payload = handler.build_request_detail_payload(
        permission_request=event,
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={}),
        workspace_agent_id=event.agent_id,
        workspace_name="asking-ws",
    )

    if not isinstance(payload, UiWorkspacePermissionDetail):
        pytest.fail(f"expected a workspace detail payload, got {payload!r}")
    assert payload.target_workspace_id is None
    assert payload.show_target_choice is False


def test_grant_hands_the_spliced_policy_to_the_workspaces_own_machine(tmp_path: Path) -> None:
    """The gateway splices the grant into this computer's copy; the machine enforces its own."""
    carried: list[str] = []
    handler, _sender = _make_handler(
        tmp_path,
        lambda _req: httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}}),
        push_permissions_to_machine=carried.append,
    )
    requester = AgentId()
    host_id = HostId()
    event = create_workspace_permission_request(
        agent_id=str(requester),
        rationale="destroy sibling",
        permissions=(PERM_WORKSPACES_DESTROY,),
        target_workspace_id=None,
    )
    client = _build_authenticated_client(
        tmp_path,
        handler,
        StaticPendingRequests(pending=(event,)),
        FixedHostBackendResolver(url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(requester,)),
    )

    response = client.post(
        f"/requests/{event.request_id}/grant",
        data={"permissions": PERM_WORKSPACES_DESTROY, "target_scope": "all"},
    )

    assert response.status_code == 200, response.text
    assert carried == [str(requester)]
