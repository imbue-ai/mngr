import os
import signal
import sys
from pathlib import Path

import pytest

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.desktop_client.latchkey.local_doorway import DOORWAY_BINARY_ENV_VAR
from imbue.minds.desktop_client.latchkey.local_doorway import DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR
from imbue.minds.desktop_client.latchkey.local_doorway import LOCAL_DOORWAY_ENV_VAR
from imbue.minds.desktop_client.latchkey.local_doorway import LocalDoorway
from imbue.minds.desktop_client.latchkey.local_doorway import _checkout_root_holding
from imbue.minds.desktop_client.latchkey.local_doorway import allocate_free_port_other_than
from imbue.minds.desktop_client.latchkey.local_doorway import choose_local_doorway_addresses
from imbue.minds.desktop_client.latchkey.local_doorway import decide_is_local_doorway_enabled
from imbue.minds.desktop_client.latchkey.local_doorway import doorway_source_for_machines
from imbue.minds.desktop_client.latchkey.local_doorway import find_checkout_root
from imbue.minds.desktop_client.latchkey.local_doorway import is_doorway_missing_from_build
from imbue.minds.desktop_client.latchkey.local_doorway import read_local_doorway_operations
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_doorway_binary
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_doorway_machine_package_directory
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_local_doorway_answer_key_path
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_local_doorway_owner_socket_path
from imbue.minds.desktop_client.latchkey.local_doorway import resolve_local_doorway_setting
from imbue.minds.desktop_client.latchkey.local_doorway import set_local_doorway_web_access
from imbue.minds.desktop_client.latchkey.mock_local_doorway_test import ReceivedWebAccess
from imbue.minds.desktop_client.latchkey.mock_local_doorway_test import running_local_doorway_stand_in
from imbue.minds.desktop_client.latchkey.testing import LOCAL_DOORWAY_TEST_DEVICE
from imbue.minds.desktop_client.latchkey.testing import build_local_doorway_for_test
from imbue.minds.desktop_client.latchkey.testing import is_doorway_program_running
from imbue.minds.desktop_client.latchkey.testing import read_stand_in_doorway_starts
from imbue.minds.desktop_client.latchkey.testing import stand_in_doorway_report_path
from imbue.minds.desktop_client.latchkey.testing import write_stand_in_doorway
from imbue.minds.desktop_client.update_channel import ReleaseChannel
from imbue.minds.errors import LocalDoorwayError
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import capture_log_warnings
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import write_executable_script
from imbue.mngr_latchkey.core import GATEWAY_MAX_BODY_SIZE_BYTES
from imbue.mngr_latchkey.core import gateway_extensions_directory
from imbue.mngr_latchkey.core import wait_for_port_listening
from imbue.mngr_latchkey.doorway_source import DoorwayChannel
from imbue.mngr_latchkey.doorway_source import DoorwayRepository
from imbue.mngr_latchkey.doorway_source import DoorwaySource
from imbue.mngr_latchkey.remote.doorway_package import DOORWAY_PACKAGE_MANIFEST_FILENAME
from imbue.mngr_latchkey.remote.mock_outer_host_test import write_doorway_package_directory
from imbue.mngr_latchkey.store import permissions_path_for_host

_WAIT_SECONDS = 20.0


def _is_agent_port_open(doorway: LocalDoorway) -> bool:
    return wait_for_port_listening(doorway.latchkey.listen_host, doorway.addresses.agent_port, timeout=0.0)


def _warnings_of_serving_no_agent(warnings: list[str]) -> list[str]:
    return [warning for warning in warnings if "is serving no agent" in warning]


def _write_doorway_that_answers_every_request_with(path: Path, answer: bytes) -> None:
    """Write a doorway whose owner socket accepts a connection and answers whatever is asked with ``answer``."""
    write_executable_script(
        path,
        f"#!{sys.executable}\n"
        "import os, socketserver\n"
        "class Owner(socketserver.BaseRequestHandler):\n"
        "    def handle(self):\n"
        "        if self.request.recv(65536):\n"
        f"            self.request.sendall({answer!r})\n"
        "socketserver.UnixStreamServer(os.environ['DOORWAY_OWNER_SOCKET_PATH'], Owner).serve_forever()\n",
    )


