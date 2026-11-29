import json
import os
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import click
import pytest
from click.testing import CliRunner

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.profiling import disable
from imbue.imbue_common.profiling import get_profiler
from imbue.minds.bootstrap import STUDIO_ROOTS_OVERRIDE_ENV_VAR
from imbue.minds.cli.run import _announce_bare_origin_sign_in
from imbue.minds.cli.run import _enable_profile_writer
from imbue.minds.cli.run import _local_doorway_answer_key_for_workspace
from imbue.minds.cli.run import _restart_supervisor_then_prewarm_gateway_client
from imbue.minds.cli.run import run
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.forward_identity import ForwardHeadersFile
from imbue.minds.desktop_client.forward_identity import ForwardIdentityPublisher
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.local_doorway import LocalDoorway
from imbue.minds.desktop_client.latchkey.testing import build_local_doorway_for_test
from imbue.minds.desktop_client.latchkey.testing import local_doorway_latchkey_directory_for_test
from imbue.minds.desktop_client.latchkey.testing import read_stand_in_doorway_starts
from imbue.minds.desktop_client.latchkey.testing import stand_in_doorway_report_path
from imbue.minds.desktop_client.latchkey.testing import write_stand_in_doorway
from imbue.minds.primitives import OneTimeCode
from imbue.minds.primitives import OutputFormat
from imbue.mngr.primitives import AgentId
from imbue.mngr_latchkey.forward_supervisor import LatchkeyForwardSupervisor
from imbue.mngr_latchkey.forward_supervisor import live_forward_owner
from imbue.mngr_latchkey.store import LatchkeyForwardOwner
from imbue.mngr_latchkey.store import plugin_data_dir
from imbue.mngr_latchkey.testing import FAKE_MNGR_FORWARD_ARGUMENTS_FILENAME
from imbue.mngr_latchkey.testing import wait_for_fake_mngr_forward_ready
from imbue.mngr_latchkey.testing import write_fake_mngr_forward_binary


def test_profile_option_reads_the_env_var_the_electron_shell_sets() -> None:
    [option] = [param for param in run.params if param.name == "profile_path"]

    assert isinstance(option, click.Option)
    assert option.envvar == "MINDS_PROFILE_FILE"
    assert option.default is None


