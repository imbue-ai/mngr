import importlib.resources
import json
import os
import stat
from pathlib import Path
from typing import Any
from typing import Final

import pluggy
import pytest

from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.cli.testing import create_test_agent
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.hosts.host import get_agent_state_dir_path
from imbue.mngr.interfaces.data_types import HarnessFileSpec
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr_grok import resources as grok_resources
from imbue.mngr_grok.grok_config import GROK_PLUGIN_STATE_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import GROK_SESSIONS_RELATIVE_PATH
from imbue.mngr_grok.plugin import GrokAgent
from imbue.mngr_grok.plugin import GrokAgentConfig
from imbue.mngr_grok.resources.testing import read_session_fixture
from imbue.mngr_grok_usage.plugin import GROK_USAGE_SOURCE_NAME
from imbue.mngr_grok_usage.plugin import GrokUsageBaselineError
from imbue.mngr_grok_usage.plugin import USAGE_WRITER_MODULE_NAME
from imbue.mngr_grok_usage.plugin import USAGE_WRITER_SCRIPT_NAME
from imbue.mngr_grok_usage.plugin import aggregate_usage_source
from imbue.mngr_grok_usage.plugin import get_files_for_upgrade
from imbue.mngr_grok_usage.plugin import on_after_provisioning
from imbue.mngr_grok_usage.plugin import usage_final_pass_scripts
from imbue.mngr_grok_usage.resources.grok_usage_writer import BASELINE_PATH
from imbue.mngr_grok_usage.resources.grok_usage_writer import EVENTS_PATH
from imbue.mngr_usage.api import parse_usage_events
from imbue.mngr_usage.data_types import CostMode
from imbue.mngr_usage.data_types import CostProvenance
from imbue.mngr_usage.data_types import EVENTS_DIR_NAME
from imbue.mngr_usage.data_types import EVENTS_JSONL_FILENAME
from imbue.mngr_usage.data_types import SessionCostRecord
from imbue.mngr_usage.data_types import TokenSnapshot
from imbue.mngr_usage.data_types import USAGE_DIR_NAME

_NOW: Final[int] = 2_800_000_000
_SINCE_SECONDS: Final[int] = 10**12


def _create_agent(
    local_provider: LocalProviderInstance, tmp_path: Path, agent_class: type[BaseAgent[Any]], agent_config: Any
) -> BaseAgent[Any]:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    return create_test_agent(
        local_provider, work_dir, agent_config=agent_config, agent_type=None, extra_data=None, agent_class=agent_class
    )


def _create_grok_agent_with_copied_session(local_provider: LocalProviderInstance, tmp_path: Path) -> BaseAgent[Any]:
    """A grok agent whose session store holds the session the `clone` capture copied, as provisioning leaves it."""
    agent = _create_agent(local_provider, tmp_path, GrokAgent, GrokAgentConfig())
    _, steps = read_session_fixture("clone")
    copied_usage = next(step for step in steps if step["kind"] == "usage")
    session_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id) / GROK_SESSIONS_RELATIVE_PATH
    (session_dir / copied_usage["sessionId"]).mkdir(parents=True)
    (session_dir / copied_usage["sessionId"] / "usage.json").write_text(json.dumps(copied_usage["content"]))
    return agent


def test_provisioning_a_grok_agent_installs_the_writer_and_records_the_copied_session_s_totals(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_grok_agent_with_copied_session(local_provider, tmp_path)

    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)

    state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    for script_name in (USAGE_WRITER_SCRIPT_NAME, USAGE_WRITER_MODULE_NAME):
        assert os.access(state_dir / "commands" / script_name, os.X_OK)
    (copied_session_id,) = [path.name for path in (state_dir / GROK_SESSIONS_RELATIVE_PATH).iterdir()]
    assert json.loads((state_dir / BASELINE_PATH).read_text()) == {
        copied_session_id: {"input": 1844, "output": 38, "cache_read": 0, "cache_creation": 0}
    }


def test_provisioning_fails_when_a_copied_session_s_usage_file_is_unreadable(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_agent(local_provider, tmp_path, GrokAgent, GrokAgentConfig())
    session_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id) / GROK_SESSIONS_RELATIVE_PATH / "s"
    session_dir.mkdir(parents=True)
    (session_dir / "usage.json").write_text('{"session": {')

    with pytest.raises(GrokUsageBaselineError, match=agent.name):
        on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)


def test_provisioning_skips_other_agents(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_agent(local_provider, tmp_path, BaseAgent, None)

    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)

    assert not (
        get_agent_state_dir_path(agent.host.host_dir, agent.id) / "commands" / USAGE_WRITER_SCRIPT_NAME
    ).exists()


