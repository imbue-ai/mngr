"""A stand-in for the owner side of the doorway of this computer, for code that reads its requests, follows them, and tells it which workspaces have web access."""

import json
import os
import socketserver
import threading
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from io import BufferedIOBase
from pathlib import Path
from typing import Final

from pydantic import Field
from pydantic import JsonValue
from pydantic import PrivateAttr

from imbue.concurrency_group.thread_utils import ObservableThread
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.latchkey.local_doorway import DOORWAY_HOST_HEADER
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_local_doorway_owner_socket_path
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import get_short_random_string

_STATUS_PATH: Final[str] = "/doorway/v1/status"
_REQUESTS_PATH: Final[str] = "/doorway/v1/requests"
_FOLLOW_PATH: Final[str] = "/doorway/v1/requests/follow"
_WEB_ACCESS_PATH: Final[str] = "/doorway/v1/machine/web-access"
_WEB_ACCESS_OPERATION: Final[str] = "machine.web-access"


class ReceivedOwnerRequest(FrozenModel):
    """One request the stand-in's owner side received."""

    method: str = Field(description="The request's method")
    path: str = Field(description="Its path")
    doorway_host: str | None = Field(description="The host its X-Doorway-Host header named, or None for none")


class ReceivedWebAccess(FrozenModel):
    """One telling of a host's web access that the stand-in's owner side received."""

    doorway_host: str | None = Field(description="The host its X-Doorway-Host header named, or None for none")
    body: dict[str, JsonValue] = Field(description="Its body, as the JSON object it is")


class LocalDoorwayStandIn(MutableModel):
    """The owner side of a doorway of this computer: its status, each local host's requests, and the stream of changes.

    ``requests_by_host_id`` is what the ``requests`` operation answers for
    each host, and may be changed while the stand-in runs. A host it does not
    hold is answered as a doorway answers one it keeps no policy for.
    """

    owner_socket_path: Path = Field(frozen=True, description="The socket the stand-in listens on")
    operations: tuple[str, ...] = Field(description="The owner operations its status names")
    requests_by_host_id: dict[str, dict[str, JsonValue]] = Field(
        default_factory=dict, description="The answer of the requests operation for each host"
    )
    received: list[ReceivedOwnerRequest] = Field(default_factory=list, description="Every request, in order")
    signed_listener: dict[str, JsonValue] | None = Field(
        default=None,
        description="What its status says of its signed listener; None for a doorway whose status names none",
    )
    web_access_status_code: int = Field(
        default=200, description="What it answers a telling of web access with, while its status names the operation"
    )
    received_web_access: list[ReceivedWebAccess] = Field(
        default_factory=list, description="Every telling of a host's web access, in order"
    )

    # Each stream that is held open, with the event that lets its handler go.
    _release_by_follower: dict[BufferedIOBase, threading.Event] = PrivateAttr(default_factory=dict)
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _stopped: threading.Event = PrivateAttr(default_factory=threading.Event)

    def announce_change(self, host_id: HostId) -> None:
        """Tell every follower of the stream that the requests of ``host_id`` changed."""
        self._write_to_followers((json.dumps({"host": str(host_id)}) + "\n").encode("utf-8"))

    def send_quiet_line(self) -> None:
        """Write every follower the blank line a doorway writes to a stream with nothing to say."""
        self._write_to_followers(b"\n")

    def drop_followers(self) -> None:
        """End every stream that is held open, as a doorway that stops does."""
        with self._lock:
            for release in self._release_by_follower.values():
                release.set()
            self._release_by_follower.clear()

    def wait_for_follower(self) -> None:
        """Block until something holds the stream of changes open."""
        wait_for(
            lambda: bool(self._release_by_follower),
            timeout=10.0,
            error_message="Nothing followed the stand-in's stream",
        )

    def _write_to_followers(self, line: bytes) -> None:
        with self._lock:
            for follower, release in list(self._release_by_follower.items()):
                try:
                    follower.write(line)
                    follower.flush()
                except OSError:
                    # A follower that closed its end is forgotten, as a doorway forgets one.
                    del self._release_by_follower[follower]
                    release.set()

    def answer(self, handler: BaseHTTPRequestHandler) -> None:
        """Answer one request on the owner side; a request for the stream is held open until its follower is dropped."""
        doorway_host = handler.headers.get(DOORWAY_HOST_HEADER)
        with self._lock:
            self.received.append(
                ReceivedOwnerRequest(method=handler.command, path=handler.path, doorway_host=doorway_host)
            )
        if handler.path == _FOLLOW_PATH:
            handler.send_response(200)
            handler.send_header("Content-Type", "application/x-ndjson")
            handler.end_headers()
            handler.wfile.flush()
            release = threading.Event()
            with self._lock:
                if self._stopped.is_set():
                    return
                self._release_by_follower[handler.wfile] = release
            release.wait()
            return
        if handler.path == _STATUS_PATH:
            status: Mapping[str, JsonValue] = {
                "doorway_version": "stand-in",
                "role": "desktop",
                "agent_listener": {"state": "SERVING", "reason": None},
                "operations": list(self.operations),
                **({} if self.signed_listener is None else {"signed_listener": self.signed_listener}),
            }
            _send_json(handler, 200, status)
        elif (
            handler.path == _WEB_ACCESS_PATH and handler.command == "POST" and _WEB_ACCESS_OPERATION in self.operations
        ):
            body = json.loads(handler.rfile.read(int(handler.headers.get("Content-Length", "0"))))
            with self._lock:
                self.received_web_access.append(ReceivedWebAccess(doorway_host=doorway_host, body=body))
            _send_json(handler, self.web_access_status_code, {"signed_listener": self.signed_listener or {}})
        elif handler.path == _REQUESTS_PATH and doorway_host in self.requests_by_host_id:
            _send_json(handler, 200, self.requests_by_host_id[doorway_host])
        elif handler.path == _REQUESTS_PATH:
            _send_json(handler, 409, {"code": "NOT_THIS_MACHINE", "error": "No such host here.", "detail": None})
        else:
            _send_json(handler, 404, {"code": "NOT_FOUND", "error": "No such operation.", "detail": None})

    def stop(self) -> None:
        self._stopped.set()
        self.drop_followers()


