import json
import os
import socket
import socketserver
import subprocess
import tempfile
import threading
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import cast

import pytest

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr.errors import MngrError
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.devices import DeviceRecord
from imbue.mngr_latchkey.remote._machine import DOORWAY_OWNER_SOCKET_PATH
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION_FILE
from imbue.mngr_latchkey.remote._machine import MAX_REMOTE_COMMAND_BYTES
from imbue.mngr_latchkey.remote._machine import OUTCOME_MACHINE_NEWER_MARKER
from imbue.mngr_latchkey.remote.doorway_owner import DoorwayOwnerRequest
from imbue.mngr_latchkey.remote.doorway_owner import DoorwayOwnerResponse
from imbue.mngr_latchkey.remote.doorway_owner import OUTCOME_DOORWAY_NOT_RUNNING_MARKER
from imbue.mngr_latchkey.remote.doorway_owner import OUTCOME_NO_DOORWAY_MARKER
from imbue.mngr_latchkey.remote.doorway_owner import OUTCOME_TIMED_OUT_MARKER
from imbue.mngr_latchkey.remote.doorway_owner import SignedListenerStatus
from imbue.mngr_latchkey.remote.doorway_owner import WEB_ACCESS_OPERATION
from imbue.mngr_latchkey.remote.doorway_owner import _CURL_TIMEOUT_SECONDS
from imbue.mngr_latchkey.remote.doorway_owner import announce_device_by_operation
from imbue.mngr_latchkey.remote.doorway_owner import doorway_owner_request_command
from imbue.mngr_latchkey.remote.doorway_owner import parse_doorway_down_snapshot
from imbue.mngr_latchkey.remote.doorway_owner import parse_doorway_owner_answer
from imbue.mngr_latchkey.remote.doorway_owner import parse_signed_listener_status
from imbue.mngr_latchkey.remote.doorway_owner import send_doorway_owner_request
from imbue.mngr_latchkey.remote.doorway_owner import set_web_access_by_operation
from imbue.mngr_latchkey.remote.errors import DoorwayDownSnapshot
from imbue.mngr_latchkey.remote.errors import DoorwayNotRunningError
from imbue.mngr_latchkey.remote.errors import DoorwayOperationNotServedError
from imbue.mngr_latchkey.remote.errors import DoorwayOwnerRequestError
from imbue.mngr_latchkey.remote.errors import DoorwayOwnerRequestTimeoutError
from imbue.mngr_latchkey.remote.errors import MachineHasNoDoorwayError
from imbue.mngr_latchkey.remote.errors import MachineNewerError
from imbue.mngr_latchkey.remote.errors import MachineTransferError
from imbue.mngr_latchkey.remote.errors import SentToMachine
from imbue.mngr_latchkey.remote.mock_outer_host_test import AnsweringVps
from imbue.mngr_latchkey.remote.mock_outer_host_test import UnreachableVps
from imbue.mngr_latchkey.remote.mock_outer_host_test import answering_vps
from imbue.mngr_latchkey.remote.mock_outer_host_test import doorway_owner_answer_stdout

_STATUS_REQUEST = DoorwayOwnerRequest(method="GET", path="doorway/v1/status")


class _ReceivedRequest(FrozenModel):
    method: str
    target: str
    content_type: str | None
    accept: str | None
    body: bytes


class _StandInDoorwayHandler(BaseHTTPRequestHandler):
    """Answers every request with 418, a JSON content type, and bytes no text encoding would produce."""

    received: list[_ReceivedRequest] = []

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        self.received.append(
            _ReceivedRequest(
                method=self.command,
                target=self.path,
                content_type=self.headers.get("Content-Type"),
                accept=self.headers.get("Accept"),
                body=self.rfile.read(length),
            )
        )
        body = b'{"ok": true}\n\xff\x00tail'
        self.send_response(418)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer

    def address_string(self) -> str:
        return "unix"

    def log_message(self, format: str, *args: object) -> None:
        pass


