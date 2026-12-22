"""Integration tests for the start CLI command."""

import json
from collections.abc import Callable
from pathlib import Path

import pluggy
import pytest
from click.testing import CliRunner

from imbue.mngr.api.testing import MARKER_READY_COMMAND_AGENT_TYPE
from imbue.mngr.api.testing import NEVER_READY_COMMAND_AGENT_TYPE
from imbue.mngr.api.testing import NEVER_READY_TIMEOUT_SECONDS
from imbue.mngr.api.testing import READY_MARKER_NAME
from imbue.mngr.cli.start import start
from imbue.mngr.cli.stop import stop
from imbue.mngr.cli.testing import get_state_dir_of_agent_named
from imbue.mngr.hosts.host import Host
from imbue.mngr.utils.testing import create_test_agent_of_type_via_cli
from imbue.mngr.utils.testing import tmux_session_cleanup
from imbue.mngr.utils.testing import tmux_session_exists


@pytest.mark.tmux
def test_start_restart_running_agent(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    create_test_agent: Callable[..., str],
    mngr_test_prefix: str,
) -> None:
    """start --restart on a running agent should stop it and start it fresh.

    The timeout is raised because the sequential tmux create/stop/restart
    operations can exceed the default 10s on a loaded CI runner.
    """
    create_test_agent("restart-running-agent", "sleep 140101")
    session_name = f"{mngr_test_prefix}restart-running-agent"
    assert tmux_session_exists(session_name)

    result = cli_runner.invoke(
        start,
        ["restart-running-agent", "--restart"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "Restarted agent: restart-running-agent" in result.output
    assert tmux_session_exists(session_name)


@pytest.mark.tmux
def test_start_restart_stopped_agent(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    create_test_agent: Callable[..., str],
    mngr_test_prefix: str,
) -> None:
    """start --restart on a stopped agent should simply start it.

    The timeout is raised because the four sequential tmux create/stop/restart/
    readiness operations can exceed the default 10s on a loaded CI runner.
    """
    create_test_agent("restart-stopped-agent", "sleep 140102")
    session_name = f"{mngr_test_prefix}restart-stopped-agent"

    # Stop the agent first
    stop_result = cli_runner.invoke(
        stop,
        ["restart-stopped-agent"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert stop_result.exit_code == 0
    assert not tmux_session_exists(session_name)

    # Restart the stopped agent
    result = cli_runner.invoke(
        start,
        ["restart-stopped-agent", "--restart"],
        obj=plugin_manager,
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "Restarted agent: restart-stopped-agent" in result.output
    assert tmux_session_exists(session_name)


@pytest.mark.tmux
def test_start_reports_the_host_as_not_started_when_it_was_already_online(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    create_test_agent: Callable[..., str],
) -> None:
    """A start against an already-online host must report that it booted nothing.

    ``was_host_started`` is about the host, not the agent list beside it, and a
    named agent is started whatever state it is in -- so a start always reports
    agents. The local host is always online, which is what pins the two apart:
    one agent started, no host started. That is the reading a caller which
    dispatched a start to revive an unresponsive workspace acts on, since a
    start that booted nothing cannot explain what happens next.
    """
    create_test_agent("already-online-host-agent", "sleep 140103")

    result = cli_runner.invoke(
        start,
        ["already-online-host-agent", "--format", "json"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    data = json.loads(result.output.strip())
    assert data["started_agents"] == ["already-online-host-agent"]
    assert data["was_host_started"] is False


def _create_stopped_agent_of_type(
    cli_runner: CliRunner,
    temp_work_dir: Path,
    mngr_test_prefix: str,
    plugin_manager: pluggy.PluginManager,
    agent_name: str,
    agent_type: str,
    command: str,
) -> str:
    session_name = create_test_agent_of_type_via_cli(
        cli_runner, temp_work_dir, mngr_test_prefix, plugin_manager, agent_name, agent_type, command
    )
    stop_result = cli_runner.invoke(stop, [agent_name], obj=plugin_manager, catch_exceptions=False)
    assert stop_result.exit_code == 0, stop_result.output
    assert not tmux_session_exists(session_name)
    return session_name


@pytest.mark.tmux
@pytest.mark.usefixtures("upgradable_agent_types")
def test_start_reports_an_agent_whose_command_exits_at_once_as_not_ready_and_leaves_its_session(
    cli_runner: CliRunner,
    temp_work_dir: Path,
    mngr_test_prefix: str,
    plugin_manager: pluggy.PluginManager,
    local_host: Host,
) -> None:
    agent_name = "start-exits-at-once-30571"
    session_name = _create_stopped_agent_of_type(
        cli_runner,
        temp_work_dir,
        mngr_test_prefix,
        plugin_manager,
        agent_name,
        NEVER_READY_COMMAND_AGENT_TYPE,
        "true",
    )
    with tmux_session_cleanup(session_name):
        stale_marker = get_state_dir_of_agent_named(local_host, agent_name) / READY_MARKER_NAME
        stale_marker.touch()

        result = cli_runner.invoke(start, [agent_name], obj=plugin_manager, catch_exceptions=False)

        assert result.exit_code == 1
        assert (
            f"Agent {agent_name} is not ready: {READY_MARKER_NAME} did not appear within {NEVER_READY_TIMEOUT_SECONDS}s"
            in result.output
        )
        assert "Successfully started" not in result.output
        assert not stale_marker.exists()
        assert tmux_session_exists(session_name)


@pytest.mark.tmux
@pytest.mark.usefixtures("upgradable_agent_types")
def test_start_waits_for_each_agent_and_reports_only_the_one_that_is_not_ready_as_failed(
    cli_runner: CliRunner,
    temp_work_dir: Path,
    mngr_test_prefix: str,
    plugin_manager: pluggy.PluginManager,
) -> None:
    ready_agent_name = "start-ready-30572"
    not_ready_agent_name = "start-not-ready-30573"
    ready_session_name = _create_stopped_agent_of_type(
        cli_runner,
        temp_work_dir,
        mngr_test_prefix,
        plugin_manager,
        ready_agent_name,
        MARKER_READY_COMMAND_AGENT_TYPE,
        f"sh -c 'touch \"$MNGR_AGENT_STATE_DIR/{READY_MARKER_NAME}\" && sleep 305721'",
    )
    with tmux_session_cleanup(ready_session_name):
        not_ready_session_name = _create_stopped_agent_of_type(
            cli_runner,
            temp_work_dir,
            mngr_test_prefix,
            plugin_manager,
            not_ready_agent_name,
            NEVER_READY_COMMAND_AGENT_TYPE,
            "true",
        )
        with tmux_session_cleanup(not_ready_session_name):
            result = cli_runner.invoke(
                start,
                [ready_agent_name, not_ready_agent_name, "--format", "json"],
                obj=plugin_manager,
                catch_exceptions=False,
            )

            assert result.exit_code == 1, result.output
            data = json.loads(result.stdout.strip())
            assert data["started_agents"] == [ready_agent_name]
            assert data["count"] == 1
            assert data["failed_agents"] == [
                {
                    "agent": not_ready_agent_name,
                    "error": f"{READY_MARKER_NAME} did not appear within {NEVER_READY_TIMEOUT_SECONDS}s",
                }
            ]
            assert tmux_session_exists(ready_session_name)
            assert tmux_session_exists(not_ready_session_name)


@pytest.mark.tmux
@pytest.mark.allow_warnings(match=r"^Skipped an unreadable agent record on host")
def test_start_starts_an_agent_beside_another_agent_whose_record_a_crash_left_empty(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
    create_test_agent: Callable[..., str],
    mngr_test_prefix: str,
    local_host: Host,
) -> None:
    """One agent's unreadable data.json must not stop the other agents on its host from starting."""
    create_test_agent("survives-empty-neighbor-41873", "sleep 418731")
    create_test_agent("emptied-by-crash-41874", "sleep 418741")
    (get_state_dir_of_agent_named(local_host, "emptied-by-crash-41874") / "data.json").write_text("")
    stop_result = cli_runner.invoke(
        stop, ["survives-empty-neighbor-41873"], obj=plugin_manager, catch_exceptions=False
    )
    assert stop_result.exit_code == 0, stop_result.output

    result = cli_runner.invoke(
        start,
        ["survives-empty-neighbor-41873", "--format", "json"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout.strip())["started_agents"] == ["survives-empty-neighbor-41873"]
    assert tmux_session_exists(f"{mngr_test_prefix}survives-empty-neighbor-41873")