def test_upgrade_gives_a_grok_agent_exactly_the_writer_files_provisioning_writes_and_never_its_baseline(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_grok_agent_with_copied_session(local_provider, tmp_path)

    upgrade_files = get_files_for_upgrade(agent=agent)
    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)

    assert upgrade_files is not None
    assert set(upgrade_files) == {
        Path("commands") / USAGE_WRITER_SCRIPT_NAME,
        Path("commands") / USAGE_WRITER_MODULE_NAME,
    }
    state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    assert {
        relative_path: HarnessFileSpec(
            content=(state_dir / relative_path).read_text(),
            mode=f"{stat.S_IMODE((state_dir / relative_path).stat().st_mode):04o}",
        )
        for relative_path in upgrade_files
    } == upgrade_files
    assert (state_dir / BASELINE_PATH).is_file()


def test_the_plugin_manager_gives_upgrade_the_usage_writer_files_of_a_grok_agent(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_agent(local_provider, tmp_path, GrokAgent, GrokAgentConfig())

    assert get_files_for_upgrade(agent=agent) in temp_mngr_ctx.pm.hook.get_files_for_upgrade(agent=agent)


def test_upgrade_gives_any_other_agent_no_grok_usage_files(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    agent = _create_agent(local_provider, tmp_path, BaseAgent, None)

    assert get_files_for_upgrade(agent=agent) is None


def test_final_pass_scripts_hook_names_the_writer_for_a_grok_agent(
    local_provider: LocalProviderInstance, plugin_manager: pluggy.PluginManager, tmp_path: Path
) -> None:
    agent = _create_agent(local_provider, tmp_path, GrokAgent, GrokAgentConfig())

    assert plugin_manager.hook.usage_final_pass_scripts(agent=agent) == [(USAGE_WRITER_SCRIPT_NAME,)]


def test_final_pass_scripts_skip_other_agents(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    agent = _create_agent(local_provider, tmp_path, BaseAgent, None)

    assert usage_final_pass_scripts(agent=agent) is None


def _aggregate_one_grok_session(model: str, cost_mode: str) -> SessionCostRecord:
    event = {
        "timestamp": "2056-01-01T00:00:01.000000000Z",
        "type": "cost_snapshot",
        "event_id": "evt-1",
        "source": "grok/usage",
        "session_id": "s",
        "cost": None,
        "model": model,
        "cost_mode": cost_mode,
        "tokens": {"input": 937, "output": 50, "cache_read": 29824, "cache_creation": 0},
    }
    snapshot = aggregate_usage_source(
        source_name=GROK_USAGE_SOURCE_NAME,
        agents_events={"agent": parse_usage_events([event], GROK_USAGE_SOURCE_NAME)},
        since_seconds=_SINCE_SECONDS,
        now=_NOW,
    )
    assert snapshot is not None
    (session,) = snapshot.sessions
    return session


@pytest.mark.parametrize("cost_mode", [CostMode.SUBSCRIPTION, CostMode.API_KEY])
def test_a_grok_session_is_priced_at_xai_s_list_price_under_its_cost_mode(cost_mode: CostMode) -> None:
    session = _aggregate_one_grok_session("xai/grok-4.7", cost_mode.value)

    assert session.tokens == TokenSnapshot(input=937, output=50, cache_read=29824, cache_creation=0)
    assert session.cost.total_cost_usd == pytest.approx(937 * 2e-6 + 50 * 6e-6 + 29824 * 0.5e-6)
    assert (session.cost_provenance, session.cost_mode) == (CostProvenance.ESTIMATED, cost_mode)


def test_a_grok_session_on_a_model_with_no_price_shows_no_cost() -> None:
    session = _aggregate_one_grok_session("gpt-5.5", CostMode.SUBSCRIPTION.value)

    assert session.model == "gpt-5.5"
    assert (session.cost.total_cost_usd, session.cost_provenance) == (None, CostProvenance.ESTIMATED)


def test_the_reader_declines_other_sources() -> None:
    assert (
        aggregate_usage_source(source_name="codex", agents_events={}, since_seconds=_SINCE_SECONDS, now=_NOW) is None
    )


def test_the_writer_emits_to_the_source_the_reader_claims() -> None:
    assert EVENTS_PATH == Path(EVENTS_DIR_NAME, GROK_USAGE_SOURCE_NAME, USAGE_DIR_NAME, EVENTS_JSONL_FILENAME)


def test_the_writer_keeps_its_baseline_in_the_grok_plugin_s_state_dir() -> None:
    assert BASELINE_PATH.parent == GROK_PLUGIN_STATE_RELATIVE_PATH


def test_the_grok_supervisor_starts_the_writer_by_the_name_this_package_installs() -> None:
    supervisor_text = importlib.resources.files(grok_resources).joinpath("grok_background_tasks.sh").read_text()

    assert f'USAGE_SCRIPT="$MNGR_AGENT_STATE_DIR/commands/{USAGE_WRITER_SCRIPT_NAME}"' in supervisor_text
