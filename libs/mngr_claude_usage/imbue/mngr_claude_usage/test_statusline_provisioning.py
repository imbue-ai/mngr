from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from imbue.mngr.cli.testing import create_test_agent
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.interfaces.host import CreateAgentOptions
from imbue.mngr.primitives import AgentTypeName
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr_claude.claude_config import get_managed_settings_path
from imbue.mngr_claude.plugin import ClaudeAgent
from imbue.mngr_claude.plugin import ClaudeAgentConfig
from imbue.mngr_claude.testing import build_payload_saving_command
from imbue.mngr_claude.testing import read_saved_payloads
from imbue.mngr_claude_usage.plugin import _stable_shim_path
from imbue.mngr_claude_usage.plugin import on_after_provisioning

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="bash and jq are required by the statusline shim and the usage writer",
)

_USER_STATUSLINE_OUTPUT = "user-statusline-output-48213"
_RENDER_PAYLOAD = json.dumps({"session_id": "session-48213", "cost": {"total_cost_usd": 1.25}})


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


def _provision_shared_mode_claude_agent(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings_overrides: Mapping[str, Any],
) -> ClaudeAgent:
    """Provision a shared-mode claude agent whose shared config dir is ``tmp_path / "shared"``, then run
    the usage plugin's ``on_after_provisioning`` on it."""
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_dir))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    agent = create_test_agent(
        local_provider,
        work_dir,
        agent_config=ClaudeAgentConfig(
            check_installation=False,
            isolate_local_config_dir=False,
            auto_dismiss_dialogs_at_startup=True,
            settings_overrides=dict(settings_overrides),
        ),
        agent_type=AgentTypeName("claude"),
        extra_data=None,
        agent_class=ClaudeAgent,
        is_type_registered=False,
    )
    assert isinstance(agent, ClaudeAgent)
    agent.provision(
        host=agent.host, options=CreateAgentOptions(agent_type=AgentTypeName("claude")), mngr_ctx=temp_mngr_ctx
    )
    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)
    return agent


def test_shared_mode_settings_overrides_statusline_is_wrapped_and_records_usage(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A statusLine from settings_overrides lands in the managed --settings file."""
    dump_dir = tmp_path / "user_statusline_payloads"
    dump_dir.mkdir()
    agent = _provision_shared_mode_claude_agent(
        local_provider,
        temp_mngr_ctx,
        tmp_path,
        monkeypatch,
        settings_overrides={
            "statusLine": {
                "type": "command",
                "command": _user_statusline_command(dump_dir),
                "refreshInterval": 30,
            }
        },
    )

    agent_state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    shim_path = _stable_shim_path(agent.host.host_dir)
    managed_statusline = json.loads(get_managed_settings_path(agent_state_dir).read_text())["statusLine"]
    assert managed_statusline == {"type": "command", "command": str(shim_path), "refreshInterval": 30}
    assert not (agent.work_dir / ".claude" / "settings.local.json").exists()

    result = _render_through_shim(shim_path, agent_state_dir)

    assert result.returncode == 0, result.stderr.decode()
    assert result.stdout.decode() == _USER_STATUSLINE_OUTPUT
    assert read_saved_payloads(dump_dir) == [json.loads(_RENDER_PAYLOAD)]
    usage_events = (agent_state_dir / "events" / "claude" / "usage" / "events.jsonl").read_text().splitlines()
    assert len(usage_events) == 1
    assert json.loads(usage_events[0])["cost"] == {"total_cost_usd": 1.25}


def test_shared_mode_home_statusline_keeps_rendering_under_the_shim(
    local_provider: LocalProviderInstance,
    temp_mngr_ctx: MngrContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dump_dir = tmp_path / "user_statusline_payloads"
    dump_dir.mkdir()
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    (shared_dir / "settings.json").write_text(
        json.dumps({"statusLine": {"type": "command", "command": _user_statusline_command(dump_dir)}})
    )
    agent = _provision_shared_mode_claude_agent(
        local_provider, temp_mngr_ctx, tmp_path, monkeypatch, settings_overrides={}
    )

    agent_state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    result = _render_through_shim(_stable_shim_path(agent.host.host_dir), agent_state_dir)

    assert result.returncode == 0, result.stderr.decode()
    assert result.stdout.decode() == _USER_STATUSLINE_OUTPUT
    assert read_saved_payloads(dump_dir) == [json.loads(_RENDER_PAYLOAD)]
