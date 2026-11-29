"""Channel tests: broadcaster unit behavior + the full /ui/ws path over real cheroot.

The integration tests run the actual desktop-client Flask app on the actual
WebSocket-aware cheroot server and connect with a real WebSocket client --
this is the crystallized form of the flask-sock-under-cheroot spike, so the
gateway's teardown behavior (the part that crashed whole servers when done
naively) stays pinned by tests.
"""

import json
import queue
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import cast

import httpx2
import pytest
from simple_websocket import Client as WebSocketClient
from simple_websocket import ConnectionClosed
from simple_websocket import Server as SimpleWebsocketServer

from imbue.minds.desktop_client.app import _FocusedMainWindowReader
from imbue.minds.desktop_client.app import _ScreenLockedReader
from imbue.minds.desktop_client.app import create_desktop_client
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.cookie_manager import create_session_cookie
from imbue.minds.desktop_client.state import DesktopClientState
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.testing import HandshakeDrainingWebSocketClient
from imbue.minds.desktop_client.ui_channel import UiChannelBroadcaster
from imbue.minds.desktop_client.ui_channel import _SNAPSHOT_DERIVE_ATTEMPTS
from imbue.minds.desktop_client.ui_channel import _read_client_frames_until_closed
from imbue.minds.desktop_client.ui_channel import _send_account_snapshot
from imbue.minds.desktop_client.ui_models import UI_SCHEMA_VERSION
from imbue.minds.desktop_client.ui_models import UiClientStateMessage
from imbue.minds.desktop_client.ui_models import UiReloadMessage
from imbue.minds.desktop_client.ui_models import UiWindowKind
from imbue.minds.desktop_client.ws_gateway import create_websocket_aware_wsgi_server
from imbue.minds.errors import MindError


def test_broadcaster_delivers_frames_to_every_registered_queue() -> None:
    broadcaster = UiChannelBroadcaster()
    first = broadcaster.register()
    second = broadcaster.register()

    broadcaster.broadcast("frame-1")

    assert first.get_nowait() == "frame-1"
    assert second.get_nowait() == "frame-1"


def test_broadcaster_unregister_stops_delivery_to_that_queue() -> None:
    broadcaster = UiChannelBroadcaster()
    first = broadcaster.register()
    broadcaster.unregister(first)

    broadcaster.broadcast("frame-after-unregister")

    assert first.empty()


def test_broadcaster_evicts_a_client_on_the_first_dropped_frame() -> None:
    """Overflow must evict immediately: the publisher's diffing never resends
    a dropped frame, so the only coherent recovery is a reconnect-resync."""
    broadcaster = UiChannelBroadcaster()
    stuck = broadcaster.register()
    healthy = broadcaster.register()
    # Fill the stuck client's queue to capacity, then broadcast once more.
    is_full = False
    while not is_full:
        try:
            stuck.put_nowait("filler")
        except queue.Full:
            is_full = True
    broadcaster.broadcast("overflow")

    # Only the overflowing client is evicted; the healthy one still gets frames.
    assert broadcaster.connection_count() == 1
    assert healthy.get_nowait() == "overflow"
    # The eviction drained the queue and left exactly the sentinel.
    drained: list[str | None] = []
    is_drained = False
    while not is_drained:
        try:
            drained.append(stuck.get_nowait())
        except queue.Empty:
            is_drained = True
    assert drained[-1] is None


def test_send_to_client_evicts_a_connection_that_cannot_take_the_frames_and_counts_a_gone_one_as_sent() -> None:
    """The snapshot sender enqueues through it, so a stuck connection is evicted the way a broadcast evicts."""
    broadcaster = UiChannelBroadcaster()
    stuck = broadcaster.register()
    is_full = False
    while not is_full:
        try:
            stuck.put_nowait("filler")
        except queue.Full:
            is_full = True

    assert broadcaster.send_to_client(stuck, ["snapshot"]) is True

    assert broadcaster.connection_count() == 0
    drained: list[str | None] = []
    is_drained = False
    while not is_drained:
        try:
            drained.append(stuck.get_nowait())
        except queue.Empty:
            is_drained = True
    assert drained[-1] is None

    # A connection that is gone takes nothing, and nothing is owed to it.
    gone: queue.Queue[str | None] = queue.Queue()
    assert broadcaster.send_to_client(gone, ["snapshot"]) is True
    assert gone.empty()


