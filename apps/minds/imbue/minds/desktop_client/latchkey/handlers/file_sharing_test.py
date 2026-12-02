"""Unit tests for :class:`FileSharingGrantHandler`."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Final

import httpx2
import pytest
from flask.testing import FlaskClient
from pydantic import Field

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.model_update import to_update
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.app import create_desktop_client
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.cookie_manager import create_session_cookie
from imbue.minds.desktop_client.folder_sync import FolderSyncManager
from imbue.minds.desktop_client.folder_sync import FolderSyncStatus
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncActivity
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncConflict
from imbue.minds.desktop_client.folder_sync_store import FolderSyncStore
from imbue.minds.desktop_client.latchkey.gateway_client import FileSharingSyncRequest
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_FILE_SHARING
from imbue.minds.desktop_client.latchkey.gateway_client import StreamedPermissionRequest
from imbue.minds.desktop_client.latchkey.handlers.file_sharing import FileSharingGrantHandler
from imbue.minds.desktop_client.latchkey.handlers.messaging import MngrMessageSender
from imbue.minds.desktop_client.latchkey.handlers.messaging import format_resolution_notice
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperationError
from imbue.minds.desktop_client.latchkey.pending_requests import host_of_policy_path
from imbue.minds.desktop_client.latchkey.response_events import RequestStatus
from imbue.minds.desktop_client.latchkey.response_events import load_response_events
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.latchkey.testing import build_latchkey_access
from imbue.minds.desktop_client.latchkey.testing import leave_permissions_on_this_computer
from imbue.minds.desktop_client.latchkey.testing import link_permissions_handle_to_host
from imbue.minds.desktop_client.request_handler import UiFileSharingPermissionDetail
from imbue.minds.desktop_client.testing import DistinctWorkspacesResolver
from imbue.minds.desktop_client.testing import StaticPendingRequests
from imbue.minds.desktop_client.testing import WorkspaceOnOwnHost
from imbue.minds.desktop_client.testing import create_file_sharing_permission_request
from imbue.minds.desktop_client.testing import request_detail_route
from imbue.minds.desktop_client.testing import write_fake_mngr_pair_script
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.polling import poll_for_value
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.testing import make_full_fake_latchkey

_HttpxHandler: Final = Callable[[httpx2.Request], httpx2.Response]


class _RecordingMessageSender(MngrMessageSender):
    """Test double for ``MngrMessageSender`` that records calls instead of running mngr."""

    sent_messages: list[tuple[str, str]] = Field(default_factory=list)

    def send(self, chat_id: AgentId, text: str, exec_agent_address: str) -> None:
        self.sent_messages.append((str(chat_id), text))


def _build_gateway_client(handler: _HttpxHandler) -> LatchkeyGatewayClient:
    return LatchkeyGatewayClient.from_credentials(
        transport=httpx2.MockTransport(handler),
        base_url="http://gateway.invalid:1989",
        password="hunter2",
        admin_jwt="admin-jwt-token",
    )


# Broad share roots so the existing tests' representative paths
# (``/home/...``, ``/Users/...``, ``/tmp/...``) all validate as in-root.
# Tests that exercise the out-of-root rejection inject a narrower set.
_DEFAULT_TEST_SHARE_ROOTS: Final = (Path("/home"), Path("/Users"), Path("/tmp"))


def _make_file_sharing_handler(
    tmp_path: Path,
    gateway_handler: _HttpxHandler,
    share_roots: tuple[Path, ...] = _DEFAULT_TEST_SHARE_ROOTS,
    home_dir: Path = Path("/home/example"),
    push_permissions_to_machine: Callable[[str], None] = leave_permissions_on_this_computer,
) -> tuple[FileSharingGrantHandler, _RecordingMessageSender]:
    sender = _RecordingMessageSender(
        concurrency_group=ConcurrencyGroup(name="recording-message-sender-unused"), sent_messages=[]
    )
    return (
        FileSharingGrantHandler(
            data_dir=tmp_path,
            gateway_client=_build_gateway_client(gateway_handler),
            latchkey=make_full_fake_latchkey(tmp_path),
            mngr_message_sender=sender,
            push_permissions_to_machine=push_permissions_to_machine,
            share_roots=share_roots,
            home_dir=home_dir,
        ),
        sender,
    )


class _NamedWorkspaceResolver(StaticBackendResolver):
    """Static resolver that reports every configured agent as a named machine."""

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        return AgentDisplayInfo(agent_name=str(agent_id), host_id="localhost")

    def get_workspace_name(self, agent_id: AgentId) -> str | None:
        return f"ws-{agent_id}"


def _build_authenticated_client(
    tmp_path: Path,
    handler: FileSharingGrantHandler,
    inbox: StaticPendingRequests,
    known_agent: AgentId | None = None,
    backend_resolver: BackendResolverInterface | None = None,
    folder_sync_manager: FolderSyncManager | None = None,
    # The app's latchkey, whose store holds each host's policy; None for one of its own.
    access_latchkey: Latchkey | None = None,
) -> FlaskClient:
    auth_dir = tmp_path / "auth"
    auth_store = FileAuthStore(data_directory=auth_dir)
    if backend_resolver is None:
        backend_resolver = (
            _NamedWorkspaceResolver(url_by_agent_and_service={str(known_agent): {}})
            if known_agent is not None
            else StaticBackendResolver(url_by_agent_and_service={})
        )
    paths = InstallationPaths(data_dir=tmp_path)
    app = create_desktop_client(
        auth_store=auth_store,
        backend_resolver=backend_resolver,
        http_client=None,
        paths=paths,
        pending_requests=inbox,
        request_event_handlers=(handler,),
        folder_sync_manager=folder_sync_manager,
        device_id=_DEVICE_ID,
        latchkey_access=build_latchkey_access(
            tmp_path / "latchkey-access",
            (
                FakeAccountsLatchkey(latchkey_directory=tmp_path / "access-latchkey", latchkey_binary="/nonexistent")
                if access_latchkey is None
                else access_latchkey
            ),
        ),
    )
    client = app.test_client()
    cookie_value = create_session_cookie(signing_key=auth_store.get_signing_key())
    client.set_cookie(SESSION_COOKIE_NAME, cookie_value)
    return client


_DEVICE_ID: Final[str] = "host-0f0e0d0c0b0a09080706050403020100"
_START_TIMEOUT_SECONDS: Final[float] = 30.0


def _wait_until_started(manager: FolderSyncManager, agent_id: str, local_path: str) -> FolderSyncStatus | None:
    """Wait for a granted sync to come up, including for the converger to launch its run.

    ``wait_until_started`` answers None at once while no run exists yet, and a grant only records
    the wish; the converger thread launches the run shortly after.
    """
    status, _, _ = poll_for_value(
        lambda: manager.wait_until_started(agent_id, local_path, _START_TIMEOUT_SECONDS),
        timeout=_START_TIMEOUT_SECONDS,
    )
    return status


class _ChatWorkspaceResolver(StaticBackendResolver):
    """A workspace whose primary agent and chat agent share one name and host.

    The shape a real request arrives in: filed by the chat, while everything
    the desktop keeps per workspace is keyed by the primary agent.
    """

    primary_agent_id: AgentId = Field(description="The user-facing agent the Permissions tab is keyed by.")
    chat_agent_id: AgentId = Field(description="The chat agent that files the request.")

    def list_known_agent_ids(self) -> tuple[AgentId, ...]:
        return (self.primary_agent_id, self.chat_agent_id)

    def list_known_workspace_ids(self) -> tuple[AgentId, ...]:
        return (self.primary_agent_id,)

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        if agent_id not in self.list_known_agent_ids():
            return None
        return AgentDisplayInfo(agent_name=str(agent_id), host_id="localhost")

    def get_workspace_name(self, agent_id: AgentId) -> str | None:
        return "alpha" if agent_id in self.list_known_agent_ids() else None


def _folder_sync_manager(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    agent_id: AgentId,
    backend_resolver: BackendResolverInterface | None = None,
) -> FolderSyncManager:
    """A manager whose ``mngr`` is the test stand-in, rooted at ``tmp_path``."""
    return FolderSyncManager(
        concurrency_group=root_concurrency_group,
        mngr_binary=str(write_fake_mngr_pair_script(tmp_path, tmp_path / "argv.json")),
        mngr_host_dir=tmp_path / ".mngr",
        home_dir=tmp_path,
        device_id=_DEVICE_ID,
        backend_resolver=(
            _NamedWorkspaceResolver(url_by_agent_and_service={str(agent_id): {}})
            if backend_resolver is None
            else backend_resolver
        ),
        store=FolderSyncStore(records_dir=tmp_path / "folder_syncs"),
    )


def _syncable_setup(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    gateway_handler: _HttpxHandler,
    path: Path,
    access: str = "WRITE",
    sync: FileSharingSyncRequest | None = None,
) -> tuple[FlaskClient, FolderSyncManager, StreamedPermissionRequest, _RecordingMessageSender]:
    """A client whose build can sync, with one file-sharing request pending for ``path``."""
    agent_id = AgentId()
    handler, sender = _make_file_sharing_handler(tmp_path, gateway_handler, share_roots=(tmp_path,), home_dir=tmp_path)
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, agent_id)
    event = create_file_sharing_permission_request(
        agent_id=str(agent_id), path=str(path), access=access, rationale="keep it close", sync=sync
    )
    client = _build_authenticated_client(
        tmp_path,
        handler,
        StaticPendingRequests(pending=(event,)),
        known_agent=agent_id,
        folder_sync_manager=manager,
    )
    return client, manager, event, sender


def test_handler_claims_file_sharing_request_type(tmp_path: Path) -> None:
    handler, _sender = _make_file_sharing_handler(tmp_path, lambda r: httpx2.Response(200))
    assert handler.handles_request_type() == REQUEST_TYPE_FILE_SHARING
    assert handler.kind_label() == "file sharing"


def test_display_name_returns_path(tmp_path: Path) -> None:
    handler, _sender = _make_file_sharing_handler(tmp_path, lambda r: httpx2.Response(200))
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path="/home/user/data.txt",
        access="READ",
        rationale="need data",
    )
    assert handler.display_name_for_event(event) == "/home/user/data.txt"


def test_grant_calls_gateway_approve_writes_response_notifies_agent(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    handler, sender = _make_file_sharing_handler(tmp_path, _gateway_handler)
    agent_id = AgentId()
    event = create_file_sharing_permission_request(
        agent_id=str(agent_id),
        path="/home/user/data.txt",
        access="WRITE",
        rationale="need data",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    response = client.post(f"/requests/{event.request_id}/grant")
    assert response.status_code == 200
    body = response.get_json()
    assert body["outcome"] == "GRANTED"
    assert "/home/user/data.txt" in body["message"]
    # Granted-message text reflects the access mode the agent asked for
    # so the agent's response handler can see what it ended up with.
    assert "read & write" in body["message"]

    # Gateway received the approve request.
    assert captured["method"] == "POST"
    assert str(captured["path"]).endswith(f"/permission-requests/approve/{event.request_id}")

    # Response event was appended on disk.
    response_events = load_response_events(tmp_path)
    assert len(response_events) == 1
    assert response_events[0].status == "GRANTED"
    assert response_events[0].request_event_id == event.request_id

    # Agent was notified, with the request id appended so the chat harness can
    # correlate this notice to the right card regardless of arrival order.
    assert sender.sent_messages == [
        (str(agent_id), format_resolution_notice(body["message"], event.request_id, RequestStatus.GRANTED))
    ]


def test_grant_with_edited_path_sends_override_and_uses_it(tmp_path: Path) -> None:
    """Editing the path in the dialog sends an override body and reflects the new path everywhere."""
    captured: dict[str, object] = {}

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        captured["path"] = request.url.path
        captured["content"] = request.content
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    handler, sender = _make_file_sharing_handler(tmp_path, _gateway_handler)
    agent_id = AgentId()
    event = create_file_sharing_permission_request(
        agent_id=str(agent_id),
        path="/home/user/requested.txt",
        access="READ",
        rationale="need data",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    edited = "/Users/glenn/Documents/Shared"
    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": edited})
    assert response.status_code == 200
    body = response.get_json()
    assert body["outcome"] == "GRANTED"
    # The granted message names the edited path, not the requested one.
    assert edited in body["message"]
    assert "/home/user/requested.txt" not in body["message"]

    # The gateway received the override path as a JSON body.
    sent_body = captured["content"]
    assert isinstance(sent_body, bytes)
    assert json.loads(sent_body) == {"path": edited}

    # The persisted response event records the edited path as its scope.
    response_events = load_response_events(tmp_path)
    assert len(response_events) == 1
    # The agent notification names the edited path.
    assert sender.sent_messages == [
        (str(agent_id), format_resolution_notice(body["message"], event.request_id, RequestStatus.GRANTED))
    ]


def test_grant_with_unchanged_path_sends_no_override_body(tmp_path: Path) -> None:
    """Submitting the original path verbatim must not send an override (gateway uses the precomputed effect)."""
    captured: dict[str, object] = {}

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        captured["content"] = request.content
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    handler, _sender = _make_file_sharing_handler(tmp_path, _gateway_handler)
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path="/home/user/data.txt",
        access="READ",
        rationale="need data",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": "/home/user/data.txt"})
    assert response.status_code == 200
    assert response.get_json()["outcome"] == "GRANTED"
    assert captured["content"] == b""


def test_grant_rejects_relative_edited_path(tmp_path: Path) -> None:
    """A relative edited path is rejected with a 400 before the gateway is called."""
    gateway_called = False

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal gateway_called
        gateway_called = True
        del request
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    handler, sender = _make_file_sharing_handler(tmp_path, _gateway_handler)
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path="/home/user/data.txt",
        access="READ",
        rationale="need data",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": "relative/path"})
    assert response.status_code == 400
    assert "absolute" in response.get_json()["error"].lower()
    assert gateway_called is False
    # The request stays pending: no response event, no agent notification.
    assert load_response_events(tmp_path) == []
    assert sender.sent_messages == []


def test_grant_rejects_traversal_in_edited_path(tmp_path: Path) -> None:
    """A ``..`` segment in the edited path is rejected with a 400 before the gateway is called."""
    gateway_called = False

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal gateway_called
        gateway_called = True
        del request
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    handler, _sender = _make_file_sharing_handler(tmp_path, _gateway_handler)
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path="/home/user/data.txt",
        access="READ",
        rationale="need data",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": "/home/user/../../etc/shadow"})
    assert response.status_code == 400
    assert ".." in response.get_json()["error"]
    assert gateway_called is False


def test_grant_rejects_edited_path_outside_share_roots(tmp_path: Path) -> None:
    """A path outside the WebDAV mount roots is rejected with a clean 400, not forwarded to the gateway."""
    gateway_called = False

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal gateway_called
        gateway_called = True
        del request
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    in_root = str(tmp_path / "ok.txt")
    handler, sender = _make_file_sharing_handler(tmp_path, _gateway_handler, share_roots=(tmp_path,))
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path=in_root,
        access="READ",
        rationale="need data",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": "/etc/passwd"})
    assert response.status_code == 400
    error = response.get_json()["error"]
    assert "shared folder" in error
    # The error names the allowed root(s) so the user can self-correct.
    assert str(tmp_path) in error
    # We did not fall back to the gateway, and the request stays pending.
    assert gateway_called is False
    assert load_response_events(tmp_path) == []
    assert sender.sent_messages == []


def test_grant_accepts_edited_path_within_share_roots(tmp_path: Path) -> None:
    """A path nested under an allowed root is accepted."""

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    handler, _sender = _make_file_sharing_handler(tmp_path, _gateway_handler, share_roots=(tmp_path,))
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path=str(tmp_path / "orig.txt"),
        access="READ",
        rationale="need data",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    edited = str(tmp_path / "nested" / "file.txt")
    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": edited})
    assert response.status_code == 200
    assert response.get_json()["outcome"] == "GRANTED"


def test_grant_with_tilde_edited_path_expands_to_home(tmp_path: Path) -> None:
    """A ``~/...`` edited path expands to the home directory before reaching the gateway."""
    captured: dict[str, object] = {}

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        captured["content"] = request.content
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    handler, _sender = _make_file_sharing_handler(
        tmp_path, _gateway_handler, share_roots=(tmp_path,), home_dir=tmp_path
    )
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path=str(tmp_path / "requested.txt"),
        access="READ",
        rationale="need data",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": "~/Documents/Shared"})
    assert response.status_code == 200, response.text
    body = response.get_json()
    assert body["outcome"] == "GRANTED"
    expanded = str(tmp_path / "Documents" / "Shared")
    # The gateway received the expanded absolute path, not the ``~`` form.
    sent_body = captured["content"]
    assert isinstance(sent_body, bytes)
    assert json.loads(sent_body) == {"path": expanded}
    # The granted message and persisted response event name the expanded path.
    assert expanded in body["message"]
    response_events = load_response_events(tmp_path)
    assert len(response_events) == 1


def test_grant_rejects_tilde_user_edited_path(tmp_path: Path) -> None:
    """``~user`` (another user's home) is rejected with a 400 before the gateway is called."""
    gateway_called = False

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal gateway_called
        gateway_called = True
        del request
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    handler, _sender = _make_file_sharing_handler(tmp_path, _gateway_handler)
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path="/home/example/data.txt",
        access="READ",
        rationale="need data",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": "~otheruser/secret.txt"})
    assert response.status_code == 400
    assert "~user" in response.get_json()["error"]
    assert gateway_called is False


def test_grant_returns_502_when_gateway_rejects(tmp_path: Path) -> None:
    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(500, json={"error": "boom"})

    handler, sender = _make_file_sharing_handler(tmp_path, _gateway_handler)
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path="/home/user/data.txt",
        access="READ",
        rationale="need data",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    response = client.post(f"/requests/{event.request_id}/grant")
    assert response.status_code == 502
    assert response.get_json()["error"] == (
        "Imbue Studio couldn't record this permission just now. Try again. If this persists, report a bug."
    )
    assert "boom" in response.get_json()["detail"]
    # No response event written; the request stays pending.
    assert load_response_events(tmp_path) == []
    assert sender.sent_messages == []


def test_deny_calls_gateway_delete_writes_response_notifies_agent(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        return httpx2.Response(204)

    handler, sender = _make_file_sharing_handler(tmp_path, _gateway_handler)
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path="/home/user/secret.txt",
        access="READ",
        rationale="please",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    response = client.post(f"/requests/{event.request_id}/deny")
    assert response.status_code == 200
    body = response.get_json()
    assert body["outcome"] == "DENIED"

    # Gateway received DELETE (not POST).
    assert captured["method"] == "DELETE"
    assert str(captured["path"]).endswith(f"/permission-requests/{event.request_id}")

    # Response event written.
    response_events = load_response_events(tmp_path)
    assert len(response_events) == 1
    assert response_events[0].status == "DENIED"

    # Agent notified, with the access mode and the device in the message text.
    assert len(sender.sent_messages) == 1
    assert "/home/user/secret.txt" in sender.sent_messages[0][1]
    assert "read-only" in sender.sent_messages[0][1]
    assert f"on device {_DEVICE_ID}" in sender.sent_messages[0][1]


def test_deny_still_writes_response_when_gateway_delete_fails(tmp_path: Path) -> None:
    """A failed DELETE should still result in a DENIED response + notification.

    The on-disk file inside the gateway is best-effort cleanup; what
    matters is that the user's deny intent is recorded and the agent
    is told.
    """

    def _gateway_handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(500, json={"error": "gateway down"})

    handler, sender = _make_file_sharing_handler(tmp_path, _gateway_handler)
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path="/home/user/secret.txt",
        access="WRITE",
        rationale="please",
    )
    inbox = StaticPendingRequests(pending=(event,))
    client = _build_authenticated_client(tmp_path, handler, inbox)

    response = client.post(f"/requests/{event.request_id}/deny")
    assert response.status_code == 200
    assert response.get_json()["outcome"] == "DENIED"
    assert len(load_response_events(tmp_path)) == 1
    assert len(sender.sent_messages) == 1


def test_build_request_detail_payload_matches_the_fragment_inputs(tmp_path: Path) -> None:
    handler, _sender = _make_file_sharing_handler(tmp_path, lambda r: httpx2.Response(200))
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path="/home/user/important.txt",
        access="READ",
        rationale="summarize the doc",
    )

    payload = handler.build_request_detail_payload(
        permission_request=event,
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={}),
        workspace_agent_id=event.agent_id,
        workspace_name="asking-ws",
    )

    if not isinstance(payload, UiFileSharingPermissionDetail):
        pytest.fail(f"expected a file_sharing detail payload, got {payload!r}")
    assert payload.request_id == event.request_id
    assert payload.file_path == "/home/user/important.txt"
    assert payload.access == "READ"
    assert payload.access_human_label == "read-only"
    assert payload.rationale == "summarize the doc"
    assert str(handler.home_dir) == payload.home_dir
    assert payload.allowed_roots == tuple(str(root) for root in handler.share_roots)