def test_enable_profile_writer_refuses_a_path_under_the_logs_directory(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    with pytest.raises(click.ClickException, match="logs directory"):
        _enable_profile_writer(log_dir / "nested" / "trace.json", log_dir)
    with pytest.raises(click.ClickException):
        _enable_profile_writer(tmp_path / "elsewhere" / ".." / "logs" / "trace.json", log_dir)

    assert get_profiler().is_enabled is False
    assert not (log_dir / "nested").exists()


def test_enable_profile_writer_starts_the_trace_file_named_after_the_run(tmp_path: Path) -> None:
    trace_path = tmp_path / "profiles" / "share.json"

    _enable_profile_writer(trace_path, tmp_path / "logs")

    assert get_profiler().is_enabled is True
    disable()
    events = json.loads(trace_path.read_text())
    assert [event["args"]["name"] for event in events if event["name"] == "process_name"] == ["minds run"]


def test_run_stops_at_startup_on_a_workspace_name_base_that_cannot_be_a_host_name() -> None:
    result = CliRunner().invoke(run, [], env={"MINDS_DEFAULT_WORKSPACE_NAME_BASE": "!!!"})

    assert result.exit_code != 0
    assert "MINDS_DEFAULT_WORKSPACE_NAME_BASE='!!!' is not a usable workspace name base" in result.output


def test_run_stops_at_startup_on_a_local_doorway_switch_that_is_neither_on_nor_off() -> None:
    result = CliRunner().invoke(run, [], env={"MINDS_LOCAL_DOORWAY": "yes"})

    assert result.exit_code != 0
    assert "MINDS_LOCAL_DOORWAY must be 1 or 0, not 'yes'" in result.output
    # Before the run's first write, so there is nothing it started to undo.
    assert not Path(os.environ[STUDIO_ROOTS_OVERRIDE_ENV_VAR]).exists()


def _supervisor_over_a_stand_in_forward(tmp_path: Path, local_doorway: LocalDoorway) -> LatchkeyForwardSupervisor:
    """A supervisor of the doorway's latchkey directory whose forward is a stand-in that reports how it was started."""
    return LatchkeyForwardSupervisor(
        mngr_binary=str(write_fake_mngr_forward_binary(tmp_path)),
        latchkey_binary="latchkey",
        latchkey_directory=local_doorway.latchkey.latchkey_directory,
        gateway_port=local_doorway.addresses.agent_port,
        signed_listener_port=local_doorway.addresses.signed_port,
    )


def _forward_data_dir(tmp_path: Path) -> Path:
    """The directory the stand-in forward of :func:`_supervisor_over_a_stand_in_forward` claims and reports in."""
    return plugin_data_dir(local_doorway_latchkey_directory_for_test(tmp_path))


def _arguments_of_the_running_forward(tmp_path: Path) -> list[str]:
    """The arguments the stand-in forward that now owns the directory was started with.

    A restart of the supervisor returns once its forward has claimed the directory, which is before that
    forward has written its report.
    """
    forward_data_dir = _forward_data_dir(tmp_path)
    forward = live_forward_owner(forward_data_dir)
    assert forward is not None
    wait_for_fake_mngr_forward_ready(forward_data_dir, forward.pid)
    return json.loads((forward_data_dir / FAKE_MNGR_FORWARD_ARGUMENTS_FILENAME).read_text())


# A client that already holds its credentials, so warming it reaches for no gateway: the stand-in forward serves none.
_UNREACHABLE_GATEWAY_CLIENT_ARGUMENTS = ("http://127.0.0.1:1", "password", "jwt")


@contextmanager
def _doorway_and_its_forward_supervisor(
    tmp_path: Path,
    # The program the doorway is started from, or None for a build that has none.
    doorway_binary: Path | None,
    prepare_directory: Callable[[], None] = lambda: None,
) -> Generator[tuple[LocalDoorway, LatchkeyForwardSupervisor], None, None]:
    """A doorway and the supervisor of a stand-in forward over its latchkey directory, both stopped at the end."""
    with ConcurrencyGroup(name="run-test") as concurrency_group:
        local_doorway = build_local_doorway_for_test(
            tmp_path, concurrency_group, doorway_binary, prepare_directory=prepare_directory
        )
        supervisor = _supervisor_over_a_stand_in_forward(tmp_path, local_doorway)
        try:
            yield local_doorway, supervisor
        finally:
            supervisor.stop()
            local_doorway.stop()


def _start_the_doorway_and_the_forward(supervisor: LatchkeyForwardSupervisor, local_doorway: LocalDoorway) -> None:
    _restart_supervisor_then_prewarm_gateway_client(
        supervisor, LatchkeyGatewayClient.from_credentials(*_UNREACHABLE_GATEWAY_CLIENT_ARGUMENTS), local_doorway
    )


def test_the_doorway_is_started_before_the_forward_which_is_told_its_port(tmp_path: Path) -> None:
    """With a doorway to run, the directory is prepared and the doorway serving before any forward is started."""
    forwards_when_prepared: list[LatchkeyForwardOwner | None] = []
    forward_data_dir = _forward_data_dir(tmp_path)
    with _doorway_and_its_forward_supervisor(
        tmp_path,
        write_stand_in_doorway(tmp_path),
        prepare_directory=lambda: forwards_when_prepared.append(live_forward_owner(forward_data_dir)),
    ) as (local_doorway, supervisor):
        _start_the_doorway_and_the_forward(supervisor, local_doorway)

        assert forwards_when_prepared == [None]
        assert local_doorway.is_running
        assert len(read_stand_in_doorway_starts(stand_in_doorway_report_path(tmp_path))) == 1
        forward_argv = _arguments_of_the_running_forward(tmp_path)
        assert forward_argv[forward_argv.index("--gateway-port") + 1] == str(local_doorway.addresses.agent_port)
        assert forward_argv[forward_argv.index("--signed-listener-port") + 1] == str(
            local_doorway.addresses.signed_port
        )


def test_a_forward_left_by_an_earlier_run_is_stopped_before_the_directory_is_prepared(tmp_path: Path) -> None:
    """Nothing else may be serving the latchkey directory while it is prepared for the doorway."""
    owners_when_prepared: list[LatchkeyForwardOwner | None] = []
    forward_data_dir = _forward_data_dir(tmp_path)
    with _doorway_and_its_forward_supervisor(
        tmp_path,
        write_stand_in_doorway(tmp_path),
        prepare_directory=lambda: owners_when_prepared.append(live_forward_owner(forward_data_dir)),
    ) as (local_doorway, supervisor):
        earlier_forward = supervisor.ensure_running()

        _start_the_doorway_and_the_forward(supervisor, local_doorway)

        assert owners_when_prepared == [None]
        later_forward = live_forward_owner(forward_data_dir)
        assert later_forward is not None and later_forward.pid != earlier_forward.pid


def test_the_forward_is_started_on_the_doorways_port_even_when_the_doorway_does_not_come_up(tmp_path: Path) -> None:
    """A doorway that cannot be started is logged and left to its watch; the forward is told its port all the same."""
    # A build that has no doorway program: every start fails.
    with _doorway_and_its_forward_supervisor(tmp_path, None) as (local_doorway, supervisor):
        _start_the_doorway_and_the_forward(supervisor, local_doorway)

        assert not local_doorway.is_running
        forward_argv = _arguments_of_the_running_forward(tmp_path)
        assert forward_argv[forward_argv.index("--gateway-port") + 1] == str(local_doorway.addresses.agent_port)


@pytest.mark.witnesses("browser-authorization.preauth-no-code")
def test_backend_started_by_the_desktop_app_hands_over_a_preauth_cookie_and_mints_no_one_time_code(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()

    login_url, preauth_cookie = _announce_bare_origin_sign_in(
        auth_store=FileAuthStore(data_directory=auth_dir),
        port=8420,
        is_electron=True,
        output_format=OutputFormat.JSONL,
    )

    assert preauth_cookie is not None
    # The whole event the app reads off stdout: it refuses to start on one without the cookie.
    assert json.loads(capfd.readouterr().out) == {
        "event": "login_url",
        "login_url": login_url,
        "preauth_cookie": preauth_cookie.get_secret_value(),
    }
    assert "one_time_code" not in login_url
    assert list(auth_dir.iterdir()) == []


def test_backend_started_from_a_terminal_announces_a_one_time_login_url_and_no_preauth_cookie(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    auth_store = FileAuthStore(data_directory=auth_dir)

    login_url, preauth_cookie = _announce_bare_origin_sign_in(
        auth_store=auth_store, port=8420, is_electron=False, output_format=OutputFormat.JSONL
    )

    assert preauth_cookie is None
    event = json.loads(capfd.readouterr().out)
    assert event["login_url"] == login_url
    assert "preauth_cookie" not in event
    [code] = parse_qs(urlsplit(login_url).query)["one_time_code"]
    assert auth_store.validate_and_consume_code(code=OneTimeCode(code)) is True
    assert auth_store.validate_and_consume_code(code=OneTimeCode(code)) is False


def test_a_local_workspaces_record_is_given_this_computers_doorway_key_only_while_it_is_shared(tmp_path: Path) -> None:
    """The doorway signs with one key for every workspace it serves, and only a shared one has answers to check."""
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id="user-run-1", email="run@example.com")
    forward_identity = ForwardIdentityPublisher(
        session_store=make_session_store_for_test(tmp_path / "sessions", cli=cli),
        headers_file=ForwardHeadersFile(path=tmp_path / "forward_headers.json"),
    )
    doorway_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDoorwayKey8153"
    shared_agent_id = str(AgentId.generate())
    stand_in = write_stand_in_doorway(tmp_path, answer_key=f"{doorway_key} doorway@laptop")
    with ConcurrencyGroup(name="run-test") as concurrency_group:
        local_doorway = build_local_doorway_for_test(tmp_path, concurrency_group, stand_in)
        try:
            local_doorway.start()
            forward_identity.mark_shared(shared_agent_id, "user-run-1")

            key_of_the_shared_workspace = _local_doorway_answer_key_for_workspace(
                local_doorway, forward_identity, shared_agent_id
            )
            key_of_another_workspace = _local_doorway_answer_key_for_workspace(
                local_doorway, forward_identity, str(AgentId.generate())
            )
            key_with_no_doorway = _local_doorway_answer_key_for_workspace(None, forward_identity, shared_agent_id)
        finally:
            local_doorway.stop()

    # As the record names it: the key's type and its base64, without the comment.
    assert key_of_the_shared_workspace == doorway_key
    assert key_of_another_workspace is None
    assert key_with_no_doorway is None