def test_broadcaster_shutdown_pushes_sentinel_and_rejects_future_registrations_with_sentinel() -> None:
    broadcaster = UiChannelBroadcaster()
    before = broadcaster.register()

    broadcaster.shutdown()

    assert before.get_nowait() is None
    late = broadcaster.register()
    assert late.get_nowait() is None


def test_broadcaster_records_client_state_only_for_registered_queues() -> None:
    broadcaster = UiChannelBroadcaster()
    registered = broadcaster.register()
    unregistered: queue.Queue[str | None] = queue.Queue()
    state = UiClientStateMessage(client_id="win-1", route="/", workspace_agent_id=None)

    broadcaster.set_client_state(registered, state)
    broadcaster.set_client_state(unregistered, state)

    assert broadcaster.get_connected_client_states() == [state]


def _broadcaster_with_windows(*states: UiClientStateMessage) -> UiChannelBroadcaster:
    broadcaster = UiChannelBroadcaster()
    for state in states:
        broadcaster.set_client_state(broadcaster.register(), state)
    return broadcaster


@pytest.mark.witnesses(
    "notifications.focused-pulled-out-window-banners", partial="covers the focus reader the banner gate reads"
)
def test_only_a_focused_main_window_counts_as_the_app_being_in_front() -> None:
    # The notification feed's banner gate: a focused main window shows the
    # in-app toast, which a pulled-out window never does.
    unfocused_main = UiClientStateMessage(client_id="main", route="/", workspace_agent_id="agent-a", has_focus=False)
    focused_popout = UiClientStateMessage(
        client_id="popout",
        route="/popout/agent-a/win-1",
        workspace_agent_id="agent-a",
        window_kind=UiWindowKind.POPOUT,
    )
    focused_main_elsewhere = UiClientStateMessage(client_id="other", route="/", workspace_agent_id=None)

    assert _FocusedMainWindowReader(broadcaster=_broadcaster_with_windows(unfocused_main, focused_popout))() is False
    assert (
        _FocusedMainWindowReader(broadcaster=_broadcaster_with_windows(unfocused_main, focused_main_elsewhere))()
        is True
    )


def test_any_window_reporting_the_lock_counts_as_the_screen_locked() -> None:
    unlocked = UiClientStateMessage(client_id="a", route="/", workspace_agent_id=None)
    locked = UiClientStateMessage(client_id="b", route="/", workspace_agent_id=None, is_screen_locked=True)

    assert _ScreenLockedReader(broadcaster=_broadcaster_with_windows(unlocked))() is False
    assert _ScreenLockedReader(broadcaster=_broadcaster_with_windows(unlocked, locked))() is True


@contextmanager
def _serve_ws_capable_app(tmp_path: Path) -> Generator[tuple[int, str, DesktopClientState], None, None]:
    """The real desktop-client app on the real WebSocket-aware cheroot server."""
    auth_store = FileAuthStore(data_directory=tmp_path / "auth")
    resolver = MngrCliBackendResolver()
    app = create_desktop_client(auth_store=auth_store, backend_resolver=resolver, http_client=None)
    server = create_websocket_aware_wsgi_server(("127.0.0.1", 0), app, numthreads=6)
    server.prepare()
    port = server.bind_addr[1]
    thread = threading.Thread(target=server.serve, name="ui-channel-test-wsgi", daemon=True)
    thread.start()
    cookie = create_session_cookie(signing_key=auth_store.get_signing_key())
    try:
        yield port, cookie, get_state(app)
    finally:
        get_state(app).shutdown_event.set()
        get_state(app).ui_channel_broadcaster.shutdown()
        resolver.notify_change()
        server.stop()
        thread.join(timeout=5)


def _receive_frame_of_type(client: WebSocketClient, frame_type: str) -> dict[str, Any]:
    """The first frame of ``frame_type``, reading past whatever the connection sends before it.

    The connect sequence carries one frame per workspace whose health was
    derivable, and the publisher loop can broadcast onto the same connection
    meanwhile, so what precedes a pushed frame is not a fixed number of frames
    to drain.
    """
    frame: dict[str, Any] = {}
    is_found = False
    while not is_found:
        received = client.receive(timeout=5)
        assert received is not None, f"no {frame_type} frame arrived"
        frame = json.loads(received)
        is_found = frame["type"] == frame_type
    return frame