def test_build_request_detail_payload_labels_write_access_distinctly(tmp_path: Path) -> None:
    handler, _sender = _make_file_sharing_handler(tmp_path, lambda r: httpx2.Response(200))
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()),
        path="/home/user/notes",
        access="WRITE",
        rationale="edit the notes",
    )

    payload = handler.build_request_detail_payload(
        permission_request=event,
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={}),
        workspace_agent_id=event.agent_id,
        workspace_name="asking-ws",
    )

    if not isinstance(payload, UiFileSharingPermissionDetail):
        pytest.fail(f"expected a file_sharing detail payload, got {payload!r}")
    assert payload.access == "WRITE"
    assert payload.access_human_label == "read & write"


def test_grant_hands_the_spliced_policy_to_the_workspaces_own_machine(tmp_path: Path) -> None:
    """The gateway splices the grant into this computer's copy; the machine enforces its own."""
    carried: list[str] = []
    handler, _sender = _make_file_sharing_handler(
        tmp_path,
        lambda _req: httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}}),
        push_permissions_to_machine=carried.append,
    )
    agent_id = AgentId()
    host_id = HostId()
    event = create_file_sharing_permission_request(
        agent_id=str(agent_id),
        path="/home/user/data.txt",
        access="WRITE",
        rationale="need data",
    )
    client = _build_authenticated_client(
        tmp_path,
        handler,
        StaticPendingRequests(pending=(event,)),
        backend_resolver=FixedHostBackendResolver(
            url_by_agent_and_service={}, fixed_host_id=host_id, known_agent_ids=(agent_id,)
        ),
    )

    response = client.post(f"/requests/{event.request_id}/grant")

    assert response.status_code == 200, response.text
    assert carried == [str(agent_id)]


