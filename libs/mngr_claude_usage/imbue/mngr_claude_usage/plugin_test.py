"""Unit tests for mngr_claude_usage.plugin (provisioning helpers + hookimpl filter)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.cli.testing import create_test_agent
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.hosts.host import Host
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr_claude.claude_config import ClaudeSettingsSource
from imbue.mngr_claude_usage.plugin import _find_user_statusline
from imbue.mngr_claude_usage.plugin import _install_statusline_shim
from imbue.mngr_claude_usage.plugin import _is_local_statusline_set
from imbue.mngr_claude_usage.plugin import _provision_statusline_shim
from imbue.mngr_claude_usage.plugin import _stable_shim_path
from imbue.mngr_claude_usage.plugin import on_after_provisioning

_HOST_DIR: Final[Path] = Path("/mngr-host-dir")
_SHIM_STATUSLINE: Final[dict[str, Any]] = {
    "type": "command",
    "command": str(_stable_shim_path(_HOST_DIR)),
    "refreshInterval": 30,
}


def _source(name: str, statusline: Any) -> ClaudeSettingsSource:
    return ClaudeSettingsSource(source=name, settings={"statusLine": statusline})


def _write_json(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def test_find_user_statusline_merges_the_other_keys_of_lower_sources_under_the_highest_sources_command() -> None:
    sources = (
        _source("userSettings", {"type": "command", "command": "/home.sh", "padding": 2, "refreshInterval": 10}),
        _source("projectSettings", {"command": "/project-statusline.sh", "refreshInterval": 30}),
        ClaudeSettingsSource(source="localSettings", settings={"model": "haiku"}),
    )
    assert _find_user_statusline(sources, _HOST_DIR) == {
        "type": "command",
        "command": "/project-statusline.sh",
        "padding": 2,
        "refreshInterval": 30,
    }


def test_find_user_statusline_leaves_out_every_key_of_a_block_running_this_hosts_shim() -> None:
    sources = (
        _source("userSettings", {"command": "/home-statusline.sh", "padding": 2}),
        _source("flagSettings", _SHIM_STATUSLINE),
    )
    assert _find_user_statusline(sources, _HOST_DIR) == {"command": "/home-statusline.sh", "padding": 2}


def test_find_user_statusline_ignores_a_statusline_that_is_not_an_object() -> None:
    sources = (
        _source("userSettings", {"command": "/home-statusline.sh"}),
        _source("projectSettings", "/project-statusline.sh"),
    )
    assert _find_user_statusline(sources, _HOST_DIR) == {"command": "/home-statusline.sh"}


@pytest.mark.parametrize(
    "sources",
    [
        pytest.param((), id="no_sources"),
        pytest.param((ClaudeSettingsSource(source="userSettings", settings={"model": "haiku"}),), id="no_statusline"),
        pytest.param((_source("userSettings", {"type": "command", "padding": 2}),), id="statusline_without_command"),
        pytest.param((_source("userSettings", {"type": "command", "command": "  "}),), id="blank_command"),
        pytest.param((_source("userSettings", {"padding": 2}), _source("flagSettings", _SHIM_STATUSLINE)), id="shim"),
    ],
)
def test_find_user_statusline_is_none_when_no_source_has_a_command_of_the_users(
    sources: Sequence[ClaudeSettingsSource],
) -> None:
    assert _find_user_statusline(sources, _HOST_DIR) is None


def test_is_local_statusline_set_when_the_local_settings_source_has_a_statusline_command() -> None:
    sources = (
        _source("userSettings", {"command": "/home-statusline.sh"}),
        _source("localSettings", {"type": "command", "command": "/local-statusline.sh"}),
        ClaudeSettingsSource(source="flagSettings", settings={}),
    )
    assert _is_local_statusline_set(sources, _HOST_DIR)


@pytest.mark.parametrize(
    "sources",
    [
        pytest.param((), id="no_sources"),
        pytest.param((_source("localSettings", _SHIM_STATUSLINE),), id="local_statusline_is_the_shim"),
        pytest.param((_source("localSettings", {"padding": 2}),), id="local_statusline_without_command"),
        pytest.param(
            (ClaudeSettingsSource(source="localSettings", settings={"model": "haiku"}),), id="local_without_statusline"
        ),
        pytest.param(
            (
                _source("userSettings", {"command": "/home-statusline.sh"}),
                _source("projectSettings", {"command": "/project-statusline.sh"}),
                _source("flagSettings", {"command": "/flag-statusline.sh"}),
            ),
            id="statusline_only_in_other_sources",
        ),
    ],
)
def test_is_local_statusline_set_is_false_without_a_command_of_the_users_in_the_local_settings_source(
    sources: Sequence[ClaudeSettingsSource],
) -> None:
    assert not _is_local_statusline_set(sources, _HOST_DIR)


def test_install_creates_settings_file_when_absent(local_host: Host, tmp_path: Path) -> None:
    settings_path = tmp_path / ".claude" / "settings.local.json"
    _install_statusline_shim(local_host, settings_path, "/path/to/shim.sh", None)
    settings = json.loads(settings_path.read_text())
    assert settings == {"statusLine": {"type": "command", "command": "/path/to/shim.sh"}}


def test_install_merges_into_existing_settings(local_host: Host, tmp_path: Path) -> None:
    """Existing keys (hooks, MCP servers, etc.) must be preserved."""
    settings_path = tmp_path / ".claude" / "settings.local.json"
    _write_json(settings_path, {"hooks": {"SessionStart": "..."}})
    _install_statusline_shim(local_host, settings_path, "/shim.sh", None)
    settings = json.loads(settings_path.read_text())
    assert settings["hooks"] == {"SessionStart": "..."}
    assert settings["statusLine"]["command"] == "/shim.sh"


def test_install_overwrites_previous_statusline_command(local_host: Host, tmp_path: Path) -> None:
    settings_path = tmp_path / ".claude" / "settings.local.json"
    _write_json(settings_path, {"statusLine": {"command": "/old.sh"}})
    _install_statusline_shim(local_host, settings_path, "/new.sh", None)
    settings = json.loads(settings_path.read_text())
    assert settings["statusLine"]["command"] == "/new.sh"


def test_install_takes_the_other_statusline_keys_from_the_wrapped_block(local_host: Host, tmp_path: Path) -> None:
    """Wrapping replaces only the command; the wrapped block's other keys replace the file's own."""
    settings_path = tmp_path / ".claude" / "settings.local.json"
    _write_json(settings_path, {"statusLine": {"type": "command", "command": "/shim.sh", "refreshInterval": 30}})
    _install_statusline_shim(
        local_host, settings_path, "/shim.sh", {"type": "command", "command": "/user.sh", "padding": 2}
    )
    settings = json.loads(settings_path.read_text())
    assert settings["statusLine"] == {"type": "command", "command": "/shim.sh", "padding": 2}


def test_provision_installs_the_shim_and_the_writer_at_the_host_stable_path(local_host: Host, tmp_path: Path) -> None:
    state_dir = local_host.host_dir / "agents" / "agent-stable-path"
    settings_path = tmp_path / "settings.json"
    _provision_statusline_shim(local_host, state_dir, settings_path, None)

    host_commands = local_host.host_dir / "commands"
    assert (host_commands / "claude_statusline.sh").is_file()
    assert (host_commands / "claude_usage_writer.sh").is_file()
    assert (host_commands / "claude_statusline.sh").stat().st_mode & 0o111
    assert (host_commands / "claude_usage_writer.sh").stat().st_mode & 0o111
    assert json.loads(settings_path.read_text())["statusLine"]["command"] == str(
        host_commands / "claude_statusline.sh"
    )


def test_provision_writes_an_empty_sidecar_when_no_statusline_is_wrapped(local_host: Host, tmp_path: Path) -> None:
    state_dir = local_host.host_dir / "agents" / "agent-empty-sidecar"
    settings_path = tmp_path / "settings.json"
    _provision_statusline_shim(local_host, state_dir, settings_path, None)

    assert (state_dir / "commands" / "user_statusline_cmd").read_text() == ""
    shim_command = str(_stable_shim_path(local_host.host_dir))
    assert json.loads(settings_path.read_text()) == {"statusLine": {"type": "command", "command": shim_command}}


def test_provision_records_the_wrapped_command_and_keeps_its_other_keys_and_the_files_other_settings(
    local_host: Host, tmp_path: Path
) -> None:
    state_dir = local_host.host_dir / "agents" / "agent-wrapped"
    settings_path = tmp_path / "settings.json"
    _write_json(
        settings_path,
        {"hooks": {"Stop": []}, "statusLine": {"type": "command", "command": "/old.sh", "refreshInterval": 30}},
    )
    _provision_statusline_shim(
        local_host, state_dir, settings_path, {"type": "command", "command": "/user-statusline.sh", "padding": 2}
    )

    assert (state_dir / "commands" / "user_statusline_cmd").read_text() == "/user-statusline.sh"
    shim_command = str(_stable_shim_path(local_host.host_dir))
    assert json.loads(settings_path.read_text()) == {
        "hooks": {"Stop": []},
        "statusLine": {"type": "command", "command": shim_command, "padding": 2},
    }


def test_reprovision_without_a_wrapped_statusline_clears_the_sidecar_and_drops_the_wrapped_keys(
    local_host: Host, tmp_path: Path
) -> None:
    state_dir = local_host.host_dir / "agents" / "agent-unwrapped"
    settings_path = tmp_path / "settings.json"
    _provision_statusline_shim(
        local_host, state_dir, settings_path, {"type": "command", "command": "/user-statusline.sh", "padding": 2}
    )
    _provision_statusline_shim(local_host, state_dir, settings_path, None)

    assert (state_dir / "commands" / "user_statusline_cmd").read_text() == ""
    shim_command = str(_stable_shim_path(local_host.host_dir))
    assert json.loads(settings_path.read_text()) == {"statusLine": {"type": "command", "command": shim_command}}


def test_hookimpl_skips_non_claude_agent(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    agent = create_test_agent(
        local_provider,
        work_dir,
        agent_config=None,
        agent_type=None,
        extra_data=None,
        agent_class=BaseAgent,
    )

    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)

    assert not (agent.host.host_dir / "commands").exists()
    assert not (work_dir / ".claude" / "settings.local.json").exists()