def _connect_ws(port: int, cookie: str) -> WebSocketClient:
    return HandshakeDrainingWebSocketClient.connect(
        f"ws://127.0.0.1:{port}/ui/ws",
        headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie}"},
    )


def test_unauthenticated_ws_upgrade_gets_plain_401_and_server_keeps_serving(tmp_path: Path) -> None:
    with _serve_ws_capable_app(tmp_path) as (port, _cookie, _state):
        response = httpx2.get(
            f"http://127.0.0.1:{port}/ui/ws",
            headers={
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Version": "13",
                "Sec-WebSocket-Key": "x3JJHMbDL1EzLkh9GBhXDw==",
            },
            timeout=5.0,
        )
        assert response.status_code == 401
        # The socket was never hijacked: the server still serves normal HTTP.
        # /login is the unauthenticated liveness probe now that every hub
        # route 302s unauthenticated navigations to it.
        followup = httpx2.get(f"http://127.0.0.1:{port}/login", timeout=5.0)
        assert followup.status_code == 200


_SNAPSHOT_FRAME_TYPES = [
    "workspaces",
    "accounts",
    "providers",
    "requests",
    "discovery_health",
    "notifications",
    "workspace_update_facts",
    "environment",
    "device_resources",
]


def _report_window(client: WebSocketClient, client_id: str, account_id: str) -> None:
    """What the SPA sends on open: which account this window shows."""
    client.send(UiClientStateMessage(client_id=client_id, route="/", account_id=account_id).model_dump_json())


def test_ws_connect_receives_hello_then_full_snapshot_once_the_window_names_its_account(tmp_path: Path) -> None:
    # Read exactly as many frames as the sequence is expected to carry, so a
    # frame added to it fails here rather than silently going unlooked-at (and
    # taking the frame after it, in whatever test reads one, with it).
    with _serve_ws_capable_app(tmp_path) as (port, cookie, _state):
        client = _connect_ws(port, cookie)
        try:
            _report_window(client, "win-a", "local")
            frames = [json.loads(client.receive(timeout=5)) for _ in range(len(_SNAPSHOT_FRAME_TYPES) + 1)]
        finally:
            client.close()
        assert frames[0]["type"] == "hello"
        assert frames[0]["schema_version"] == UI_SCHEMA_VERSION
        assert [frame["type"] for frame in frames[1:]] == _SNAPSHOT_FRAME_TYPES
        accounts_frame = next(frame for frame in frames if frame["type"] == "accounts")
        assert accounts_frame["account_id"] == "local"


def test_ws_switching_the_windows_account_replays_that_accounts_snapshot(tmp_path: Path) -> None:
    """A window that moves to another account (the switcher, a navigation) is told that account's state afresh."""
    with _serve_ws_capable_app(tmp_path) as (port, cookie, _state):
        client = _connect_ws(port, cookie)
        try:
            _report_window(client, "win-a", "local")
            for _ in range(len(_SNAPSHOT_FRAME_TYPES) + 1):
                client.receive(timeout=5)
            _report_window(client, "win-a", "user-alice")
            frames = [json.loads(client.receive(timeout=5)) for _ in range(len(_SNAPSHOT_FRAME_TYPES) + 1)]
        finally:
            client.close()
        assert frames[0]["type"] == "hello"
        assert [frame["type"] for frame in frames[1:]] == _SNAPSHOT_FRAME_TYPES
        accounts_frame = next(frame for frame in frames if frame["type"] == "accounts")
        assert accounts_frame["account_id"] == "user-alice"


def test_broadcast_after_connect_reaches_the_ws_client(tmp_path: Path) -> None:
    with _serve_ws_capable_app(tmp_path) as (port, cookie, state):
        client = _connect_ws(port, cookie)
        try:
            assert state.ui_publisher is not None
            # The handler registers the connection before it sends the connect
            # sequence, so a push that follows the registration is delivered
            # after that sequence however long it turns out to be.
            assert state.ui_channel_broadcaster.wait_for_connection_count(1, timeout_seconds=5.0)
            state.ui_publisher.publish_one_shot(UiReloadMessage())
            pushed = _receive_frame_of_type(client, "reload_ui")
        finally:
            client.close()
        assert pushed == {"type": "reload_ui"}