def _send_json(handler: BaseHTTPRequestHandler, status_code: int, body: Mapping[str, JsonValue]) -> None:
    content = json.dumps(body).encode("utf-8")
    handler.send_response(status_code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(content)))
    handler.end_headers()
    handler.wfile.write(content)


class _OwnerSideHandler(BaseHTTPRequestHandler):
    """Hands every request to the stand-in its server was built for."""

    def do_GET(self) -> None:
        server = self.server
        assert isinstance(server, _OwnerSideServer)
        server.stand_in.answer(self)

    def do_POST(self) -> None:
        self.do_GET()

    def log_message(self, format: str, *args: object) -> None:
        del format, args


class _OwnerSideServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """A server on a Unix socket that answers each connection on a thread of its own, so the stream blocks nothing."""

    daemon_threads = True

    def __init__(self, owner_socket_path: Path, stand_in: LocalDoorwayStandIn) -> None:
        self.stand_in = stand_in
        super().__init__(str(owner_socket_path), _OwnerSideHandler)


@contextmanager
def running_local_doorway_stand_in(
    tmp_path: Path,
    operations: Sequence[str],
    requests_by_host_id: Mapping[str, dict[str, JsonValue]],
) -> Generator[LocalDoorwayStandIn, None, None]:
    """Run a :class:`LocalDoorwayStandIn` on a socket of its own for the duration of the block."""
    # A tier of this stand-in's own: where ``tmp_path`` is too long for a socket, the socket goes to a
    # directory named for the tier, which no other test's stand-in may share.
    owner_socket_path = resolve_local_doorway_owner_socket_path(
        tmp_path / "state", f"test-{get_short_random_string()}", pid=os.getpid()
    )
    owner_socket_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stand_in = LocalDoorwayStandIn(
        owner_socket_path=owner_socket_path,
        operations=tuple(operations),
        requests_by_host_id=dict(requests_by_host_id),
    )
    server = _OwnerSideServer(owner_socket_path, stand_in)
    thread = ObservableThread(target=server.serve_forever, name="local-doorway-stand-in", daemon=True)
    thread.start()
    try:
        yield stand_in
    finally:
        stand_in.stop()
        server.shutdown()
        server.server_close()
        thread.join(timeout=10.0)
        owner_socket_path.unlink(missing_ok=True)