class _MachineRoot(FrozenModel):
    """Where a machine's two paths live in a test: its generation file and its doorway's owner socket."""

    generation_file: Path
    socket_path: Path

    def run(
        self,
        request: DoorwayOwnerRequest,
        answer_time_limit_seconds: int = _CURL_TIMEOUT_SECONDS,
        path_prefix: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run the command for ``request`` as the machine would, with its two paths moved under the test's root.

        ``answer_time_limit_seconds`` is how long the doorway is given to answer, for a test that waits it out.
        ``path_prefix`` is a directory searched for programs first, for a test that stands in for one.
        """
        command = (
            doorway_owner_request_command(request)
            .replace(str(DOORWAY_OWNER_SOCKET_PATH), str(self.socket_path))
            .replace(str(DOORWAY_OWNER_SOCKET_PATH.parent), str(self.socket_path.parent))
            .replace(str(MACHINE_GENERATION_FILE), str(self.generation_file))
            .replace(f"--max-time {_CURL_TIMEOUT_SECONDS} ", f"--max-time {answer_time_limit_seconds} ")
        )
        env = None if path_prefix is None else {**os.environ, "PATH": f"{path_prefix}{os.pathsep}{os.environ['PATH']}"}
        return subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=30, check=False, env=env)


@contextmanager
def _machine_root(generation: str) -> Generator[_MachineRoot, None, None]:
    """A machine of ``generation`` whose doorway, if it runs one, is not listening."""
    # A short directory: a socket's path is limited to about a hundred bytes.
    with tempfile.TemporaryDirectory(prefix="dw") as directory:
        root = _MachineRoot(
            generation_file=Path(directory) / "generation", socket_path=Path(directory) / "run" / "owner.sock"
        )
        root.socket_path.parent.mkdir()
        root.generation_file.write_text(generation)
        yield root


@contextmanager
def _machine_running_a_stand_in_doorway(
    generation: str,
) -> Generator[tuple[_MachineRoot, list[_ReceivedRequest]], None, None]:
    with _machine_root(generation) as root:
        received: list[_ReceivedRequest] = []
        handler = type("_Handler", (_StandInDoorwayHandler,), {"received": received})
        with socketserver.UnixStreamServer(str(root.socket_path), handler) as server:
            # Polled often, so that stopping the server does not wait out the default half second.
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                yield root, received
            finally:
                server.shutdown()
                thread.join()


def test_the_command_carries_a_request_to_the_socket_and_the_answer_back_whole() -> None:
    request = DoorwayOwnerRequest(
        method="POST",
        path="doorway/v1/some-operation",
        query="a=1&b=two%20words",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        body=b'{"it\'s": "quoted"}\n\x00\xfe',
    )
    with _machine_running_a_stand_in_doorway("2\n") as (machine, received):
        completed = machine.run(request)

        assert completed.returncode == 0, completed.stderr
        assert parse_doorway_owner_answer(completed.stdout) == DoorwayOwnerResponse(
            status_code=418, content_type="application/json; charset=utf-8", body=b'{"ok": true}\n\xff\x00tail'
        )
        assert received == [
            _ReceivedRequest(
                method="POST",
                target="/doorway/v1/some-operation?a=1&b=two%20words",
                content_type="application/json",
                accept="application/json",
                body=request.body,
            )
        ]
        # Nothing of the exchange is left beside the socket.
        assert [path.name for path in machine.socket_path.parent.iterdir()] == ["owner.sock"]


def test_a_body_sent_with_no_content_type_arrives_with_none() -> None:
    """curl labels data it is given as a form unless it is told otherwise."""
    request = DoorwayOwnerRequest(method="POST", path="doorway/v1/some-operation", body=b"raw bytes")
    with _machine_running_a_stand_in_doorway("2\n") as (machine, received):
        completed = machine.run(request)

        assert completed.returncode == 0, completed.stderr
        assert [(entry.content_type, entry.body) for entry in received] == [(None, b"raw bytes")]


def test_a_query_holding_brackets_is_sent_once_and_as_it_is() -> None:
    """curl reads a bracket range in a URL as several URLs unless it is told not to."""
    request = DoorwayOwnerRequest(method="GET", path="doorway/v1/some-operation", query="page=[1-3]&ids[]=7")
    with _machine_running_a_stand_in_doorway("2\n") as (machine, received):
        completed = machine.run(request)

        assert completed.returncode == 0, completed.stderr
        assert [entry.target for entry in received] == ["/doorway/v1/some-operation?page=[1-3]&ids[]=7"]


def test_a_request_with_no_body_is_sent_with_none() -> None:
    with _machine_running_a_stand_in_doorway("2\n") as (machine, received):
        completed = machine.run(_STATUS_REQUEST)

        assert completed.returncode == 0, completed.stderr
        assert parse_doorway_owner_answer(completed.stdout).status_code == 418
        assert received == [
            _ReceivedRequest(method="GET", target="/doorway/v1/status", content_type=None, accept="*/*", body=b"")
        ]


@pytest.mark.parametrize("generation", ["1\n", "", "not a number\n"])
def test_a_machine_that_runs_no_doorway_is_sent_nothing(generation: str) -> None:
    with _machine_running_a_stand_in_doorway(generation) as (machine, received):
        completed = machine.run(_STATUS_REQUEST)

        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == OUTCOME_NO_DOORWAY_MARKER
        assert received == []


def test_a_machine_of_a_newer_generation_is_sent_nothing() -> None:
    with _machine_running_a_stand_in_doorway("3\n") as (machine, received):
        completed = machine.run(_STATUS_REQUEST)

        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == OUTCOME_MACHINE_NEWER_MARKER
        assert received == []


def test_a_machine_whose_doorway_has_no_socket_says_the_doorway_is_not_running() -> None:
    """The doorway has started and not yet opened its socket: the command says so instead of failing at curl."""
    with _machine_root("2\n") as machine:
        completed = machine.run(_STATUS_REQUEST)

        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip().splitlines()[-1] == OUTCOME_DOORWAY_NOT_RUNNING_MARKER
        assert completed.stderr == ""
        assert list(machine.socket_path.parent.iterdir()) == []


def test_a_machine_whose_doorway_is_stopped_says_so_instead_of_failing_to_make_its_answer_directory() -> None:
    """The reported failure: the unit removes the socket's directory while the doorway is stopped, and mktemp failed in it."""
    with _machine_root("2\n") as machine:
        machine.socket_path.parent.rmdir()

        completed = machine.run(_STATUS_REQUEST)

        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip().splitlines()[-1] == OUTCOME_DOORWAY_NOT_RUNNING_MARKER
        assert "mktemp" not in completed.stderr
        assert not machine.socket_path.parent.exists()


def test_a_machine_whose_doorway_left_a_socket_nothing_listens_on_says_the_doorway_is_not_running() -> None:
    """curl's own status for a refused connection (7) is a doorway that is not listening, and is described as one."""
    request = DoorwayOwnerRequest(method="POST", path="doorway/v1/some-operation", body=b"raw bytes")
    with _machine_root("2\n") as machine:
        # Bound and closed without listening: the socket file stays and refuses every connection.
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(machine.socket_path))

        completed = machine.run(request)

        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip().splitlines()[-1] == OUTCOME_DOORWAY_NOT_RUNNING_MARKER
        # The answer directory the command made is removed as it ends.
        assert [path.name for path in machine.socket_path.parent.iterdir()] == ["owner.sock"]


