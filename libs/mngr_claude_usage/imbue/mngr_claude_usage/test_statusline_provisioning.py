from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.imbue_common.model_update import to_update
from imbue.mngr.cli.testing import create_test_agent
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import PluginMngrError
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr_claude.claude_config import get_managed_settings_path
from imbue.mngr_claude.headless_claude_agent import HeadlessClaude
from imbue.mngr_claude.headless_claude_agent import HeadlessClaudeAgentConfig
from imbue.mngr_claude.plugin import ClaudeAgent
from imbue.mngr_claude.plugin import ClaudeAgentConfig
from imbue.mngr_claude.plugin import ClaudeCoreAgent
from imbue.mngr_claude.testing import build_payload_saving_command
from imbue.mngr_claude.testing import put_fake_claude_on_path
from imbue.mngr_claude.testing import put_fake_claude_reporting_settings_sources_on_path
from imbue.mngr_claude.testing import read_saved_payloads
from imbue.mngr_claude.testing import take_claude_off_path
from imbue.mngr_claude_usage.plugin import _stable_shim_path
from imbue.mngr_claude_usage.plugin import on_after_provisioning

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="bash and jq are required by the statusline shim and the usage writer",
)

_USER_STATUSLINE_OUTPUT = "user-statusline-output-48213"
_RENDER_PAYLOAD = json.dumps({"session_id": "session-48213", "cost": {"total_cost_usd": 1.25}})

_USER_STATUSLINE_COMMAND: Final[str] = "/user-statusline-48213.sh"
_USER_STATUSLINE: Final[dict[str, Any]] = {"type": "command", "command": _USER_STATUSLINE_COMMAND, "padding": 2}

_ISOLATED_CONFIG: Final[ClaudeAgentConfig] = ClaudeAgentConfig(
    check_installation=False, isolate_local_config_dir=True, auto_dismiss_dialogs_at_startup=True
)
_SHARED_CONFIG: Final[ClaudeAgentConfig] = ClaudeAgentConfig(
    check_installation=False, isolate_local_config_dir=False, auto_dismiss_dialogs_at_startup=True
)

_OWN_SETTINGS_FLAG_IN_AGENT_ARGS_OR_CLI_ARGS: Final[pytest.MarkDecorator] = pytest.mark.parametrize(
    ("cli_args", "agent_args"),
    [
        pytest.param((), ("--settings", '{"model": "haiku"}'), id="agent_args"),
        pytest.param(("--settings", '\'{"model": "haiku"}\''), (), id="cli_args"),
    ],
)


def _render_through_shim(shim_path: Path, agent_state_dir: Path) -> subprocess.CompletedProcess[bytes]:
    env = {**os.environ, "MNGR_AGENT_STATE_DIR": str(agent_state_dir)}
    return subprocess.run(
        ["bash", str(shim_path)],
        input=_RENDER_PAYLOAD.encode(),
        capture_output=True,
        env=env,
        check=False,
        timeout=15,
    )


def _user_statusline_command(dump_dir: Path) -> str:
    """A statusLine command that saves its payload into ``dump_dir`` and prints a recognizable line."""
    return f"{build_payload_saving_command(dump_dir)}; printf {_USER_STATUSLINE_OUTPUT}"


def _share_claude_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_dir))


def _provision_and_run_usage_hook(agent: ClaudeCoreAgent, agent_args: tuple[str, ...], mngr_ctx: MngrContext) -> None:
    """Store the command the agent's launch assembles, provision the agent, then run the usage plugin's hook."""
    agent.set_command(agent.assemble_command(agent.host, agent_args, None))
    agent.provision(
        host=agent.host,
        options=CreateAgentOptions(agent_type=agent.agent_type, agent_args=agent_args),
        mngr_ctx=mngr_ctx,
    )
    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=mngr_ctx)


