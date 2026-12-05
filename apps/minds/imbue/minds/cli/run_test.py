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
from imbue.minds.cli.run import _discovered_provider_kind_of_workspace
from imbue.minds.cli.run import _enable_profile_writer
from imbue.minds.cli.run import _install_app_for_create_attempt
from imbue.minds.cli.run import _local_doorway_answer_key_for_workspace
from imbue.minds.cli.run import _restart_supervisor_then_prewarm_gateway_client
from imbue.minds.cli.run import run
from imbue.minds.desktop_client.app_install import AppInstallOutcome
from imbue.minds.desktop_client.app_install import AppInstallResult
from imbue.minds.desktop_client.app_install import AppSource
from imbue.minds.desktop_client.app_install import FirstChatHandoverResult
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.forward_identity import ForwardHeadersFile
from imbue.minds.desktop_client.forward_identity import ForwardIdentityPublisher
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.local_doorway import LocalDoorway
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.latchkey.testing import FixedHostBackendResolver
from imbue.minds.desktop_client.latchkey.testing import build_local_doorway_for_test
from imbue.minds.desktop_client.latchkey.testing import local_doorway_latchkey_directory_for_test
from imbue.minds.desktop_client.latchkey.testing import read_stand_in_doorway_starts
from imbue.minds.desktop_client.latchkey.testing import stand_in_doorway_report_path
from imbue.minds.desktop_client.latchkey.testing import write_stand_in_doorway
from imbue.minds.desktop_client.mock_machine_operator_test import RecordingMachineOperator
from imbue.minds.desktop_client.mock_machine_operator_test import build_recording_machine_operator
from imbue.minds.desktop_client.testing import app_install_exec_result
from imbue.minds.desktop_client.testing import build_resolver_restarted_after_discovering
from imbue.minds.primitives import OneTimeCode
from imbue.minds.primitives import OutputFormat
from imbue.minds.utils.testing import ScriptedMngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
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


def _operator_over_one_workspace(
    tmp_path: Path, agent_id: AgentId, provider_name: str | None
) -> RecordingMachineOperator:
    """An operator that knows one workspace, on a host of ``provider_name``."""
    latchkey_directory = tmp_path / "latchkey"
    latchkey_directory.mkdir()
    return build_recording_machine_operator(
        FakeAccountsLatchkey(latchkey_directory=latchkey_directory, latchkey_binary="/nonexistent"),
        backend_resolver=FixedHostBackendResolver(
            url_by_agent_and_service={},
            fixed_host_id=HostId.generate(),
            known_agent_ids=(agent_id,),
            provider_name=provider_name,
        ),
    )


def test_a_workspace_is_placed_on_the_provider_discovery_names_and_an_unknown_one_on_none() -> None:
    agent_id = AgentId.generate()
    resolver = FixedHostBackendResolver(
        url_by_agent_and_service={},
        fixed_host_id=HostId.generate(),
        known_agent_ids=(agent_id,),
        provider_name="docker",
    )

    assert _discovered_provider_kind_of_workspace(resolver, str(agent_id)) == "docker"
    assert _discovered_provider_kind_of_workspace(resolver, str(AgentId.generate())) is None


def test_a_workspace_discovery_does_not_report_now_is_placed_on_the_provider_it_was_last_found_on(
    tmp_path: Path,
) -> None:
    """Before the first discovery of a run, and while Docker is not running, the live snapshot holds no workspace."""
    agent_id = AgentId.generate()

    resolver_of_the_next_run = build_resolver_restarted_after_discovering(
        tmp_path / "last_good_agent_topology.json", agent_id, "docker"
    )

    assert resolver_of_the_next_run.get_agent_display_info(agent_id) is None
    assert _discovered_provider_kind_of_workspace(resolver_of_the_next_run, str(agent_id)) == "docker"
    assert _discovered_provider_kind_of_workspace(resolver_of_the_next_run, str(AgentId.generate())) is None


def _forward_identity_for_test(tmp_path: Path) -> ForwardIdentityPublisher:
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id="user-run-1", email="run@example.com")
    return ForwardIdentityPublisher(
        session_store=make_session_store_for_test(tmp_path / "sessions", cli=cli),
        headers_file=ForwardHeadersFile(path=tmp_path / "forward_headers.json"),
    )


_DOORWAY_KEY_OF_THIS_COMPUTER = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDoorwayKey8153"


@pytest.mark.parametrize(
    ("provider_name", "expected_key"),
    [
        ("docker", _DOORWAY_KEY_OF_THIS_COMPUTER),
        ("lima", _DOORWAY_KEY_OF_THIS_COMPUTER),
        (f"modal_{'1' * 32}", None),
        (f"aws_{'2' * 32}", None),
        (f"imbue_cloud_{'3' * 32}", None),
        (None, None),
    ],
)
def test_only_a_shared_workspace_this_computer_hosts_is_given_this_computers_doorway_key(
    tmp_path: Path, provider_name: str | None, expected_key: str | None
) -> None:
    """The doorway signs with one key for every workspace it serves to the web, which are the shared ones that run
    on this computer. A Modal sandbox runs on none, and a machine's doorway has a key of its own."""
    forward_identity = _forward_identity_for_test(tmp_path)
    agent_id = AgentId.generate()
    operator = _operator_over_one_workspace(tmp_path, agent_id, provider_name)
    stand_in = write_stand_in_doorway(tmp_path, answer_key=f"{_DOORWAY_KEY_OF_THIS_COMPUTER} doorway@laptop")
    with ConcurrencyGroup(name="run-test") as concurrency_group:
        local_doorway = build_local_doorway_for_test(tmp_path, concurrency_group, stand_in)
        try:
            local_doorway.start()
            key_before_it_is_shared = _local_doorway_answer_key_for_workspace(
                operator, local_doorway, forward_identity, str(agent_id)
            )
            forward_identity.mark_shared(str(agent_id), "user-run-1")

            key_once_shared = _local_doorway_answer_key_for_workspace(
                operator, local_doorway, forward_identity, str(agent_id)
            )
            key_with_no_doorway = _local_doorway_answer_key_for_workspace(
                operator, None, forward_identity, str(agent_id)
            )
        finally:
            local_doorway.stop()

    assert key_before_it_is_shared is None
    # As the record names it: the key's type and its base64, without the comment.
    assert key_once_shared == expected_key
    assert key_with_no_doorway is None


def test_the_app_a_workspace_is_created_with_is_installed_by_an_installer_told_to_hand_it_to_the_first_chat() -> None:
    app_source = AppSource(git_url="https://github.com/example/todo-app-27745", branch="v1.4.0")
    workspace_agent_id = AgentId()
    caller = ScriptedMngrCaller(
        results=(
            app_install_exec_result(
                {
                    "result": "installed",
                    "name": "todo",
                    "problems": [],
                    "first_chat_handover": {"result": "kept", "chat_id": "", "detail": ""},
                }
            ),
        )
    )

    outcome = _install_app_for_create_attempt(caller, MngrCliBackendResolver(), workspace_agent_id, app_source)

    assert outcome == AppInstallOutcome(
        result=AppInstallResult.INSTALLED, app_name="todo", first_chat_handover=FirstChatHandoverResult.KEPT
    )
    (install_call,) = caller.calls
    assert install_call[:3] == ["exec", "--agent", str(workspace_agent_id)]
    assert (
        "app-install install https://github.com/example/todo-app-27745 --branch v1.4.0 --hand-over-to-first-chat;"
        in install_call[3]
    )