def test_a_machine_whose_doorway_does_not_answer_in_time_says_so_and_ends_well() -> None:
    with _machine_root("2\n") as machine:
        # A socket that takes a connection and never reads it: the doorway is there and does not answer.
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(machine.socket_path))
            listener.listen(1)
            completed = machine.run(_STATUS_REQUEST, answer_time_limit_seconds=1)

        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == OUTCOME_TIMED_OUT_MARKER
        assert "timed out" in completed.stderr
        assert [path.name for path in machine.socket_path.parent.iterdir()] == ["owner.sock"]


def test_send_returns_what_the_doorway_answered(tmp_path: Path) -> None:
    body = json.dumps({"role": "machine"}).encode()
    outer = answering_vps(tmp_path, doorway_owner_answer_stdout(200, "application/json", body))

    response = send_doorway_owner_request(outer, _STATUS_REQUEST)

    assert response == DoorwayOwnerResponse(status_code=200, content_type="application/json", body=body)
    (recorded,) = cast(AnsweringVps, outer).recorded
    assert recorded.command == doorway_owner_request_command(_STATUS_REQUEST)
    assert recorded.is_kept_out_of_logs


def test_send_reports_an_answer_with_no_content_type_as_having_none(tmp_path: Path) -> None:
    stdout = doorway_owner_answer_stdout(204, "", b"")

    response = send_doorway_owner_request(answering_vps(tmp_path, stdout), _STATUS_REQUEST)

    assert response == DoorwayOwnerResponse(status_code=204, content_type=None, body=b"")