def test_start_prepares_the_directory_and_starts_the_doorway_in_its_desktop_role(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    prepared: list[str] = []
    stand_in = write_stand_in_doorway(tmp_path)
    doorway = build_local_doorway_for_test(
        tmp_path,
        root_concurrency_group,
        stand_in,
        prepare_directory=lambda: prepared.append("prepared"),
    )
    doorways_to_stop.append(doorway)

    doorway.start()

    assert doorway.is_running
    assert is_doorway_program_running(stand_in)
    assert _is_agent_port_open(doorway)
    assert prepared == ["prepared"]
    (start,) = read_stand_in_doorway_starts(stand_in_doorway_report_path(tmp_path))
    assert start.role == ("desktop",)
    environment = start.env
    latchkey = doorway.latchkey
    assert environment["LATCHKEY_DIRECTORY"] == str(latchkey.latchkey_directory)
    assert environment["LATCHKEY_GATEWAY_LISTEN_PORT"] == str(doorway.addresses.agent_port)
    assert environment["LATCHKEY_GATEWAY_LISTEN_PASSWORD"] == "hunter2"
    assert environment["LATCHKEY_ENCRYPTION_KEY"]
    owner_socket_path = doorway.addresses.owner_socket_path
    assert environment["DOORWAY_OWNER_SOCKET_PATH"] == str(owner_socket_path)
    # Only this user can reach the socket, which is what makes a request on it the owner's.
    assert owner_socket_path.is_socket()
    assert owner_socket_path.parent.stat().st_mode & 0o777 == 0o700
    # What the gateway's own device list answers with.
    assert environment["LATCHKEY_EXTENSION_LOCAL_DEVICE_ID"] == LOCAL_DOORWAY_TEST_DEVICE.device_id
    assert environment["LATCHKEY_EXTENSION_LOCAL_DEVICE_HOSTNAME"] == LOCAL_DOORWAY_TEST_DEVICE.hostname
    assert environment["DOORWAY_EXTENSION_DATA_DIRECTORY"] == str(
        gateway_extensions_directory(latchkey.latchkey_directory)
    )
    assert environment["DOORWAY_PARENT_PID"] == str(os.getpid())
    assert environment["DOORWAY_MAX_BODY_SIZE_BYTES"] == str(GATEWAY_MAX_BODY_SIZE_BYTES)
    assert environment["LATCHKEY_EXTENSION_MINDS_API_URL"] == "http://127.0.0.1:8420"

    doorway.stop()

    assert not doorway.is_running
    assert poll_until(lambda: not is_doorway_program_running(stand_in), timeout=_WAIT_SECONDS)


def test_the_doorway_is_told_the_directory_that_holds_each_hosts_permissions(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, write_stand_in_doorway(tmp_path))
    doorways_to_stop.append(doorway)

    doorway.start()

    (start,) = read_stand_in_doorway_starts(stand_in_doorway_report_path(tmp_path))
    hosts_directory = Path(start.env["DOORWAY_HOSTS_DIRECTORY"])
    host_id = HostId.generate()
    assert (
        permissions_path_for_host(doorway.latchkey.plugin_data_dir, host_id)
        == hosts_directory / str(host_id) / "latchkey_permissions.json"
    )


def test_a_doorway_that_serves_agents_starts_without_a_warning(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, write_stand_in_doorway(tmp_path))
    doorways_to_stop.append(doorway)

    with capture_log_warnings() as warnings:
        doorway.start()

    assert doorway.is_running
    assert _is_agent_port_open(doorway)
    assert [warning for warning in warnings if "doorway" in warning] == []


def test_a_doorway_that_serves_no_agent_is_kept_and_its_reason_is_logged_once(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    """Its owner side is how such a doorway is looked at and repaired, so it is neither stopped nor started again."""
    stand_in = write_stand_in_doorway(tmp_path, agent_listener_not_serving_reason="EXTENSION_START_FAILED")
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, stand_in)
    doorways_to_stop.append(doorway)
    report_path = stand_in_doorway_report_path(tmp_path)

    with capture_log_warnings() as warnings:
        doorway.start()
        # What the watch does at each of its checks.
        doorway.ensure_running()
        doorway.ensure_running()

    assert doorway.is_running
    (start,) = read_stand_in_doorway_starts(report_path)
    assert is_doorway_program_running(stand_in)
    assert doorway.addresses.owner_socket_path.is_socket()
    assert not _is_agent_port_open(doorway)
    # The forward is told the agent port whether or not the doorway serves it.
    assert start.env["LATCHKEY_GATEWAY_LISTEN_PORT"] == str(doorway.addresses.agent_port)
    (said,) = _warnings_of_serving_no_agent(warnings)
    assert "EXTENSION_START_FAILED" in said
    assert doorway.latchkey.derive_gateway_password() not in said


def test_a_doorway_started_again_does_not_repeat_why_it_serves_no_agent(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    stand_in = write_stand_in_doorway(tmp_path, agent_listener_not_serving_reason="CURL_NOT_FOUND")
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, stand_in)
    doorways_to_stop.append(doorway)
    report_path = stand_in_doorway_report_path(tmp_path)

    with capture_log_warnings() as warnings:
        doorway.start()
        (first,) = read_stand_in_doorway_starts(report_path)
        os.kill(first.pid, signal.SIGKILL)
        assert poll_until(lambda: not doorway.is_running, timeout=_WAIT_SECONDS)
        doorway.ensure_running()

    assert doorway.is_running
    assert len(read_stand_in_doorway_starts(report_path)) == 2
    assert len(_warnings_of_serving_no_agent(warnings)) == 1


def test_a_doorway_that_serves_no_agent_for_another_reason_says_the_new_one(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    doorway = build_local_doorway_for_test(
        tmp_path,
        root_concurrency_group,
        write_stand_in_doorway(tmp_path, agent_listener_not_serving_reason="LISTEN_FAILED"),
    )
    doorways_to_stop.append(doorway)
    report_path = stand_in_doorway_report_path(tmp_path)

    with capture_log_warnings() as warnings:
        doorway.start()
        (first,) = read_stand_in_doorway_starts(report_path)
        # The program a later start runs gives another reason.
        write_stand_in_doorway(tmp_path, agent_listener_not_serving_reason="STORE_UNREADABLE")
        os.kill(first.pid, signal.SIGKILL)
        assert poll_until(lambda: not doorway.is_running, timeout=_WAIT_SECONDS)
        doorway.ensure_running()

    first_said, second_said = _warnings_of_serving_no_agent(warnings)
    assert "LISTEN_FAILED" in first_said
    assert "STORE_UNREADABLE" in second_said


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(b"", id="no-answer"),
        pytest.param(b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\n\r\n", id="a-failure"),
        pytest.param(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}", id="a-status-without-its-listener"),
    ],
)
def test_a_doorway_whose_status_cannot_be_read_is_kept_and_said_to_be_so(
    answer: bytes, tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    """The owner socket answering is what counts a doorway as up; what its status says is only reported."""
    program = tmp_path / "doorway"
    _write_doorway_that_answers_every_request_with(program, answer)
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, program)
    doorways_to_stop.append(doorway)

    with capture_log_warnings() as warnings:
        doorway.start()

    assert doorway.is_running
    assert is_doorway_program_running(program)
    (said,) = [warning for warning in warnings if "did not say whether it serves agents" in warning]
    assert str(doorway.addresses.owner_socket_path) in said
    assert _warnings_of_serving_no_agent(warnings) == []


def test_a_doorway_that_died_is_started_again_at_the_same_addresses_without_preparing_again(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    prepared: list[str] = []
    doorway = build_local_doorway_for_test(
        tmp_path,
        root_concurrency_group,
        write_stand_in_doorway(tmp_path),
        prepare_directory=lambda: prepared.append("prepared"),
        watch_interval_seconds=0.1,
    )
    doorways_to_stop.append(doorway)
    report_path = stand_in_doorway_report_path(tmp_path)

    doorway.start()
    (first,) = read_stand_in_doorway_starts(report_path)
    os.kill(first.pid, signal.SIGKILL)

    assert poll_until(lambda: len(read_stand_in_doorway_starts(report_path)) == 2, timeout=_WAIT_SECONDS)
    second = read_stand_in_doorway_starts(report_path)[1]
    assert second.pid != first.pid
    for name in ("LATCHKEY_GATEWAY_LISTEN_PORT", "DOORWAY_OWNER_SOCKET_PATH"):
        assert second.env[name] == first.env[name]
    assert poll_until(lambda: doorway.is_running, timeout=_WAIT_SECONDS)
    assert prepared == ["prepared"]


def test_a_stopped_doorway_is_not_started_again(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, write_stand_in_doorway(tmp_path))
    doorway.start()
    doorway.stop()

    doorway.ensure_running()

    assert not doorway.is_running
    assert len(read_stand_in_doorway_starts(stand_in_doorway_report_path(tmp_path))) == 1


def test_start_names_a_doorway_program_that_is_not_there(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    prepared: list[str] = []
    doorway = build_local_doorway_for_test(
        tmp_path,
        root_concurrency_group,
        tmp_path / "no-such-doorway",
        prepare_directory=lambda: prepared.append("prepared"),
    )
    doorways_to_stop.append(doorway)

    with pytest.raises(LocalDoorwayError, match="no-such-doorway"):
        doorway.start()

    assert prepared == []
    assert not doorway.is_running
    # A program that is named can still appear, so the doorway is watched all the same.
    assert doorway._is_watching


def test_start_refuses_a_build_that_has_no_doorway_program(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    prepared: list[str] = []
    doorway = build_local_doorway_for_test(
        tmp_path, root_concurrency_group, None, prepare_directory=lambda: prepared.append("prepared")
    )
    doorways_to_stop.append(doorway)

    with pytest.raises(LocalDoorwayError, match="This build has no doorway program.*use_local_doorway"):
        doorway.start()

    assert prepared == []
    assert not doorway.is_running
    # Nothing but a restart of the app gives this build a program, so nothing keeps trying.
    assert not doorway._is_watching


def test_start_names_a_doorway_program_that_cannot_be_run(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    """A program that is there and not executable is the doorway's failure to start, as one that is missing is."""
    not_executable = tmp_path / "doorway"
    not_executable.write_text(f"#!{sys.executable}\n")
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, not_executable)
    doorways_to_stop.append(doorway)

    with pytest.raises(LocalDoorwayError, match="Failed to start the doorway of this computer"):
        doorway.start()

    assert not doorway.is_running


def test_start_fails_when_the_doorways_owner_socket_never_answers(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    """A doorway that serves agents and has no owner side has not started."""
    idle = tmp_path / "doorway"
    write_executable_script(
        idle,
        f"#!{sys.executable}\n"
        "import os, signal, socket\n"
        "agents = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "agents.bind((os.environ['LATCHKEY_GATEWAY_LISTEN_HOST'], int(os.environ['LATCHKEY_GATEWAY_LISTEN_PORT'])))\n"
        "agents.listen()\n"
        "signal.pause()\n",
    )
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, idle, start_timeout_seconds=0.5)
    doorways_to_stop.append(doorway)

    with pytest.raises(LocalDoorwayError, match="did not accept connections on .*owner-.*sock within 0.5s"):
        doorway.start()

    assert not doorway.is_running
    # The process that never came up is not left behind for the watch to start another beside.
    assert poll_until(lambda: not is_doorway_program_running(idle), timeout=_WAIT_SECONDS)


def test_start_does_not_wait_for_a_doorway_that_exited(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    exiting = tmp_path / "doorway"
    write_executable_script(exiting, f"#!{sys.executable}\nraise SystemExit(3)\n")
    # A start that waited its timeout out would name the timeout, long after this one names the exit.
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, exiting, start_timeout_seconds=60.0)
    doorways_to_stop.append(doorway)

    with pytest.raises(LocalDoorwayError, match="exited with code 3 before it accepted connections"):
        doorway.start()

    assert not doorway.is_running


def test_start_reports_what_a_doorway_that_did_not_come_up_said_without_its_secrets(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    """The doorway's own account of why it did not start is logged where a report of the failure carries it."""
    explaining = tmp_path / "doorway"
    write_executable_script(
        explaining,
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "password = os.environ['LATCHKEY_GATEWAY_LISTEN_PASSWORD']\n"
        "sys.stderr.write(f'The doorway failed to start: curl is missing (password {password})\\n')\n"
        "raise SystemExit(3)\n",
    )
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, explaining)
    doorways_to_stop.append(doorway)

    with capture_log_warnings() as warnings:
        with pytest.raises(LocalDoorwayError, match="exited with code 3"):
            doorway.start()

    (said,) = [warning for warning in warnings if "said before it failed to start" in warning]
    assert "The doorway failed to start: curl is missing (password <redacted>)" in said
    assert doorway.latchkey.derive_gateway_password() not in said


@pytest.mark.parametrize(
    ("environment", "configured", "expected"),
    [
        ({}, None, None),
        ({}, False, False),
        ({}, True, True),
        ({LOCAL_DOORWAY_ENV_VAR: ""}, True, True),
        ({LOCAL_DOORWAY_ENV_VAR: "1"}, False, True),
        ({LOCAL_DOORWAY_ENV_VAR: "0"}, True, False),
        ({LOCAL_DOORWAY_ENV_VAR: "1"}, None, True),
    ],
)
def test_the_environment_overrides_the_setting(
    environment: dict[str, str], configured: bool | None, expected: bool | None
) -> None:
    assert resolve_local_doorway_setting(environment, configured) is expected


def test_any_other_value_of_the_override_is_refused() -> None:
    with pytest.raises(LocalDoorwayError, match="must be 1 or 0"):
        resolve_local_doorway_setting({LOCAL_DOORWAY_ENV_VAR: "yes"}, False)


def test_an_install_that_says_nothing_follows_its_env_where_the_build_has_the_doorway(tmp_path: Path) -> None:
    program = write_stand_in_doorway(tmp_path)
    missing_program = str(tmp_path / "no-such-doorway")

    assert decide_is_local_doorway_enabled(None, True, str(program)) is True
    assert decide_is_local_doorway_enabled(None, False, str(program)) is False
    # A default is not followed by a build that could not start the doorway, which keeps its gateway.
    assert decide_is_local_doorway_enabled(None, True, missing_program) is False
    assert decide_is_local_doorway_enabled(None, True, None) is False


def test_what_the_install_says_is_followed_whatever_its_env_and_its_build(tmp_path: Path) -> None:
    missing_program = str(tmp_path / "no-such-doorway")

    assert decide_is_local_doorway_enabled(False, True, str(write_stand_in_doorway(tmp_path))) is False
    # Turned on by hand, it stays on for a build with no program, and fails where the doorway is started.
    assert decide_is_local_doorway_enabled(True, False, missing_program) is True
    assert decide_is_local_doorway_enabled(True, False, None) is True


def _checkout_with_the_doorway(tmp_path: Path, is_program_built: bool, is_installer_built: bool) -> Path:
    """A directory laid out as a checkout holds the doorway, with whichever of its two builds was made."""
    checkout_root = tmp_path / "checkout"
    doorway_project = checkout_root / "libs" / "doorway"
    (doorway_project / "bin").mkdir(parents=True)
    (doorway_project / "bin" / "doorway.mjs").write_text("#!/usr/bin/env node\n")
    if is_program_built:
        (doorway_project / "dist").mkdir()
        (doorway_project / "dist" / "main.js").write_text("")
    if is_installer_built:
        write_doorway_package_directory(doorway_project / "dist-package", package_architectures=())
    return checkout_root


@pytest.mark.parametrize(
    ("setting", "is_on_by_default", "is_program_present", "is_machine_installer_present", "expected"),
    [
        pytest.param(None, True, True, True, False, id="a-build-that-holds-both"),
        pytest.param(None, True, False, True, True, id="no-program-and-the-choice-left-to-the-env"),
        pytest.param(None, True, True, False, True, id="no-installer"),
        pytest.param(None, True, False, False, True, id="neither"),
        # Whoever turned the doorway off chose the gateway for this computer, which then lacks nothing it uses.
        pytest.param(False, True, False, True, False, id="no-program-with-the-doorway-turned-off"),
        pytest.param(False, True, True, False, True, id="no-installer-with-the-doorway-turned-off"),
        # Turned on by hand with no program, the doorway fails where it is started, which says so itself.
        pytest.param(True, True, False, True, False, id="no-program-with-the-doorway-turned-on"),
        pytest.param(None, False, False, False, False, id="an-env-whose-default-is-the-gateway"),
    ],
)
def test_a_build_lacks_the_doorway_only_where_the_envs_default_would_have_used_the_missing_part(
    setting: bool | None,
    is_on_by_default: bool,
    is_program_present: bool,
    is_machine_installer_present: bool,
    expected: bool,
) -> None:
    assert (
        is_doorway_missing_from_build(
            setting,
            is_on_by_default,
            is_program_present=is_program_present,
            is_machine_installer_present=is_machine_installer_present,
        )
        is expected
    )


def test_the_doorway_program_comes_from_the_environment(tmp_path: Path) -> None:
    built_checkout = _checkout_with_the_doorway(tmp_path, is_program_built=True, is_installer_built=False)

    assert resolve_doorway_binary({}, None) == "doorway"
    # How the Electron shell says its build has no doorway: nothing on PATH, and nothing a checkout built, stands
    # in for it.
    assert resolve_doorway_binary({DOORWAY_BINARY_ENV_VAR: ""}, None) is None
    assert resolve_doorway_binary({DOORWAY_BINARY_ENV_VAR: ""}, built_checkout) is None
    assert resolve_doorway_binary({DOORWAY_BINARY_ENV_VAR: "/opt/studio/doorway"}, None) == "/opt/studio/doorway"
    assert (
        resolve_doorway_binary({DOORWAY_BINARY_ENV_VAR: "/opt/studio/doorway"}, built_checkout)
        == "/opt/studio/doorway"
    )


_MODULE_PATH_IN_A_CHECKOUT = (
    Path("apps") / "minds" / "imbue" / "minds" / "desktop_client" / "latchkey" / "local_doorway.py"
)


def test_the_checkout_these_tests_run_from_is_found() -> None:
    checkout_root = find_checkout_root()

    assert checkout_root is not None
    assert (checkout_root / _MODULE_PATH_IN_A_CHECKOUT).is_file()
    assert (checkout_root / "libs" / "doorway" / "package.json").is_file()


def test_a_checkout_is_known_by_the_doorways_project_where_a_checkout_holds_it(tmp_path: Path) -> None:
    checkout_root = _checkout_with_the_doorway(tmp_path, is_program_built=False, is_installer_built=False)
    (checkout_root / "libs" / "doorway" / "package.json").write_text("{}")
    installed_module = tmp_path / "site-packages" / "imbue" / "minds" / "desktop_client" / "latchkey"

    assert _checkout_root_holding(checkout_root / _MODULE_PATH_IN_A_CHECKOUT) == checkout_root
    # As a wheel installs the module: what is as far above it as a checkout's root would be holds no doorway.
    assert _checkout_root_holding(installed_module / "local_doorway.py") is None
    # Too few directories above the module for any of them to be a checkout's root.
    assert _checkout_root_holding(Path("/imbue/minds/desktop_client/latchkey/local_doorway.py")) is None


def test_a_backend_no_shell_started_runs_the_doorway_its_checkout_built(tmp_path: Path) -> None:
    built_checkout = _checkout_with_the_doorway(tmp_path / "built", is_program_built=True, is_installer_built=False)
    unbuilt_checkout = _checkout_with_the_doorway(
        tmp_path / "unbuilt", is_program_built=False, is_installer_built=False
    )

    assert resolve_doorway_binary({}, built_checkout) == str(
        built_checkout / "libs" / "doorway" / "bin" / "doorway.mjs"
    )
    # The committed launcher imports the build's output, so it is no program until that is there.
    assert resolve_doorway_binary({}, unbuilt_checkout) == "doorway"


def test_a_backend_no_shell_started_holds_the_installer_its_checkout_built(tmp_path: Path) -> None:
    built_checkout = _checkout_with_the_doorway(tmp_path / "built", is_program_built=False, is_installer_built=True)
    unbuilt_checkout = _checkout_with_the_doorway(
        tmp_path / "unbuilt", is_program_built=True, is_installer_built=False
    )
    built_directory = built_checkout / "libs" / "doorway" / "dist-package"

    assert resolve_doorway_machine_package_directory({}, built_checkout) == built_directory
    with capture_log_warnings() as warnings:
        assert resolve_doorway_machine_package_directory({}, unbuilt_checkout) is None
    # A checkout that built none named no directory, so nothing is wrong with one.
    assert warnings == []
    # What the shell says of its build is followed whatever the checkout holds.
    assert (
        resolve_doorway_machine_package_directory({DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR: ""}, built_checkout)
        is None
    )


def test_the_machine_package_is_the_directory_the_environment_names_when_it_holds_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = write_doorway_package_directory(tmp_path / "built")
    (tmp_path / "empty").mkdir()
    monkeypatch.chdir(tmp_path)

    assert resolve_doorway_machine_package_directory({}, None) is None
    assert resolve_doorway_machine_package_directory({DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR: ""}, None) is None
    assert (
        resolve_doorway_machine_package_directory({DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR: str(built)}, None)
        == built
    )
    # The forward that is handed the directory runs somewhere else, so a relative one is made absolute.
    assert (
        resolve_doorway_machine_package_directory({DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR: "built"}, None) == built
    )
    # A directory nothing was built into, and one that is not there, are no package.
    for missing in (tmp_path / "empty", tmp_path / "absent"):
        assert (
            resolve_doorway_machine_package_directory({DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR: str(missing)}, None)
            is None
        )


def test_a_directory_whose_manifest_the_forward_would_refuse_holds_no_machine_package(tmp_path: Path) -> None:
    """What an earlier build of the doorway left in a checkout names no installer, so no machine is marked for it."""
    left_by_an_earlier_build = tmp_path / "dist-package"
    left_by_an_earlier_build.mkdir()
    (left_by_an_earlier_build / DOORWAY_PACKAGE_MANIFEST_FILENAME).write_text(
        '{"package_filename": "imbue-doorway_0.1.0_all.deb", "bootstrap_filename": "bootstrap.sh", "machine_generation": 2}'
    )

    with capture_log_warnings() as warnings:
        resolved = resolve_doorway_machine_package_directory(
            {DOORWAY_MACHINE_PACKAGE_DIRECTORY_ENV_VAR: str(left_by_an_earlier_build)}, None
        )

    assert resolved is None
    assert any("just doorway-package" in warning for warning in warnings)


@pytest.mark.parametrize(
    ("repository", "release_channel", "expected_channel"),
    [
        (DoorwayRepository.RELEASE, ReleaseChannel.STABLE, DoorwayChannel.STABLE),
        (DoorwayRepository.RELEASE, ReleaseChannel.BETA, DoorwayChannel.BETA),
        (DoorwayRepository.RELEASE, ReleaseChannel.ALPHA, DoorwayChannel.ALPHA),
        (DoorwayRepository.DEV, ReleaseChannel.ALPHA, DoorwayChannel.ALPHA),
    ],
)
def test_a_machine_takes_the_doorway_from_the_envs_repository_on_the_apps_own_channel(
    repository: DoorwayRepository, release_channel: ReleaseChannel, expected_channel: DoorwayChannel
) -> None:
    assert doorway_source_for_machines(repository, release_channel) == DoorwaySource(
        repository=repository, channel=expected_channel
    )


def test_the_owner_socket_is_under_the_state_root_when_its_path_fits() -> None:
    path = resolve_local_doorway_owner_socket_path(
        Path("/home/someone/.minds"), "production", platform="linux", environ={}, uid=1000, pid=48213
    )

    assert path == Path("/home/someone/.minds/doorway/owner-48213.sock")


@pytest.mark.parametrize(
    ("platform", "environ", "expected"),
    [
        ("darwin", {"TMPDIR": "/var/folders/ab/T"}, "/var/folders/ab/T/imbue-studio-dev-doorway/owner-48213.sock"),
        ("linux", {"XDG_RUNTIME_DIR": "/run/user/501"}, "/run/user/501/imbue-studio-dev-doorway/owner-48213.sock"),
        # No runtime directory of the user's own: the shared one, in a directory named for the user.
        ("linux", {}, "/tmp/imbue-studio-501-dev-doorway/owner-48213.sock"),
    ],
)
def test_the_owner_socket_falls_back_to_the_users_runtime_directory_when_the_state_root_is_too_long(
    platform: str, environ: dict[str, str], expected: str
) -> None:
    long_state_dir = Path("/Users/someone/Library/Application Support") / ("deeply-nested-" * 6)

    path = resolve_local_doorway_owner_socket_path(
        long_state_dir, "dev", platform=platform, environ=environ, uid=501, pid=48213
    )

    assert path == Path(expected)


def test_start_refuses_an_owner_socket_directory_that_is_a_link_to_somewhere_else(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    """A directory another user could have put in place of this user's own is not trusted with the socket."""
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, write_stand_in_doorway(tmp_path))
    doorways_to_stop.append(doorway)
    socket_directory = doorway.addresses.owner_socket_path.parent
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    socket_directory.parent.mkdir(parents=True, exist_ok=True)
    socket_directory.symlink_to(elsewhere)

    with pytest.raises(LocalDoorwayError, match="is not this user's own directory"):
        doorway.start()

    assert not doorway.is_running
    assert read_stand_in_doorway_starts(stand_in_doorway_report_path(tmp_path)) == ()


def test_start_removes_the_owner_socket_a_backend_that_died_left_and_binds_one_of_its_own(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    """A doorway unlinks its socket's path as it exits, so the one a dead backend left never shares this one's path."""
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, write_stand_in_doorway(tmp_path))
    doorways_to_stop.append(doorway)
    owner_socket_path = doorway.addresses.owner_socket_path
    owner_socket_path.parent.mkdir(parents=True)
    left_by_a_dead_backend = owner_socket_path.parent / "owner-1.sock"
    left_by_a_dead_backend.write_text("")
    unrelated = owner_socket_path.parent / "notes.txt"
    unrelated.write_text("kept")

    doorway.start()

    assert owner_socket_path.name == f"owner-{os.getpid()}.sock"
    assert owner_socket_path.is_socket()
    assert not left_by_a_dead_backend.exists()
    assert unrelated.read_text() == "kept"


def test_the_operations_a_doorway_names_are_read_from_its_status(tmp_path: Path) -> None:
    with running_local_doorway_stand_in(tmp_path, ("snapshot", "requests"), {}) as doorway:
        assert read_local_doorway_operations(doorway.owner_socket_path) == frozenset({"snapshot", "requests"})


def test_the_operations_of_a_doorway_that_is_not_there_cannot_be_read(tmp_path: Path) -> None:
    with pytest.raises(LocalDoorwayError, match="could not be asked for"):
        read_local_doorway_operations(tmp_path / "no-doorway.sock")


_ANSWER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDoorwayAnswerKey2296"
_OWNER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOwnerKey2296"
_WEB_ACCESS_OPERATIONS = ("status", "machine.web-access")


def test_the_doorway_is_told_a_second_port_for_its_signed_listener_and_where_to_keep_its_answer_key(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, write_stand_in_doorway(tmp_path))
    doorways_to_stop.append(doorway)

    doorway.start()

    (start,) = read_stand_in_doorway_starts(stand_in_doorway_report_path(tmp_path))
    signed_port = int(start.env["DOORWAY_SIGNED_LISTEN_PORT"])
    assert signed_port == doorway.addresses.signed_port
    assert signed_port not in (0, doorway.addresses.agent_port)
    answer_key_path = Path(start.env["DOORWAY_ANSWER_KEY_PATH"])
    assert answer_key_path == doorway.answer_key_path
    assert answer_key_path.is_absolute()
    # The doorway makes the key there, in a directory no other user can read.
    assert not answer_key_path.exists()
    assert answer_key_path.parent.stat().st_mode & 0o777 == 0o700


def test_a_second_port_is_asked_for_again_while_the_system_names_the_one_that_is_taken() -> None:
    named_ports = iter([4001, 4001, 4002])

    port = allocate_free_port_other_than("127.0.0.1", 4001, lambda _listen_host: next(named_ports))

    assert port == 4002
    assert list(named_ports) == []


def test_no_second_port_is_given_when_the_system_only_ever_names_the_one_that_is_taken() -> None:
    with pytest.raises(LocalDoorwayError, match="No free port other than 4001"):
        allocate_free_port_other_than("127.0.0.1", 4001, lambda _listen_host: 4001)


def test_the_answer_key_is_kept_under_the_state_root_whatever_directory_the_doorway_runs_in(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"

    assert resolve_local_doorway_answer_key_path(state_dir) == state_dir.resolve() / "doorway" / "answer_key"
    assert resolve_local_doorway_answer_key_path(Path("relative-state")).is_absolute()


def test_start_refuses_an_answer_key_directory_that_is_a_link_to_somewhere_else(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    doorway = build_local_doorway_for_test(
        tmp_path,
        root_concurrency_group,
        write_stand_in_doorway(tmp_path),
        # A socket under another state root, so the key's directory is not also the socket's.
        addresses=choose_local_doorway_addresses(
            "127.0.0.1", tmp_path / "socket-state", f"test-{get_short_random_string()}"
        ),
    )
    doorways_to_stop.append(doorway)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    doorway.answer_key_path.parent.parent.mkdir(parents=True)
    doorway.answer_key_path.parent.symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(LocalDoorwayError, match="the doorway's answer key.*not this user's own directory"):
        doorway.start()

    assert not doorway.is_running


def test_the_answer_key_is_read_from_the_status_of_the_running_doorway(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    doorway = build_local_doorway_for_test(
        tmp_path, root_concurrency_group, write_stand_in_doorway(tmp_path, answer_key=_ANSWER_KEY)
    )
    doorways_to_stop.append(doorway)

    key_before_the_start = doorway.read_answer_key()
    doorway.start()
    key_once_running = doorway.read_answer_key()

    assert key_before_the_start is None
    assert key_once_running == _ANSWER_KEY


def test_a_doorway_from_before_the_signed_listener_names_no_answer_key(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, write_stand_in_doorway(tmp_path))
    doorways_to_stop.append(doorway)
    doorway.start()

    assert doorway.read_answer_key() is None


def test_a_doorway_started_again_is_asked_for_its_answer_key_again(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, doorways_to_stop: list[LocalDoorway]
) -> None:
    """A doorway whose key file was lost makes another key, so what an earlier start said is not kept."""
    stand_in = write_stand_in_doorway(tmp_path, answer_key=_ANSWER_KEY)
    doorway = build_local_doorway_for_test(tmp_path, root_concurrency_group, stand_in)
    doorways_to_stop.append(doorway)
    doorway.start()
    first_key = doorway.read_answer_key()
    (first_start,) = read_stand_in_doorway_starts(stand_in_doorway_report_path(tmp_path))
    another_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAnotherAnswerKey2296"
    write_stand_in_doorway(tmp_path, answer_key=another_key)

    os.kill(first_start.pid, signal.SIGKILL)
    assert poll_until(lambda: not doorway.is_running, timeout=_WAIT_SECONDS)
    doorway.ensure_running()

    assert first_key == _ANSWER_KEY
    assert doorway.read_answer_key() == another_key


def test_opening_web_access_tells_the_doorway_the_host_and_the_keys_that_may_sign_for_it(tmp_path: Path) -> None:
    host_id = HostId.generate()
    with running_local_doorway_stand_in(tmp_path, _WEB_ACCESS_OPERATIONS, {}) as doorway:
        is_served = set_local_doorway_web_access(doorway.owner_socket_path, host_id, True, (_OWNER_KEY,))

        assert is_served
        assert doorway.received_web_access == [
            ReceivedWebAccess(doorway_host=str(host_id), body={"is_open": True, "owner_public_keys": [_OWNER_KEY]})
        ]


def test_an_open_taken_by_a_doorway_whose_signed_listener_is_not_serving_is_said_in_the_log(tmp_path: Path) -> None:
    host_id = HostId.generate()
    with running_local_doorway_stand_in(tmp_path, _WEB_ACCESS_OPERATIONS, {}) as doorway:
        doorway.signed_listener = {"state": "NOT_SERVING", "reason": "LISTEN_FAILED", "host_id": None}
        with capture_loguru(level="WARNING") as log_output:
            is_opened = set_local_doorway_web_access(doorway.owner_socket_path, host_id, True, (_OWNER_KEY,))
            is_closed = set_local_doorway_web_access(doorway.owner_socket_path, host_id, False, ())

    assert is_opened and is_closed
    # Once, for the open: a listener that is closed is not one that should be serving.
    assert log_output.getvalue().count("its signed listener is not serving: LISTEN_FAILED") == 1
    assert str(host_id) in log_output.getvalue()


def test_closing_web_access_names_the_host_and_sends_no_key(tmp_path: Path) -> None:
    host_id = HostId.generate()
    with running_local_doorway_stand_in(tmp_path, _WEB_ACCESS_OPERATIONS, {}) as doorway:
        is_served = set_local_doorway_web_access(doorway.owner_socket_path, host_id, False, (_OWNER_KEY,))

        assert is_served
        assert doorway.received_web_access == [ReceivedWebAccess(doorway_host=str(host_id), body={"is_open": False})]


def test_a_doorway_that_serves_no_web_access_operation_is_said_to_serve_none(tmp_path: Path) -> None:
    with running_local_doorway_stand_in(tmp_path, ("status",), {}) as doorway:
        assert not set_local_doorway_web_access(doorway.owner_socket_path, HostId.generate(), True, (_OWNER_KEY,))


def test_a_doorway_that_refuses_a_telling_of_web_access_fails_it(tmp_path: Path) -> None:
    with running_local_doorway_stand_in(tmp_path, _WEB_ACCESS_OPERATIONS, {}) as doorway:
        doorway.web_access_status_code = 409

        with pytest.raises(LocalDoorwayError, match="answered HTTP 409"):
            set_local_doorway_web_access(doorway.owner_socket_path, HostId.generate(), True, (_OWNER_KEY,))


def test_a_doorway_that_is_not_there_cannot_be_told_of_web_access(tmp_path: Path) -> None:
    with pytest.raises(LocalDoorwayError, match="could not be told"):
        set_local_doorway_web_access(tmp_path / "no-doorway.sock", HostId.generate(), True, (_OWNER_KEY,))