def test_grant_the_machine_refuses_ends_the_request_and_tells_the_agent(tmp_path: Path) -> None:
    """The gateway consumed the record on approve, so the agent is told rather than left waiting forever."""

    def refuse(workspace_agent_id: str) -> None:
        raise MachineOperationError(f"machine of {workspace_agent_id} is unreachable", None)

    handler, sender = _make_file_sharing_handler(
        tmp_path,
        lambda _req: httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}}),
        push_permissions_to_machine=refuse,
    )
    agent_id = AgentId()
    event = create_file_sharing_permission_request(
        agent_id=str(agent_id), path="/home/user/data.txt", access="READ", rationale="need data"
    )
    client = _build_authenticated_client(
        tmp_path,
        handler,
        StaticPendingRequests(pending=(event,)),
        backend_resolver=FixedHostBackendResolver(
            url_by_agent_and_service={}, fixed_host_id=HostId(), known_agent_ids=(agent_id,)
        ),
    )

    response = client.post(f"/requests/{event.request_id}/grant")

    assert response.status_code == 502
    body = response.get_json()
    assert body["error"].startswith(
        "Imbue Studio couldn't apply this permission to the workspace, and the request can't be approved again"
    )
    assert "unreachable" in body["detail"]
    assert body["is_request_resolved"] is True
    assert [(e.request_event_id, e.status) for e in load_response_events(tmp_path)] == [
        (event.request_id, str(RequestStatus.DENIED))
    ]
    assert len(sender.sent_messages) == 1
    assert "couldn't apply it to your workspace" in sender.sent_messages[0][1]