def test_send_raises_for_a_machine_that_runs_no_doorway(tmp_path: Path) -> None:
    with pytest.raises(MachineHasNoDoorwayError):
        send_doorway_owner_request(answering_vps(tmp_path, f"{OUTCOME_NO_DOORWAY_MARKER}\n"), _STATUS_REQUEST)


def test_send_raises_for_a_machine_of_a_newer_generation(tmp_path: Path) -> None:
    with pytest.raises(MachineNewerError):
        send_doorway_owner_request(answering_vps(tmp_path, f"{OUTCOME_MACHINE_NEWER_MARKER}\n"), _STATUS_REQUEST)


@pytest.mark.parametrize(
    ("stdout", "success", "stderr", "expected"),
    [
        ("", False, "curl: (7) Couldn't connect to server", "did not answer.*Couldn't connect"),
        ("MNGR_LATCHKEY_STATUS=200\n", True, "", "without reporting an outcome"),
        ("MNGR_LATCHKEY_STATUS=200\nMNGR_LATCHKEY_OUTCOME=DONE\n", True, "", "could not be read"),
        (
            "MNGR_LATCHKEY_STATUS=abc\nMNGR_LATCHKEY_CONTENT_TYPE=\nMNGR_LATCHKEY_BODY=\nMNGR_LATCHKEY_OUTCOME=DONE\n",
            True,
            "",
            "could not be read",
        ),
    ],
)
def test_send_raises_when_the_doorway_gave_no_answer(
    tmp_path: Path, stdout: str, success: bool, stderr: str, expected: str
) -> None:
    with pytest.raises(DoorwayOwnerRequestError, match=expected):
        send_doorway_owner_request(answering_vps(tmp_path, stdout, success=success, stderr=stderr), _STATUS_REQUEST)


def test_send_tells_a_doorway_that_did_not_answer_in_time_apart(tmp_path: Path) -> None:
    host = answering_vps(tmp_path, f"{OUTCOME_TIMED_OUT_MARKER}\n", stderr="curl: (28) Operation timed out")

    with pytest.raises(DoorwayOwnerRequestTimeoutError, match="did not answer within 55s.*Operation timed out"):
        send_doorway_owner_request(host, _STATUS_REQUEST)


_OOM_KILLED_DOORWAY_STDOUT = "\n".join(
    (
        "MNGR_LATCHKEY_DOWN_UNIT=ActiveState=activating SubState=auto-restart Result=oom-kill ExecMainCode=2 "
        "ExecMainStatus=9 NRestarts=3 ActiveEnterTimestampMonotonic=990000000 "
        "InactiveEnterTimestampMonotonic=998500000 ",
        "MNGR_LATCHKEY_DOWN_UPTIME=1000.00",
        "MNGR_LATCHKEY_DOWN_NOW=1700000000",
        "MNGR_LATCHKEY_DOWN_UPDATER_UNIT=ActiveState=inactive Result=success ",
        "MNGR_LATCHKEY_DOWN_UPDATE_UNFINISHED=no",
        "MNGR_LATCHKEY_DOWN_UPDATE_STATE_WRITTEN_AT=1699990000.5000000000",
        "MNGR_LATCHKEY_DOWN_STARTED_VERSION=0.11.2",
        "MNGR_LATCHKEY_DOWN_INSTALLED_VERSION=0.11.2",
        OUTCOME_DOORWAY_NOT_RUNNING_MARKER,
        "",
    )
)


def test_a_doorway_down_snapshot_reads_the_unit_and_the_updater() -> None:
    assert parse_doorway_down_snapshot(_OOM_KILLED_DOORWAY_STDOUT) == DoorwayDownSnapshot(
        active_state="activating",
        sub_state="auto-restart",
        result="oom-kill",
        main_exit_code=2,
        main_exit_status=9,
        restart_count=3,
        seconds_since_inactive=1.5,
        seconds_since_active=10.0,
        updater_active_state="inactive",
        updater_result="success",
        is_update_unfinished=False,
        seconds_since_update_state_changed=9999.5,
        started_package_version="0.11.2",
        installed_package_version="0.11.2",
    )


