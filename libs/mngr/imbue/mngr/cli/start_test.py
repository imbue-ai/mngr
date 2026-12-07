"""Unit tests for the start CLI command."""

import json
from pathlib import Path

import pluggy
import pytest
from click.testing import CliRunner

from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.agents.default_plugins.command_agent import CommandAgent
from imbue.mngr.api.testing import MarkerReadyCommandAgent
from imbue.mngr.api.testing import READY_MARKER_NAME
from imbue.mngr.api.testing import UpgradableCommandAgent
from imbue.mngr.cli.start import AgentNotReady
from imbue.mngr.cli.start import StartCliOptions
from imbue.mngr.cli.start import _output_result
from imbue.mngr.cli.start import _wait_for_ready
from imbue.mngr.cli.start import start
from imbue.mngr.cli.testing import create_test_agent
from imbue.mngr.cli.testing import create_test_agent_state
from imbue.mngr.config.data_types import AgentTypeConfig
from imbue.mngr.config.data_types import OutputOptions
from imbue.mngr.errors import SendMessageError
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.hosts.host import Host
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import OutputFormat
from imbue.mngr.providers.local.instance import LocalProviderInstance


def test_start_cli_options_fields() -> None:
    """Test StartCliOptions has required fields."""
    opts = StartCliOptions(
        agents=("agent1", "agent2"),
        agent_list=(AgentAddress(agent=AgentName("agent3")),),
        connect=False,
        connect_command=None,
        restart=False,
        no_resume=False,
        resume_message=None,
        dry_run=False,
        host=(),
        output_format="human",
        quiet=False,
        verbose=0,
        log_file=None,
        log_commands=None,
        plugin=(),
        disable_plugin=(),
    )
    assert opts.agents == ("agent1", "agent2")
    assert opts.agent_list == (AgentAddress(agent=AgentName("agent3")),)
    assert opts.connect is False
    assert opts.restart is False