def test_broadcaster_scopes_account_frames_to_the_windows_showing_that_account() -> None:
    """A frame for one account reaches only the connections whose window reports it."""
    broadcaster = UiChannelBroadcaster()
    alice_queue = broadcaster.register()
    device_queue = broadcaster.register()
    unreported_queue = broadcaster.register()
    broadcaster.set_client_state(alice_queue, UiClientStateMessage(client_id="a", route="/", account_id="user-alice"))
    broadcaster.set_client_state(device_queue, UiClientStateMessage(client_id="d", route="/", account_id="local"))

    broadcaster.broadcast_to_account("user-alice", "alice-frame")
    broadcaster.broadcast("everyone-frame")

    assert broadcaster.connected_account_ids() == {"user-alice", "local"}
    assert [alice_queue.get_nowait(), alice_queue.get_nowait()] == ["alice-frame", "everyone-frame"]
    assert device_queue.get_nowait() == "everyone-frame"
    assert unreported_queue.get_nowait() == "everyone-frame"
    assert device_queue.empty() and unreported_queue.empty()


def test_set_client_state_reports_an_account_change_once_per_switch() -> None:
    """The first report names the account; a report that keeps it is not a change; a switch is one."""
    broadcaster = UiChannelBroadcaster()
    client_queue = broadcaster.register()
    on_alice = UiClientStateMessage(client_id="w", route="/", account_id="user-alice")

    assert broadcaster.set_client_state(client_queue, on_alice) is True
    unfocused_on_alice = UiClientStateMessage(client_id="w", route="/", account_id="user-alice", has_focus=False)
    assert broadcaster.set_client_state(client_queue, unfocused_on_alice) is False
    on_device = UiClientStateMessage(client_id="w", route="/", account_id="local")
    assert broadcaster.set_client_state(client_queue, on_device) is True
    assert broadcaster.set_client_state(client_queue, UiClientStateMessage(client_id="w", route="/")) is False


def test_account_snapshot_is_derived_again_when_a_broadcast_overtakes_its_derive() -> None:
    """A frame broadcast mid-derive may be newer than the snapshot, so the snapshot behind it is thrown away and re-derived."""
    broadcaster = UiChannelBroadcaster()
    client_queue = broadcaster.register()
    broadcaster.set_client_state(client_queue, UiClientStateMessage(client_id="w", route="/", account_id="user-alice"))
    derive_count = 0

    def build_snapshot_frames(account_id: str) -> list[str]:
        nonlocal derive_count
        derive_count += 1
        # The publisher's pass lands on the queue while the first derive runs.
        if derive_count == 1:
            broadcaster.broadcast_to_account(account_id, "newer-frame")
        return ["hello", f"snapshot-{derive_count}"]

    _send_account_snapshot(broadcaster, client_queue, build_snapshot_frames, "user-alice")

    assert derive_count == 2
    assert [client_queue.get_nowait() for _ in range(3)] == ["newer-frame", "hello", "snapshot-2"]
    assert client_queue.empty()


def test_account_snapshot_is_sent_on_the_last_attempt_whatever_overtakes_it() -> None:
    broadcaster = UiChannelBroadcaster()
    client_queue = broadcaster.register()
    broadcaster.set_client_state(client_queue, UiClientStateMessage(client_id="w", route="/", account_id="user-alice"))
    derive_count = 0

    def build_snapshot_frames(account_id: str) -> list[str]:
        nonlocal derive_count
        derive_count += 1
        broadcaster.broadcast("install-wide-frame")
        return [f"snapshot-{derive_count}"]

    _send_account_snapshot(broadcaster, client_queue, build_snapshot_frames, "user-alice")

    assert derive_count == _SNAPSHOT_DERIVE_ATTEMPTS
    frames = [client_queue.get_nowait() for _ in range(_SNAPSHOT_DERIVE_ATTEMPTS + 1)]
    assert frames == ["install-wide-frame"] * _SNAPSHOT_DERIVE_ATTEMPTS + [f"snapshot-{_SNAPSHOT_DERIVE_ATTEMPTS}"]
    assert client_queue.empty()