def test_a_doorway_down_snapshot_is_unknown_where_the_machine_said_nothing_readable() -> None:
    """No systemctl, no updater files, a unit that never became active since boot, and values this build will not repeat."""
    stdout = "\n".join(
        (
            "MNGR_LATCHKEY_DOWN_UNIT=ActiveState=Not A State SubState= NRestarts=many ActiveEnterTimestampMonotonic=0",
            "MNGR_LATCHKEY_DOWN_UPTIME=",
            "MNGR_LATCHKEY_DOWN_NOW=1700000000",
            "MNGR_LATCHKEY_DOWN_UPDATER_UNIT=",
            "MNGR_LATCHKEY_DOWN_UPDATE_UNFINISHED=yes",
            "MNGR_LATCHKEY_DOWN_UPDATE_STATE_WRITTEN_AT=",
            "MNGR_LATCHKEY_DOWN_STARTED_VERSION=",
            "MNGR_LATCHKEY_DOWN_INSTALLED_VERSION=not a version; rm -rf /",
            OUTCOME_DOORWAY_NOT_RUNNING_MARKER,
        )
    )

    assert parse_doorway_down_snapshot(stdout) == DoorwayDownSnapshot(
        active_state=None,
        sub_state=None,
        result=None,
        main_exit_code=None,
        main_exit_status=None,
        restart_count=None,
        seconds_since_inactive=None,
        seconds_since_active=None,
        updater_active_state=None,
        updater_result=None,
        is_update_unfinished=True,
        seconds_since_update_state_changed=None,
        started_package_version=None,
        installed_package_version=None,
    )


def test_a_machine_whose_doorway_is_down_reports_what_systemd_says_of_its_units(tmp_path: Path) -> None:
    """The description's shell reads each unit's properties as ``systemctl show`` prints them, and the snapshot carries them."""
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    fake_systemctl = bin_directory / "systemctl"
    fake_systemctl.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        "  imbue-doorway) printf '%s\\n' ActiveState=activating SubState=auto-restart Result=signal "
        "ExecMainCode=2 ExecMainStatus=9 NRestarts=4 ActiveEnterTimestampMonotonic=0 "
        "InactiveEnterTimestampMonotonic=1 ;;\n"
        "  imbue-doorway-update) printf '%s\\n' ActiveState=activating Result=success ;;\n"
        "esac\n"
    )
    fake_systemctl.chmod(0o755)
    with _machine_root("2\n") as machine:
        completed = machine.run(_STATUS_REQUEST, path_prefix=bin_directory)

    assert completed.returncode == 0, completed.stderr
    snapshot = parse_doorway_down_snapshot(completed.stdout)
    assert (snapshot.active_state, snapshot.sub_state, snapshot.result) == ("activating", "auto-restart", "signal")
    assert (snapshot.main_exit_code, snapshot.main_exit_status, snapshot.restart_count) == (2, 9, 4)
    assert snapshot.seconds_since_active is None
    # Its age needs /proc/uptime, which macOS lacks: the stamp itself is what this shell must carry.
    assert "InactiveEnterTimestampMonotonic=1 " in completed.stdout
    assert (snapshot.updater_active_state, snapshot.updater_result) == ("activating", "success")
    assert snapshot.is_update_unfinished is not None


def test_send_raises_for_a_doorway_that_is_not_running_with_what_the_machine_said_of_it(tmp_path: Path) -> None:
    host = answering_vps(tmp_path, _OOM_KILLED_DOORWAY_STDOUT)

    with pytest.raises(DoorwayNotRunningError) as raised:
        send_doorway_owner_request(host, _STATUS_REQUEST)

    assert isinstance(raised.value, DoorwayOwnerRequestError)
    assert raised.value.snapshot.result == "oom-kill"
    assert raised.value.snapshot.restart_count == 3
    message = str(raised.value)
    assert "is not running" in message
    assert "unit activating/auto-restart, result oom-kill, main process code 2 status 9, restarts 3" in message
    assert "updater unit inactive result success, update run unfinished False" in message
    assert "started package version 0.11.2, installed package version 0.11.2" in message


def test_send_raises_when_the_machine_cannot_be_reached(tmp_path: Path) -> None:
    outer = cast(OuterHostInterface, UnreachableVps(root=tmp_path / "vps", error=MngrError("connection reset")))

    with pytest.raises(DoorwayOwnerRequestError, match="could not be reached: connection reset"):
        send_doorway_owner_request(outer, _STATUS_REQUEST)


