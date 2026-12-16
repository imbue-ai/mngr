"""Unit tests for mngr_codex_usage.plugin (writer install + hookimpl filter)."""

from __future__ import annotations

import json
import os
import shlex
import stat
from pathlib import Path
from typing import Any

import pluggy
import pytest

from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.api.preservation import get_local_preserved_agent_dir
from imbue.mngr.cli.testing import create_test_agent
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.hosts.host import get_agent_state_dir_path
from imbue.mngr.interfaces.data_types import HarnessFileSpec
from imbue.mngr.primitives import AgentId
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr_codex.codex_config import RAW_TRANSCRIPT_SCRIPT_NAME
from imbue.mngr_codex.plugin import CodexAgent
from imbue.mngr_codex.plugin import CodexAgentConfig
from imbue.mngr_codex_usage.plugin import _USAGE_EMIT_SCRIPT
from imbue.mngr_codex_usage.plugin import _USAGE_WRITER_SCRIPT
from imbue.mngr_codex_usage.plugin import get_files_for_upgrade
from imbue.mngr_codex_usage.plugin import on_after_provisioning
from imbue.mngr_codex_usage.plugin import usage_final_pass_scripts
from imbue.mngr_usage.plugin import on_before_agent_destroy


def _commands_dir(host_dir: Path, agent_id: AgentId) -> Path:
    return get_agent_state_dir_path(host_dir, agent_id) / "commands"


def _writer_path(host_dir: Path, agent_id: AgentId) -> Path:
    return _commands_dir(host_dir, agent_id) / _USAGE_WRITER_SCRIPT


def test_installs_executable_writer_for_codex_agent(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    agent = create_test_agent(
        local_provider,
        work_dir,
        agent_config=CodexAgentConfig(),
        agent_type=None,
        extra_data=None,
        agent_class=CodexAgent,
    )
    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)
    writer = _writer_path(agent.host.host_dir, agent.id)
    assert writer.is_file()
    assert os.access(writer, os.X_OK), "writer script must be executable for the supervisor's -x check"
    assert "codex/usage" in writer.read_text()
    # The writer invokes the emitter via python3 <dir>/codex_usage_emit.py, so it
    # must be installed alongside the writer in the same commands/ dir.
    emitter = _commands_dir(agent.host.host_dir, agent.id) / _USAGE_EMIT_SCRIPT
    assert emitter.is_file()
    assert _USAGE_EMIT_SCRIPT in writer.read_text()


def test_skips_non_codex_agent(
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
    assert not _writer_path(agent.host.host_dir, agent.id).exists()


def _create_agent(
    local_provider: LocalProviderInstance, tmp_path: Path, agent_class: type[BaseAgent[Any]], agent_config: Any
) -> BaseAgent[Any]:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    return create_test_agent(
        local_provider, work_dir, agent_config=agent_config, agent_type=None, extra_data=None, agent_class=agent_class
    )


def test_upgrade_gives_a_codex_agent_exactly_the_files_provisioning_writes(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_agent(local_provider, tmp_path, CodexAgent, CodexAgentConfig())

    upgrade_files = get_files_for_upgrade(agent=agent)
    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)

    assert upgrade_files is not None
    assert set(upgrade_files) == {Path("commands") / _USAGE_WRITER_SCRIPT, Path("commands") / _USAGE_EMIT_SCRIPT}
    state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    assert {
        relative_path: HarnessFileSpec(
            content=(state_dir / relative_path).read_text(),
            mode=f"{stat.S_IMODE((state_dir / relative_path).stat().st_mode):04o}",
        )
        for relative_path in upgrade_files
    } == upgrade_files


def test_the_plugin_manager_gives_upgrade_the_usage_writer_files_of_a_codex_agent(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_agent(local_provider, tmp_path, CodexAgent, CodexAgentConfig())

    assert get_files_for_upgrade(agent=agent) in temp_mngr_ctx.pm.hook.get_files_for_upgrade(agent=agent)


def test_upgrade_gives_any_other_agent_no_codex_usage_files(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    agent = _create_agent(local_provider, tmp_path, BaseAgent, None)

    assert get_files_for_upgrade(agent=agent) is None


def test_final_pass_scripts_hook_names_the_raw_streamer_then_the_writer_for_a_codex_agent(
    local_provider: LocalProviderInstance, plugin_manager: pluggy.PluginManager, temp_work_dir: Path
) -> None:
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=CodexAgentConfig(),
        agent_type=None,
        extra_data=None,
        agent_class=CodexAgent,
    )

    assert plugin_manager.hook.usage_final_pass_scripts(agent=agent) == [
        (RAW_TRANSCRIPT_SCRIPT_NAME, _USAGE_WRITER_SCRIPT)
    ]


def test_final_pass_scripts_skip_non_codex_agent(local_provider: LocalProviderInstance, temp_work_dir: Path) -> None:
    agent = create_test_agent(
        local_provider, temp_work_dir, agent_config=None, agent_type=None, extra_data=None, agent_class=BaseAgent
    )

    assert usage_final_pass_scripts(agent=agent) is None


@pytest.mark.rsync
def test_destroy_preserves_the_reading_the_writer_s_final_pass_emits_for_a_codex_agent(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, temp_work_dir: Path
) -> None:
    agent = create_test_agent(
        local_provider,
        temp_work_dir,
        agent_config=CodexAgentConfig(),
        agent_type=None,
        extra_data=None,
        agent_class=CodexAgent,
    )
    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)
    state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    (state_dir / "env").write_text(f"export MNGR_AGENT_STATE_DIR={shlex.quote(str(state_dir))}\n")
    raw_transcript = state_dir / "logs" / "codex_transcript" / "events.jsonl"
    raw_transcript.parent.mkdir(parents=True)
    rollout = [
        {"timestamp": "2026-01-01T00:00:00.000Z", "type": "session_meta", "payload": {"id": "final-session-6157"}},
        {"timestamp": "2026-01-01T00:00:00.000Z", "type": "turn_context", "payload": {"model": "gpt-5"}},
        {
            "timestamp": "2026-01-01T00:00:01.000Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 5}},
            },
        },
    ]
    raw_transcript.write_text("".join(json.dumps(line) + "\n" for line in rollout))

    on_before_agent_destroy(agent=agent, host=agent.host)

    preserved_dir = get_local_preserved_agent_dir(local_provider.mngr_ctx, agent.name, agent.id)
    preserved_events = (preserved_dir / "events" / "codex" / "usage" / "events.jsonl").read_text().splitlines()
    assert [(event["type"], event["session_id"]) for event in map(json.loads, preserved_events)] == [
        ("cost_snapshot", "final-session-6157")
    ]
