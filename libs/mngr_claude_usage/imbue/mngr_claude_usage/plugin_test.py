"""Unit tests for mngr_claude_usage.plugin (provisioning helpers + hookimpl filter)."""

from __future__ import annotations

import json
from pathlib import Path

from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.cli.testing import create_test_agent
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.hosts.host import Host
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr_claude_usage.plugin import _find_user_statusline
from imbue.mngr_claude_usage.plugin import _install_statusline_shim
from imbue.mngr_claude_usage.plugin import _provision_statusline_shim
from imbue.mngr_claude_usage.plugin import _stable_shim_path
from imbue.mngr_claude_usage.plugin import on_after_provisioning
from imbue.mngr_claude_usage.testing import isolated_mode_settings_paths


def _shared_mode_settings_paths(managed_path: Path, work_dir: Path, config_dir: Path) -> tuple[Path, ...]:
    """The settings files a shared-mode agent's claude reads, highest precedence first."""
    return (managed_path, *isolated_mode_settings_paths(work_dir, config_dir))


def _write_json(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def test_find_picks_up_statusline_from_settings_json(local_host: Host, tmp_path: Path) -> None:
    paths = isolated_mode_settings_paths(tmp_path, tmp_path / "config")
    _write_json(paths[1], {"statusLine": {"type": "command", "command": "/path/to/user-statusline.sh"}})
    assert _find_user_statusline(local_host, paths) == {"type": "command", "command": "/path/to/user-statusline.sh"}


def test_find_prefers_settings_local_over_settings_json(local_host: Host, tmp_path: Path) -> None:
    """Local tier wins over project tier in Claude Code's precedence stack."""
    paths = isolated_mode_settings_paths(tmp_path, tmp_path / "config")
    _write_json(paths[1], {"statusLine": {"command": "/project.sh"}})
    _write_json(paths[0], {"statusLine": {"command": "/local.sh"}})
    assert _find_user_statusline(local_host, paths) == {"command": "/local.sh"}


def test_find_prefers_managed_settings_over_project_settings(local_host: Host, tmp_path: Path) -> None:
    """In shared mode the managed --settings file (where settings_overrides land) outranks the project tiers."""
    paths = _shared_mode_settings_paths(tmp_path / "managed.json", tmp_path / "work", tmp_path / "config")
    _write_json(paths[0], {"statusLine": {"command": "/override.sh"}})
    _write_json(paths[1], {"statusLine": {"command": "/local.sh"}})
    assert _find_user_statusline(local_host, paths) == {"command": "/override.sh"}


def test_find_falls_back_to_user_settings(local_host: Host, tmp_path: Path) -> None:
    """A statusLine in the user settings (lowest tier) is what claude renders when no project tier sets one."""
    paths = isolated_mode_settings_paths(tmp_path / "work", tmp_path / "config")
    _write_json(paths[2], {"statusLine": {"command": "/home-statusline.sh"}})
    assert _find_user_statusline(local_host, paths) == {"command": "/home-statusline.sh"}


def test_find_skips_stable_shim_path(local_host: Host, tmp_path: Path) -> None:
    """A file still holding this host's shim from an earlier provision is skipped, so the shim never wraps itself."""
    paths = isolated_mode_settings_paths(tmp_path, tmp_path / "config")
    own_shim = str(_stable_shim_path(local_host.host_dir))
    _write_json(paths[0], {"statusLine": {"command": own_shim}})
    _write_json(paths[1], {"statusLine": {"command": "/user-statusline.sh"}})
    assert _find_user_statusline(local_host, paths) == {"command": "/user-statusline.sh"}


def test_find_returns_none_when_no_settings(local_host: Host, tmp_path: Path) -> None:
    assert _find_user_statusline(local_host, isolated_mode_settings_paths(tmp_path, tmp_path / "config")) is None


def test_find_tolerates_malformed_json(local_host: Host, tmp_path: Path) -> None:
    paths = isolated_mode_settings_paths(tmp_path, tmp_path / "config")
    paths[1].parent.mkdir(parents=True)
    paths[1].write_text("{not valid json")
    assert _find_user_statusline(local_host, paths) is None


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


def test_provision_installs_shim_at_host_stable_path(local_host: Host, tmp_path: Path) -> None:
    """The shim and writer scripts land under ``<host_dir>/commands/``, not under
    the per-agent state dir. settings.local.json's statusLine.command points at
    the host-stable path."""
    state_dir = local_host.host_dir / "agents" / "agent-stable-path"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _provision_statusline_shim(local_host, state_dir, isolated_mode_settings_paths(work_dir, tmp_path / "config"))

    host_commands = local_host.host_dir / "commands"
    assert (host_commands / "claude_statusline.sh").is_file()
    assert (host_commands / "claude_usage_writer.sh").is_file()
    assert (host_commands / "claude_statusline.sh").stat().st_mode & 0o111
    assert (host_commands / "claude_usage_writer.sh").stat().st_mode & 0o111

    settings = json.loads((work_dir / ".claude" / "settings.local.json").read_text())
    assert settings["statusLine"]["command"] == str(host_commands / "claude_statusline.sh")


def test_provision_creates_empty_sidecar_in_state_dir_when_no_user_command(local_host: Host, tmp_path: Path) -> None:
    """The runtime sidecar (``user_statusline_cmd``) lives under the per-agent
    state_dir so the shim can dereference it via ``$MNGR_AGENT_STATE_DIR``."""
    state_dir = local_host.host_dir / "agents" / "agent-empty-sidecar"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _provision_statusline_shim(local_host, state_dir, isolated_mode_settings_paths(work_dir, tmp_path / "config"))
    sidecar = state_dir / "commands" / "user_statusline_cmd"
    assert sidecar.is_file()
    assert sidecar.read_text() == ""


def test_provision_captures_existing_user_statusline(local_host: Host, tmp_path: Path) -> None:
    state_dir = local_host.host_dir / "agents" / "agent-capture-user"
    work_dir = tmp_path / "work"
    paths = isolated_mode_settings_paths(work_dir, tmp_path / "config")
    _write_json(paths[1], {"statusLine": {"command": "/path/to/user-statusline.sh"}})
    _provision_statusline_shim(local_host, state_dir, paths)
    sidecar = state_dir / "commands" / "user_statusline_cmd"
    assert sidecar.read_text() == "/path/to/user-statusline.sh"
    project_settings = json.loads(paths[1].read_text())
    assert project_settings["statusLine"]["command"] == "/path/to/user-statusline.sh"


def test_provision_wraps_user_settings_statusline_in_isolated_mode(local_host: Host, tmp_path: Path) -> None:
    state_dir = local_host.host_dir / "agents" / "agent-user-tier"
    paths = isolated_mode_settings_paths(tmp_path / "work", tmp_path / "config")
    _write_json(paths[2], {"statusLine": {"type": "command", "command": "/home-statusline.sh"}})
    _provision_statusline_shim(local_host, state_dir, paths)
    assert (state_dir / "commands" / "user_statusline_cmd").read_text() == "/home-statusline.sh"
    local_settings = json.loads(paths[0].read_text())
    assert local_settings["statusLine"]["command"] == str(_stable_shim_path(local_host.host_dir))


def test_provision_wraps_managed_statusline_in_shared_mode(local_host: Host, tmp_path: Path) -> None:
    """A statusLine from settings_overrides lands in the managed --settings file."""
    state_dir = local_host.host_dir / "agents" / "agent-shared-mode"
    paths = _shared_mode_settings_paths(tmp_path / "managed.json", tmp_path / "work", tmp_path / "config")
    _write_json(paths[0], {"hooks": {"Stop": []}, "statusLine": {"type": "command", "command": "/override.sh"}})
    _provision_statusline_shim(local_host, state_dir, paths)

    assert (state_dir / "commands" / "user_statusline_cmd").read_text() == "/override.sh"
    managed_settings = json.loads(paths[0].read_text())
    assert managed_settings["statusLine"]["command"] == str(_stable_shim_path(local_host.host_dir))
    assert managed_settings["hooks"] == {"Stop": []}
    assert not paths[1].exists()


def test_provision_is_idempotent_on_reprovision(local_host: Host, tmp_path: Path) -> None:
    """Re-running must not capture our own shim as the user command, and must
    preserve the originally captured user command across runs.
    """
    state_dir = local_host.host_dir / "agents" / "agent-test1"
    paths = isolated_mode_settings_paths(tmp_path / "work", tmp_path / "config")
    _write_json(paths[1], {"statusLine": {"command": "/user-statusline.sh"}})
    _provision_statusline_shim(local_host, state_dir, paths)
    _provision_statusline_shim(local_host, state_dir, paths)
    assert (state_dir / "commands" / "user_statusline_cmd").read_text() == "/user-statusline.sh"


def test_provision_does_not_chain_prior_agents_shim(local_host: Host, tmp_path: Path) -> None:
    """Re-provisioning in the same ``work_dir`` but with a *different* state_dir
    (a fresh agent, as ``mngr robinhood`` does on every invocation) must
    not pull the host-stable shim path into the new sidecar -- otherwise the
    shim would invoke itself when chaining and infinite-loop. The provisioner's
    own write_path of settings.local.json IS the stable shim, so capture from
    settings.local.json must skip it on the second run.
    """
    paths = isolated_mode_settings_paths(tmp_path / "work", tmp_path / "config")
    prior_state_dir = local_host.host_dir / "agents" / "agent-prev"
    _provision_statusline_shim(local_host, prior_state_dir, paths)

    new_state_dir = local_host.host_dir / "agents" / "agent-new"
    _provision_statusline_shim(local_host, new_state_dir, paths)

    sidecar = new_state_dir / "commands" / "user_statusline_cmd"
    assert sidecar.read_text() == ""


def test_reprovision_keeps_wrapping_the_settings_local_statusline_over_a_lower_tier(
    local_host: Host, tmp_path: Path
) -> None:
    state_dir = local_host.host_dir / "agents" / "agent-test2"
    paths = isolated_mode_settings_paths(tmp_path / "work", tmp_path / "config")
    _write_json(paths[0], {"statusLine": {"command": "/user-statusline.sh"}})
    _write_json(paths[1], {"statusLine": {"command": "/project-statusline.sh"}})
    _provision_statusline_shim(local_host, state_dir, paths)
    _provision_statusline_shim(local_host, state_dir, paths)
    assert (state_dir / "commands" / "user_statusline_cmd").read_text() == "/user-statusline.sh"


def test_reprovision_keeps_the_keys_of_a_statusline_wrapped_in_place(local_host: Host, tmp_path: Path) -> None:
    state_dir = local_host.host_dir / "agents" / "agent-wrapped-in-place"
    paths = isolated_mode_settings_paths(tmp_path / "work", tmp_path / "config")
    _write_json(paths[0], {"statusLine": {"type": "command", "command": "/user-statusline.sh", "padding": 2}})
    _provision_statusline_shim(local_host, state_dir, paths)
    _provision_statusline_shim(local_host, state_dir, paths)
    shim_command = str(_stable_shim_path(local_host.host_dir))
    assert json.loads(paths[0].read_text())["statusLine"] == {"type": "command", "command": shim_command, "padding": 2}


def test_reprovision_drops_a_key_removed_from_the_wrapped_statusline(local_host: Host, tmp_path: Path) -> None:
    state_dir = local_host.host_dir / "agents" / "agent-removed-key"
    paths = isolated_mode_settings_paths(tmp_path / "work", tmp_path / "config")
    _write_json(paths[2], {"statusLine": {"type": "command", "command": "/home-statusline.sh", "refreshInterval": 30}})
    _provision_statusline_shim(local_host, state_dir, paths)
    _write_json(paths[2], {"statusLine": {"type": "command", "command": "/home-statusline.sh"}})
    _provision_statusline_shim(local_host, state_dir, paths)
    shim_command = str(_stable_shim_path(local_host.host_dir))
    assert json.loads(paths[0].read_text())["statusLine"] == {"type": "command", "command": shim_command}


def test_reprovision_stops_wrapping_a_statusline_removed_from_settings_overrides(
    local_host: Host, tmp_path: Path
) -> None:
    """mngr_claude rewrites the managed file on each provision."""
    state_dir = local_host.host_dir / "agents" / "agent-removed-override"
    paths = _shared_mode_settings_paths(tmp_path / "managed.json", tmp_path / "work", tmp_path / "config")
    _write_json(paths[0], {"statusLine": {"type": "command", "command": "/override.sh"}})
    _provision_statusline_shim(local_host, state_dir, paths)
    _write_json(paths[0], {})
    _provision_statusline_shim(local_host, state_dir, paths)
    assert (state_dir / "commands" / "user_statusline_cmd").read_text() == ""


def test_reprovision_stops_wrapping_a_statusline_removed_from_user_settings(local_host: Host, tmp_path: Path) -> None:
    state_dir = local_host.host_dir / "agents" / "agent-removed-user-statusline"
    paths = isolated_mode_settings_paths(tmp_path / "work", tmp_path / "config")
    _write_json(paths[2], {"statusLine": {"type": "command", "command": "/home-statusline.sh"}})
    _provision_statusline_shim(local_host, state_dir, paths)
    _write_json(paths[2], {})
    _provision_statusline_shim(local_host, state_dir, paths)
    assert (state_dir / "commands" / "user_statusline_cmd").read_text() == ""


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