def test_send_refuses_a_request_too_large_for_one_command(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, "")
    request = DoorwayOwnerRequest(method="POST", path="doorway/v1/big", body=b"x" * MAX_REMOTE_COMMAND_BYTES)

    with pytest.raises(DoorwayOwnerRequestError, match="past the"):
        send_doorway_owner_request(outer, request)

    assert cast(AnsweringVps, outer).recorded == []


_DEVICE_RECORD = DeviceRecord(
    device_id=DesktopDeviceId("desktop-7714"),
    hostname="laptop-7714.local",
    port=41988,
    gateway_password="gateway-password-3391",
    permissions_override="override-jwt-6027",
)
_ANNOUNCEMENT_REQUEST = DoorwayOwnerRequest(
    method="POST",
    path="doorway/v1/devices/announce",
    headers={"Content-Type": "application/json"},
    body=_DEVICE_RECORD.model_dump_json().encode("utf-8"),
)


def test_an_announcement_by_operation_sends_the_doorway_the_record_as_json(tmp_path: Path) -> None:
    """The body is the record the document carries, under the names the doorway reads it by."""
    outer = answering_vps(tmp_path, doorway_owner_answer_stdout(200, "application/json", b"{}"))

    announce_device_by_operation(outer, _DEVICE_RECORD, HostId.generate())

    (recorded,) = cast(AnsweringVps, outer).recorded
    assert recorded.command == doorway_owner_request_command(_ANNOUNCEMENT_REQUEST)
    assert recorded.is_kept_out_of_logs
    with _machine_running_a_stand_in_doorway("2\n") as (machine, received):
        machine.run(_ANNOUNCEMENT_REQUEST)
    (request,) = received
    assert (request.method, request.target, request.content_type) == (
        "POST",
        "/doorway/v1/devices/announce",
        "application/json",
    )
    assert json.loads(request.body) == {
        "device_id": "desktop-7714",
        "hostname": "laptop-7714.local",
        "port": 41988,
        "gateway_password": "gateway-password-3391",
        "permissions_override": "override-jwt-6027",
    }


@pytest.mark.parametrize("status_code", [400, 404, 500, 503])
def test_an_announcement_the_doorway_refuses_or_fails_is_a_failed_transfer_that_quotes_no_secret(
    tmp_path: Path, status_code: int
) -> None:
    host_id = HostId.generate()
    answer = json.dumps({"code": "BAD_REQUEST", "error": "gateway-password-3391 is not a record", "detail": None})
    outer = answering_vps(tmp_path, doorway_owner_answer_stdout(status_code, "application/json", answer.encode()))

    with pytest.raises(MachineTransferError) as refused:
        announce_device_by_operation(outer, _DEVICE_RECORD, host_id)

    message = str(refused.value)
    assert f"answered the devices.announce operation with status {status_code}" in message
    assert str(host_id) in message
    assert "gateway-password-3391" not in message
    assert "override-jwt-6027" not in message
    assert (refused.value.sent, refused.value.expected) == ({SentToMachine.DEVICE_RECORD}, frozenset())


@pytest.mark.parametrize(("status_code", "is_not_served"), [(404, True), (400, False), (500, False)])
def test_only_an_announcement_answered_as_not_found_says_the_doorway_does_not_serve_the_operation(
    tmp_path: Path, status_code: int, is_not_served: bool
) -> None:
    outer = answering_vps(tmp_path, doorway_owner_answer_stdout(status_code, "application/json", b"{}"))

    with pytest.raises(MachineTransferError) as refused:
        announce_device_by_operation(outer, _DEVICE_RECORD, HostId.generate())

    assert isinstance(refused.value, DoorwayOperationNotServedError) == is_not_served


def test_an_announcement_by_operation_to_a_machine_that_runs_no_doorway_says_so(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, f"{OUTCOME_NO_DOORWAY_MARKER}\n")

    with pytest.raises(MachineHasNoDoorwayError):
        announce_device_by_operation(outer, _DEVICE_RECORD, HostId.generate())


_WEB_ACCESS_HOST_ID = HostId("host-0d0e5d8344bc4b019948c3c6266c573e")
_ANSWER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHostKey4471"
_OPEN_SIGNED_LISTENER = {
    "state": "OPEN",
    "reason": None,
    "host_id": str(_WEB_ACCESS_HOST_ID),
    "answer_key": _ANSWER_KEY,
}