class _ScriptedWebsocket:
    """A peer that sends the given frames, then hangs up (``receive`` answers None)."""

    def __init__(self, frames: list[str]) -> None:
        self._frames = list(frames)

    def receive(self, timeout: float | None = None) -> str | None:
        return self._frames.pop(0) if self._frames else None


def test_reader_closes_the_connection_and_says_why_when_the_snapshot_derive_fails() -> None:
    """A derive the publisher would skip (a settings file mid-write) must not escape the reader thread unlogged."""
    broadcaster = UiChannelBroadcaster()
    client_queue = broadcaster.register()
    websocket = _ScriptedWebsocket(
        [
            UiClientStateMessage(client_id="w", route="/", account_id="user-alice").model_dump_json(),
            UiClientStateMessage(client_id="w", route="/", account_id="local").model_dump_json(),
        ]
    )

    def failing_build_snapshot_frames(account_id: str) -> list[str]:
        raise MindError(f"no snapshot for {account_id}")

    _read_client_frames_until_closed(
        cast(SimpleWebsocketServer, websocket),
        broadcaster,
        client_queue,
        failing_build_snapshot_frames,
        lambda _client_state: None,
    )

    # The reader ended on the failure: the writer's sentinel is all it left, and the second report is unread.
    assert client_queue.get_nowait() is None
    assert client_queue.empty()
    assert websocket.receive() is not None


def test_client_state_report_is_recorded_server_side(tmp_path: Path) -> None:
    with _serve_ws_capable_app(tmp_path) as (port, cookie, state):
        client = _connect_ws(port, cookie)
        try:
            client.send(
                UiClientStateMessage(client_id="win-a", route="/settings", workspace_agent_id=None).model_dump_json()
            )
            assert state.ui_channel_broadcaster.wait_for_client_ids(["win-a"], timeout_seconds=5.0)
        finally:
            client.close()


def test_client_disconnect_leaves_server_healthy_and_releases_the_connection(tmp_path: Path) -> None:
    """The spike's crash scenario: a naive integration died with EBADF on the first client close."""
    with _serve_ws_capable_app(tmp_path) as (port, cookie, state):
        client = _connect_ws(port, cookie)
        _report_window(client, "win-a", "local")
        client.receive(timeout=5)
        client.close()

        assert state.ui_channel_broadcaster.wait_for_connection_count(0, timeout_seconds=5.0)
        # The server survived the close and still serves HTTP on a fresh connection.
        response = httpx2.get(f"http://127.0.0.1:{port}/login", timeout=5.0)
        assert response.status_code == 200


def test_broadcaster_shutdown_evicts_live_connection_promptly(tmp_path: Path) -> None:
    """Ordered shutdown: the sentinel frees the WS worker thread without waiting out cheroot timeouts."""
    with _serve_ws_capable_app(tmp_path) as (port, cookie, state):
        client = _connect_ws(port, cookie)
        _report_window(client, "win-a", "local")
        client.receive(timeout=5)

        started_at = time.monotonic()
        state.ui_channel_broadcaster.shutdown()
        # Observe the HANDLER side, not just the broadcaster's bookkeeping
        # (shutdown() clears its queue list synchronously, so asserting on
        # wait_for_connection_count alone can never fail): the sentinel must
        # make the handler thread close the peer socket well under cheroot's
        # 5s shutdown timeout (the naive path measured 5.5s in the spike).
        is_closed_by_server = False
        try:
            while time.monotonic() - started_at < 3.0:
                # A None return means this short receive timed out with the
                # socket still open; keep waiting for the server-side close,
                # which surfaces as ConnectionClosed (or OSError).
                client.receive(timeout=0.25)
        except (ConnectionClosed, OSError):
            is_closed_by_server = True
        assert is_closed_by_server
        assert time.monotonic() - started_at < 3.0
        try:
            client.close()
        except (ConnectionClosed, OSError):
            # The server already closed the connection; nothing left to close.
            pass