def test_start_requires_agent(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that start requires at least one agent."""
    result = cli_runner.invoke(
        start,
        [],
        obj=plugin_manager,
        catch_exceptions=True,
    )

    assert result.exit_code != 0
    assert "Must specify at least one agent" in result.output


def test_start_connect_with_multiple_agents(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that --connect with multiple agents fails."""
    result = cli_runner.invoke(
        start,
        ["agent1", "agent2", "--connect"],
        obj=plugin_manager,
        catch_exceptions=True,
    )

    assert result.exit_code != 0
    assert "--connect can only be used with a single agent" in result.output


def test_start_resume_message_with_no_resume_rejected(
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """Test that --resume-message combined with --no-resume fails."""
    result = cli_runner.invoke(
        start,
        ["agent1", "--resume-message", "continue please", "--no-resume"],
        obj=plugin_manager,
        catch_exceptions=True,
    )

    assert result.exit_code != 0
    assert "--resume-message cannot be combined with --no-resume" in result.output


def test_output_result_human_with_agents(capsys: pytest.CaptureFixture[str]) -> None:
    """Test _output_result in HUMAN format with started agents."""
    output_opts = OutputOptions(output_format=OutputFormat.HUMAN)
    _output_result(["agent-1", "agent-2"], output_opts, not_ready_agents=())
    captured = capsys.readouterr()
    assert "Successfully started 2 agent(s)" in captured.out


def test_output_result_human_with_restarted_agents(capsys: pytest.CaptureFixture[str]) -> None:
    """Test _output_result in HUMAN format with restarted agents uses 'restarted' verb."""
    output_opts = OutputOptions(output_format=OutputFormat.HUMAN)
    _output_result(["agent-1"], output_opts, not_ready_agents=(), is_restart=True)
    captured = capsys.readouterr()
    assert "Successfully restarted 1 agent(s)" in captured.out


def test_output_result_json_format(capsys: pytest.CaptureFixture[str]) -> None:
    """Test _output_result in JSON format, including that a booted host is reported."""
    output_opts = OutputOptions(output_format=OutputFormat.JSON)
    _output_result(["agent-x"], output_opts, not_ready_agents=(), was_host_started=True)
    captured = capsys.readouterr()
    data = json.loads(captured.out.strip())
    assert data["started_agents"] == ["agent-x"]
    assert data["count"] == 1
    assert data["was_host_started"] is True


def test_output_result_json_format_lists_each_agent_that_is_not_ready(capsys: pytest.CaptureFixture[str]) -> None:
    output_opts = OutputOptions(output_format=OutputFormat.JSON)
    _output_result(
        ["ready-agent"],
        output_opts,
        not_ready_agents=[AgentNotReady(agent_name=AgentName("stuck-agent"), reason="no readiness marker in 10s")],
    )
    data = json.loads(capsys.readouterr().out.strip())
    assert data["started_agents"] == ["ready-agent"]
    assert data["count"] == 1
    assert data["failed_agents"] == [{"agent": "stuck-agent", "error": "no readiness marker in 10s"}]


def test_output_result_jsonl_format(capsys: pytest.CaptureFixture[str]) -> None:
    """Test _output_result in JSONL format, including the no-host-booted reading.

    A caller that dispatched a start to revive an unresponsive machine acts on
    the false arm, so the field has to reach both structured formats -- its
    absence reads as "no answer" rather than "nothing booted".
    """
    output_opts = OutputOptions(output_format=OutputFormat.JSONL)
    _output_result(["agent-a", "agent-b"], output_opts, not_ready_agents=())
    captured = capsys.readouterr()
    data = json.loads(captured.out.strip())
    assert data["event"] == "start_result"
    assert data["count"] == 2
    assert data["failed_agents"] == []
    assert data["was_host_started"] is False


def test_output_result_format_template(capsys: pytest.CaptureFixture[str]) -> None:
    """Test _output_result with format template."""
    output_opts = OutputOptions(output_format=OutputFormat.HUMAN, format_template="{name}")
    _output_result(["my-agent"], output_opts, not_ready_agents=())
    captured = capsys.readouterr()
    assert "my-agent" in captured.out


def test_start_dry_run_reports_plan_without_touching_host(
    local_host: Host,
    temp_work_dir: Path,
    cli_runner: CliRunner,
    plugin_manager: pluggy.PluginManager,
) -> None:
    """--dry-run prints which agents would be started and returns without starting them.

    The agent exists only as persisted state (no live tmux session), so if the
    dry-run actually tried to start it the call would fail. Reaching the
    "Would be started" output proves the dry-run short-circuits before any host op.
    """
    create_test_agent_state(local_host, temp_work_dir, "dry-run-agent")

    result = cli_runner.invoke(
        start,
        ["dry-run-agent", "--dry-run"],
        obj=plugin_manager,
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert "Would be started" in result.output
    assert "dry-run-agent" in result.output


class _NoUpgradeSupportAgent(BaseAgent[AgentTypeConfig]):
    """An agent of a type with no upgrade support, and so no readiness signal."""


class _DialogBlockedCommandAgent(UpgradableCommandAgent):
    """An upgradable command agent that a dialog holds whenever it starts."""

    def wait_for_ready_after_restart(self, timeout: float) -> None:
        raise SendMessageError(str(self.name), "a dialog holds the terminal")


@pytest.mark.parametrize(
    ("agent_class", "expected_reason"),
    [
        (_NoUpgradeSupportAgent, None),
        (CommandAgent, None),
        (MarkerReadyCommandAgent, f"{READY_MARKER_NAME} did not appear within 0.2s"),
        (_DialogBlockedCommandAgent, "a dialog holds the terminal"),
    ],
)
def test_wait_for_ready_gives_none_for_a_type_with_no_readiness_signal_and_otherwise_the_harness_reason(
    agent_class: type[BaseAgent[AgentTypeConfig]],
    expected_reason: str | None,
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=None,
        agent_type=None,
        extra_data={"ready_timeout_seconds": 0.2},
        agent_class=agent_class,
    )

    assert _wait_for_ready(agent) == expected_reason


def test_wait_for_ready_returns_once_the_readiness_marker_is_there(
    local_provider: LocalProviderInstance,
    temp_work_dir: Path,
) -> None:
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=None,
        agent_type=None,
        extra_data=None,
        agent_class=MarkerReadyCommandAgent,
    )
    (get_agent_state_dir_path(local_provider.host_dir, agent.id) / READY_MARKER_NAME).touch()

    assert _wait_for_ready(agent) is None