def _provision_agent_and_usage_shim(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    agent_class: type[ClaudeAgent] | type[HeadlessClaude],
    agent_type: AgentTypeName,
    agent_config: ClaudeAgentConfig,
    agent_args: tuple[str, ...],
) -> ClaudeCoreAgent:
    """Create an agent in ``tmp_path / "work"``, provision it, then run the usage plugin's hook."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    agent = create_test_agent(
        local_provider,
        work_dir,
        agent_config=agent_config,
        agent_type=agent_type,
        extra_data=None,
        agent_class=agent_class,
        is_type_registered=False,
    )
    assert isinstance(agent, ClaudeCoreAgent)
    _provision_and_run_usage_hook(agent, agent_args, temp_mngr_ctx)
    return agent


def _provision_claude_agent_and_usage_shim(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    agent_config: ClaudeAgentConfig,
    agent_args: tuple[str, ...],
) -> ClaudeCoreAgent:
    return _provision_agent_and_usage_shim(
        local_provider, temp_mngr_ctx, tmp_path, ClaudeAgent, AgentTypeName("claude"), agent_config, agent_args
    )


def _read_statusline(settings_path: Path) -> dict[str, Any] | None:
    """The ``statusLine`` block of ``settings_path``; None when the file or the block is absent."""
    if not settings_path.exists():
        return None
    return json.loads(settings_path.read_text()).get("statusLine")


def _assert_no_usage_shim_is_installed(agent: ClaudeCoreAgent) -> None:
    agent_state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    assert not _stable_shim_path(agent.host.host_dir).exists()
    assert not (agent_state_dir / "commands" / "user_statusline_cmd").exists()
    assert _read_statusline(get_managed_settings_path(agent_state_dir)) is None
    assert not (agent.work_dir / ".claude" / "settings.local.json").exists()


def test_shared_mode_settings_overrides_statusline_is_wrapped_and_records_usage(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dump_dir = tmp_path / "user_statusline_payloads"
    dump_dir.mkdir()
    overrides_statusline = {"type": "command", "command": _user_statusline_command(dump_dir), "refreshInterval": 30}
    put_fake_claude_reporting_settings_sources_on_path(
        tmp_path, monkeypatch, [{"source": "flagSettings", "settings": {"statusLine": overrides_statusline}}]
    )
    _share_claude_config_dir(tmp_path, monkeypatch)
    agent_config = _SHARED_CONFIG.model_copy_update(
        to_update(_SHARED_CONFIG.field_ref().settings_overrides, {"statusLine": overrides_statusline})
    )
    agent = _provision_claude_agent_and_usage_shim(local_provider, temp_mngr_ctx, tmp_path, agent_config, ())

    agent_state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    shim_path = _stable_shim_path(agent.host.host_dir)
    assert _read_statusline(get_managed_settings_path(agent_state_dir)) == {
        "type": "command",
        "command": str(shim_path),
        "refreshInterval": 30,
    }
    assert not (agent.work_dir / ".claude" / "settings.local.json").exists()

    result = _render_through_shim(shim_path, agent_state_dir)

    assert result.returncode == 0, result.stderr.decode()
    assert result.stdout.decode() == _USER_STATUSLINE_OUTPUT
    assert read_saved_payloads(dump_dir) == [json.loads(_RENDER_PAYLOAD)]
    usage_events = (agent_state_dir / "events" / "claude" / "usage" / "events.jsonl").read_text().splitlines()
    assert len(usage_events) == 1
    assert json.loads(usage_events[0])["cost"] == {"total_cost_usd": 1.25}


def test_shared_mode_home_statusline_keeps_rendering_under_the_shim_beside_mngrs_hooks(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dump_dir = tmp_path / "user_statusline_payloads"
    dump_dir.mkdir()
    home_statusline = {"type": "command", "command": _user_statusline_command(dump_dir)}
    put_fake_claude_reporting_settings_sources_on_path(
        tmp_path, monkeypatch, [{"source": "userSettings", "settings": {"statusLine": home_statusline}}]
    )
    _share_claude_config_dir(tmp_path, monkeypatch)
    agent = _provision_claude_agent_and_usage_shim(local_provider, temp_mngr_ctx, tmp_path, _SHARED_CONFIG, ())

    agent_state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    shim_path = _stable_shim_path(agent.host.host_dir)
    managed_settings = json.loads(get_managed_settings_path(agent_state_dir).read_text())
    assert managed_settings["statusLine"] == {"type": "command", "command": str(shim_path)}
    assert "SessionStart" in managed_settings["hooks"]

    result = _render_through_shim(shim_path, agent_state_dir)

    assert result.returncode == 0, result.stderr.decode()
    assert result.stdout.decode() == _USER_STATUSLINE_OUTPUT
    assert read_saved_payloads(dump_dir) == [json.loads(_RENDER_PAYLOAD)]


def test_isolated_mode_statusline_of_the_main_checkouts_local_settings_is_wrapped_in_the_managed_file(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    put_fake_claude_reporting_settings_sources_on_path(
        tmp_path,
        monkeypatch,
        [
            {"source": "userSettings", "settings": {"model": "haiku"}},
            {"source": "localSettings", "settings": {"statusLine": _USER_STATUSLINE}},
            {"source": "flagSettings", "settings": {}},
        ],
    )
    agent = _provision_claude_agent_and_usage_shim(local_provider, temp_mngr_ctx, tmp_path, _ISOLATED_CONFIG, ())

    agent_state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    assert _read_statusline(get_managed_settings_path(agent_state_dir)) == {
        "type": "command",
        "command": str(_stable_shim_path(agent.host.host_dir)),
        "padding": 2,
    }
    assert (agent_state_dir / "commands" / "user_statusline_cmd").read_text() == _USER_STATUSLINE_COMMAND
    assert not (agent.work_dir / ".claude" / "settings.local.json").exists()


@_OWN_SETTINGS_FLAG_IN_AGENT_ARGS_OR_CLI_ARGS
def test_isolated_mode_with_the_agents_own_settings_flag_puts_the_shim_in_the_work_dirs_local_settings(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cli_args: tuple[str, ...],
    agent_args: tuple[str, ...],
) -> None:
    put_fake_claude_reporting_settings_sources_on_path(
        tmp_path,
        monkeypatch,
        [
            {"source": "userSettings", "settings": {"statusLine": _USER_STATUSLINE}},
            {"source": "flagSettings", "settings": {"model": "haiku"}},
        ],
    )
    agent_config = _ISOLATED_CONFIG.model_copy_update(to_update(_ISOLATED_CONFIG.field_ref().cli_args, cli_args))
    agent = _provision_claude_agent_and_usage_shim(local_provider, temp_mngr_ctx, tmp_path, agent_config, agent_args)

    agent_state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    assert _read_statusline(agent.work_dir / ".claude" / "settings.local.json") == {
        "type": "command",
        "command": str(_stable_shim_path(agent.host.host_dir)),
        "padding": 2,
    }
    assert (agent_state_dir / "commands" / "user_statusline_cmd").read_text() == _USER_STATUSLINE_COMMAND
    assert _read_statusline(get_managed_settings_path(agent_state_dir)) is None


@_OWN_SETTINGS_FLAG_IN_AGENT_ARGS_OR_CLI_ARGS
def test_isolated_mode_with_the_agents_own_settings_flag_installs_nothing_over_a_local_settings_statusline(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_warnings: list[str],
    cli_args: tuple[str, ...],
    agent_args: tuple[str, ...],
) -> None:
    invocation_log = put_fake_claude_reporting_settings_sources_on_path(
        tmp_path,
        monkeypatch,
        [
            {"source": "localSettings", "settings": {"statusLine": _USER_STATUSLINE}},
            {"source": "flagSettings", "settings": {"model": "haiku"}},
        ],
    )
    agent_config = _ISOLATED_CONFIG.model_copy_update(to_update(_ISOLATED_CONFIG.field_ref().cli_args, cli_args))
    agent = _provision_claude_agent_and_usage_shim(local_provider, temp_mngr_ctx, tmp_path, agent_config, agent_args)

    _assert_no_usage_shim_is_installed(agent)
    assert invocation_log.exists()
    expected_warning = f"mngr usage will not record agent {agent.name}: its launch passes its own --settings"
    assert any(expected_warning in message for message in log_warnings), log_warnings


def test_agent_on_a_host_without_claude_gets_no_usage_shim(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_warnings: list[str],
) -> None:
    take_claude_off_path(tmp_path, monkeypatch)
    agent = _provision_claude_agent_and_usage_shim(local_provider, temp_mngr_ctx, tmp_path, _ISOLATED_CONFIG, ())

    _assert_no_usage_shim_is_installed(agent)
    expected_warning = f"mngr usage will not record agent {agent.name}: its host has no claude"
    assert any(expected_warning in message for message in log_warnings), log_warnings


def test_headless_claude_agent_gets_no_usage_shim_and_claude_is_never_run(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation_log = put_fake_claude_reporting_settings_sources_on_path(
        tmp_path, monkeypatch, [{"source": "userSettings", "settings": {"statusLine": _USER_STATUSLINE}}]
    )
    agent = _provision_agent_and_usage_shim(
        local_provider,
        temp_mngr_ctx,
        tmp_path,
        agent_class=HeadlessClaude,
        agent_type=AgentTypeName("headless_claude"),
        agent_config=HeadlessClaudeAgentConfig(check_installation=False),
        agent_args=(),
    )

    _assert_no_usage_shim_is_installed(agent)
    assert not invocation_log.exists()


def test_reprovisioning_without_the_agents_own_settings_flag_puts_the_shim_in_the_managed_settings_file(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    temp_host_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shim_command = str(_stable_shim_path(temp_host_dir))
    put_fake_claude_reporting_settings_sources_on_path(
        tmp_path,
        monkeypatch,
        [
            {"source": "userSettings", "settings": {"statusLine": _USER_STATUSLINE}},
            {"source": "localSettings", "settings": {"statusLine": {"type": "command", "command": shim_command}}},
        ],
    )
    agent = _provision_claude_agent_and_usage_shim(
        local_provider, temp_mngr_ctx, tmp_path, _ISOLATED_CONFIG, ("--settings", '{"model": "haiku"}')
    )
    local_settings_path = agent.work_dir / ".claude" / "settings.local.json"
    assert _read_statusline(local_settings_path) == {"type": "command", "command": shim_command, "padding": 2}

    _provision_and_run_usage_hook(agent, (), temp_mngr_ctx)

    agent_state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    assert _read_statusline(local_settings_path) == {"type": "command", "command": shim_command, "padding": 2}
    assert _read_statusline(get_managed_settings_path(agent_state_dir)) == {
        "type": "command",
        "command": shim_command,
        "padding": 2,
    }


def test_agent_whose_claude_cannot_answer_fails_provisioning_and_names_how_to_turn_the_recorder_off(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    put_fake_claude_on_path(
        tmp_path, monkeypatch, "cat > /dev/null\necho \"error: unknown option '--bare'\" >&2\nexit 1"
    )

    with pytest.raises(PluginMngrError) as exc_info:
        _provision_claude_agent_and_usage_shim(local_provider, temp_mngr_ctx, tmp_path, _ISOLATED_CONFIG, ())

    assert "unknown option '--bare'" in str(exc_info.value)
    assert "mngr plugin disable claude_usage" in str(exc_info.value)