def test_grant_with_sync_starts_one_and_tells_the_agent_where_the_copy_lands(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    folder = tmp_path / "project"
    folder.mkdir()
    client, manager, event, sender = _syncable_setup(
        tmp_path,
        root_concurrency_group,
        lambda _req: httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}}),
        folder,
        sync=FileSharingSyncRequest(),
    )

    response = client.post(
        f"/requests/{event.request_id}/grant",
        data={"file_path": str(folder), "sync": "true", "sync_conflict": "WORKSPACE"},
    )

    assert response.status_code == 200, response.text
    body = response.get_json()
    assert body["outcome"] == "GRANTED"
    # The agent is told where its copy lives, since that is the path it will read.
    assert f"~/synced_folders/{_DEVICE_ID}{folder}" in body["message"]
    assert sender.sent_messages == [
        (event.agent_id, format_resolution_notice(body["message"], event.request_id, RequestStatus.GRANTED))
    ]
    status = _wait_until_started(manager, event.agent_id, str(folder))
    assert status is not None
    assert status.spec.conflict == FolderSyncConflict.WORKSPACE
    assert manager.desired_activity_for(event.agent_id, str(folder)) == FolderSyncActivity.ACTIVE
    manager.stop_all()


def test_grant_refuses_a_sync_it_cannot_start_before_granting_anything(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A file cannot be synced; the request stays pending so the user can untick the option."""
    gateway_called = False

    def _gateway_handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal gateway_called
        gateway_called = True
        return httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}})

    shared_file = tmp_path / "notes.txt"
    shared_file.write_text("hello")
    client, manager, event, sender = _syncable_setup(
        tmp_path, root_concurrency_group, _gateway_handler, shared_file, access="READ", sync=FileSharingSyncRequest()
    )

    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": str(shared_file), "sync": "true"})

    assert response.status_code == 400, response.text
    assert response.get_json()["error"].startswith("This folder can't be kept in sync, so nothing was shared.")
    assert "Only folders can be synced" in response.get_json()["detail"]
    assert gateway_called is False
    assert load_response_events(tmp_path) == []
    assert sender.sent_messages == []
    assert manager.desired_activity_for(event.agent_id, str(shared_file)) is None


def test_grant_tells_the_agent_when_the_sync_it_asked_for_was_declined(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    folder = tmp_path / "project"
    folder.mkdir()
    client, manager, event, _sender = _syncable_setup(
        tmp_path,
        root_concurrency_group,
        lambda _req: httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}}),
        folder,
        sync=FileSharingSyncRequest(),
    )

    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": str(folder), "sync": "false"})

    assert response.status_code == 200, response.text
    body = response.get_json()
    assert body["outcome"] == "GRANTED"
    assert "was not enabled" in body["message"]
    assert manager.desired_activity_for(event.agent_id, str(folder)) is None


def test_grant_says_nothing_about_syncing_when_nobody_asked(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    folder = tmp_path / "project"
    folder.mkdir()
    client, _manager, event, _sender = _syncable_setup(
        tmp_path,
        root_concurrency_group,
        lambda _req: httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}}),
        folder,
    )

    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": str(folder), "sync": "false"})

    assert response.status_code == 200, response.text
    assert (
        response.get_json()["message"]
        == f"Your read & write file-sharing permission request for '{folder}' on device {_DEVICE_ID} was granted."
    )


def test_grant_rejects_a_sync_choice_it_cannot_read(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    folder = tmp_path / "project"
    folder.mkdir()
    client, _manager, event, _sender = _syncable_setup(
        tmp_path,
        root_concurrency_group,
        lambda _req: httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}}),
        folder,
    )

    response = client.post(
        f"/requests/{event.request_id}/grant",
        data={"file_path": str(folder), "sync": "true", "sync_conflict": "BOTH"},
    )

    assert response.status_code == 400, response.text
    assert load_response_events(tmp_path) == []


def test_grant_refuses_a_sync_when_this_build_cannot_run_one(tmp_path: Path) -> None:
    handler, _sender = _make_file_sharing_handler(
        tmp_path,
        lambda _req: httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}}),
        share_roots=(tmp_path,),
        home_dir=tmp_path,
    )
    folder = tmp_path / "project"
    folder.mkdir()
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()), path=str(folder), access="READ", rationale="keep it close"
    )
    client = _build_authenticated_client(tmp_path, handler, StaticPendingRequests(pending=(event,)))

    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": str(folder), "sync": "true"})

    assert response.status_code == 400, response.text
    assert response.get_json()["error"].startswith("This folder can't be kept in sync, so nothing was shared.")
    assert "unavailable in this build" in response.get_json()["detail"]


def test_detail_carries_the_sync_ask_and_whether_the_path_can_be_synced(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    folder = tmp_path / "project"
    folder.mkdir()
    client, _manager, event, _sender = _syncable_setup(
        tmp_path,
        root_concurrency_group,
        lambda _req: httpx2.Response(200),
        folder,
        sync=FileSharingSyncRequest(conflict=FolderSyncConflict.THIS_COMPUTER),
    )

    detail = client.get(request_detail_route(event)).get_json()["detail"]

    assert detail["kind"] == "file_sharing"
    assert detail["is_sync_supported"] is True
    assert detail["is_sync_requested"] is True
    assert detail["sync_conflict"] == "THIS_COMPUTER"
    assert detail["sync_unavailable_reason"] == ""


def test_detail_says_why_a_requested_file_cannot_be_synced(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    shared_file = tmp_path / "notes.txt"
    shared_file.write_text("hello")
    client, _manager, event, _sender = _syncable_setup(
        tmp_path, root_concurrency_group, lambda _req: httpx2.Response(200), shared_file, access="READ"
    )

    detail = client.get(request_detail_route(event)).get_json()["detail"]

    assert detail["is_sync_requested"] is False
    assert detail["sync_conflict"] == "NEWER"
    assert "Only folders can be synced" in detail["sync_unavailable_reason"]


def test_detail_offers_no_sync_when_this_build_cannot_run_one(tmp_path: Path) -> None:
    handler, _sender = _make_file_sharing_handler(tmp_path, lambda r: httpx2.Response(200))
    event = create_file_sharing_permission_request(
        agent_id=str(AgentId()), path="/home/user/notes", access="WRITE", rationale="edit the notes"
    )

    payload = handler.build_request_detail_payload(
        permission_request=event,
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={}),
        workspace_agent_id=event.agent_id,
        workspace_name="asking-ws",
    )

    if not isinstance(payload, UiFileSharingPermissionDetail):
        pytest.fail(f"expected a file_sharing detail payload, got {payload!r}")
    assert payload.is_sync_supported is False
    assert payload.sync_unavailable_reason == ""


@pytest.mark.flaky
def test_a_sync_asked_for_by_a_chat_is_keyed_by_its_workspace(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The Permissions tab draws syncs by the workspace's primary agent, so that is where a grant's sync must land."""
    primary, chat = AgentId(), AgentId()
    resolver = _ChatWorkspaceResolver(url_by_agent_and_service={}, primary_agent_id=primary, chat_agent_id=chat)
    folder = tmp_path / "project"
    folder.mkdir()
    handler, _sender = _make_file_sharing_handler(
        tmp_path,
        lambda _req: httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}}),
        share_roots=(tmp_path,),
        home_dir=tmp_path,
    )
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, primary, backend_resolver=resolver)
    event = create_file_sharing_permission_request(
        agent_id=str(chat), path=str(folder), access="READ", rationale="keep it close", sync=FileSharingSyncRequest()
    )
    client = _build_authenticated_client(
        tmp_path,
        handler,
        StaticPendingRequests(pending=(event,)),
        backend_resolver=resolver,
        folder_sync_manager=manager,
    )

    detail = client.get(request_detail_route(event)).get_json()["detail"]
    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": str(folder), "sync": "true"})

    assert detail["sync_unavailable_reason"] == ""
    assert response.status_code == 200, response.text
    assert manager.desired_activity_for(str(primary), str(folder)) == FolderSyncActivity.ACTIVE
    assert manager.desired_activity_for(str(chat), str(folder)) is None
    assert _wait_until_started(manager, str(primary), str(folder)) is not None
    manager.stop_all()