def _web_access_request(is_open: bool) -> DoorwayOwnerRequest:
    return DoorwayOwnerRequest(
        method="POST",
        path="doorway/v1/machine/web-access",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"is_open": is_open, "host_id": str(_WEB_ACCESS_HOST_ID)}).encode("utf-8"),
    )


@pytest.mark.parametrize("is_open", [True, False])
def test_web_access_by_operation_sends_the_doorway_whether_it_is_open_and_for_which_host(
    tmp_path: Path, is_open: bool
) -> None:
    answer = json.dumps({"signed_listener": _OPEN_SIGNED_LISTENER}).encode()
    outer = answering_vps(tmp_path, doorway_owner_answer_stdout(200, "application/json", answer))

    status = set_web_access_by_operation(outer, _WEB_ACCESS_HOST_ID, is_open)

    assert status == SignedListenerStatus(
        state="OPEN", reason=None, host_id=str(_WEB_ACCESS_HOST_ID), answer_key=_ANSWER_KEY
    )
    (recorded,) = cast(AnsweringVps, outer).recorded
    assert recorded.command == doorway_owner_request_command(_web_access_request(is_open))
    with _machine_running_a_stand_in_doorway("2\n") as (machine, received):
        machine.run(_web_access_request(is_open))
    (request,) = received
    assert (request.method, request.target, request.content_type) == (
        "POST",
        "/doorway/v1/machine/web-access",
        "application/json",
    )
    assert json.loads(request.body) == {"is_open": is_open, "host_id": "host-0d0e5d8344bc4b019948c3c6266c573e"}


def test_web_access_by_operation_takes_an_answer_that_does_not_describe_the_listener(tmp_path: Path) -> None:
    """The doorway took the operation, which is what was asked of it; what it says of the listener is for a log."""
    outer = answering_vps(tmp_path, doorway_owner_answer_stdout(200, "application/json", b"{}"))

    assert set_web_access_by_operation(outer, _WEB_ACCESS_HOST_ID, True) is None


@pytest.mark.parametrize(("status_code", "is_not_served"), [(404, True), (400, False), (409, False), (500, False)])
def test_web_access_by_operation_tells_a_doorway_that_does_not_serve_it_from_one_that_refuses(
    tmp_path: Path, status_code: int, is_not_served: bool
) -> None:
    outer = answering_vps(tmp_path, doorway_owner_answer_stdout(status_code, "application/json", b"{}"))

    with pytest.raises(MachineTransferError) as refused:
        set_web_access_by_operation(outer, _WEB_ACCESS_HOST_ID, True)

    assert isinstance(refused.value, DoorwayOperationNotServedError) == is_not_served
    assert f"answered the {WEB_ACCESS_OPERATION} operation with status {status_code}" in str(refused.value)
    assert (refused.value.sent, refused.value.expected) == ({SentToMachine.WEB_ACCESS}, frozenset())


def test_web_access_by_operation_to_a_machine_that_runs_no_doorway_says_so(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, f"{OUTCOME_NO_DOORWAY_MARKER}\n")

    with pytest.raises(MachineHasNoDoorwayError):
        set_web_access_by_operation(outer, _WEB_ACCESS_HOST_ID, True)


def test_a_signed_listener_status_keeps_what_this_build_reads_and_drops_what_a_newer_doorway_adds() -> None:
    body = json.dumps({"signed_listener": {**_OPEN_SIGNED_LISTENER, "added_later": 7}, "role": "machine"}).encode()

    assert parse_signed_listener_status(body) == SignedListenerStatus(
        state="OPEN", reason=None, host_id=str(_WEB_ACCESS_HOST_ID), answer_key=_ANSWER_KEY
    )


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b"{}",
        b'{"signed_listener": "OPEN"}',
        b'{"signed_listener": {"reason": null}}',
        b'{"signed_listener": {"state": 3}}',
    ],
)
def test_an_answer_that_holds_no_signed_listener_this_build_reads_has_none(body: bytes) -> None:
    assert parse_signed_listener_status(body) is None


def test_a_doorway_from_before_the_signed_path_says_only_that_its_listener_is_closed() -> None:
    assert parse_signed_listener_status(b'{"signed_listener": {"state": "CLOSED"}}') == SignedListenerStatus(
        state="CLOSED", reason=None, host_id=None, answer_key=None
    )