def test_a_sync_asked_for_under_another_workspaces_agent_is_keyed_by_the_workspace_that_filed_the_request(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Nothing holds the agent a request names to the workspace that files it, and the grant is the filer's."""
    filer = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="filer-ws", accent="#1f7a4d")
    named = WorkspaceOnOwnHost(agent_ids=(AgentId(),), name="named-ws", accent="#a13d63")
    resolver = DistinctWorkspacesResolver(url_by_agent_and_service={}, workspaces=(named, filer))
    folder = tmp_path / "project"
    folder.mkdir()
    carried: list[str] = []
    handler, _sender = _make_file_sharing_handler(
        tmp_path,
        lambda _req: httpx2.Response(200, json={"request_id": "evt-abc", "applied": {}}),
        share_roots=(tmp_path,),
        home_dir=tmp_path,
        push_permissions_to_machine=carried.append,
    )
    manager = _folder_sync_manager(tmp_path, root_concurrency_group, filer.agent_ids[0], backend_resolver=resolver)
    handle = link_permissions_handle_to_host(handler.latchkey.plugin_data_dir, filer.host_id)
    unfiled = create_file_sharing_permission_request(
        agent_id=str(named.agent_ids[0]),
        path=str(folder),
        access="READ",
        rationale="keep it close",
        sync=FileSharingSyncRequest(),
    )
    event = unfiled.model_copy_update(to_update(unfiled.field_ref().target, str(handle)))
    client = _build_authenticated_client(
        tmp_path,
        handler,
        StaticPendingRequests(pending=(event,)),
        backend_resolver=resolver,
        folder_sync_manager=manager,
        access_latchkey=handler.latchkey,
    )

    detail = client.get(f"/ui/api/workspaces/{filer.agent_ids[0]}/machine/requests/{event.request_id}").get_json()[
        "detail"
    ]
    response = client.post(f"/requests/{event.request_id}/grant", data={"file_path": str(folder), "sync": "true"})

    assert detail["ws_name"] == "filer-ws"
    assert detail["sync_unavailable_reason"] == ""
    assert response.status_code == 200, response.text
    assert manager.desired_activity_for(str(filer.agent_ids[0]), str(folder)) == FolderSyncActivity.ACTIVE
    assert manager.desired_activity_for(str(named.agent_ids[0]), str(folder)) is None
    assert host_of_policy_path(handler.latchkey.plugin_data_dir, handle) == filer.host_id
    # The policy the grant was written into is the filer's, so its machine is the one handed it.
    assert carried == [str(filer.agent_ids[0])]
    manager.stop_all()
