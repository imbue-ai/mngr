import importlib.resources
import json
import os
import stat
from datetime import datetime
from datetime import timezone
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
from imbue.mngr_antigravity import resources as antigravity_resources
from imbue.mngr_antigravity.plugin import AntigravityAgent
from imbue.mngr_antigravity.plugin import AntigravityAgentConfig
from imbue.mngr_antigravity_usage.plugin import ANTIGRAVITY_USAGE_SOURCE_NAME
from imbue.mngr_antigravity_usage.plugin import AntigravityUsageBaselineError
from imbue.mngr_antigravity_usage.plugin import USAGE_EMITTER_MODULE_NAME
from imbue.mngr_antigravity_usage.plugin import USAGE_WRITER_SCRIPT_NAME
from imbue.mngr_antigravity_usage.plugin import aggregate_usage_source
from imbue.mngr_antigravity_usage.plugin import get_files_for_upgrade
from imbue.mngr_antigravity_usage.plugin import on_after_provisioning
from imbue.mngr_antigravity_usage.plugin import usage_final_pass_scripts
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import BASELINE_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import EVENTS_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import QUOTA_SESSION_ID
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import RAW_TRANSCRIPT_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import parse_record_time
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import record_baseline
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import run_pass
from imbue.mngr_antigravity_usage.testing import AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID
from imbue.mngr_antigravity_usage.testing import AGY_RAW_TRANSCRIPT_FIXTURE_PATH
from imbue.mngr_usage.api import build_source_cel_context
from imbue.mngr_usage.api import parse_events_from_content
from imbue.mngr_usage.api import parse_usage_events
from imbue.mngr_usage.data_types import CostMode
from imbue.mngr_usage.data_types import CostProvenance
from imbue.mngr_usage.data_types import EVENTS_DIR_NAME
from imbue.mngr_usage.data_types import EVENTS_JSONL_FILENAME
from imbue.mngr_usage.data_types import TokenSnapshot
from imbue.mngr_usage.data_types import USAGE_DIR_NAME
from imbue.mngr_usage.data_types import UsageSnapshot
from imbue.mngr_usage.data_types import WindowSnapshot
from imbue.mngr_usage.pricing import MODEL_PRICING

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


def _create_antigravity_agent(local_provider: LocalProviderInstance, tmp_path: Path) -> BaseAgent[Any]:
    return _create_agent(local_provider, tmp_path, AntigravityAgent, AntigravityAgentConfig())


def test_provisioning_an_antigravity_agent_installs_the_writer_and_records_when_it_counts_usage_from(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_antigravity_agent(local_provider, tmp_path)
    state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    before_provisioning = datetime.now(timezone.utc).replace(microsecond=0)

    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)

    for script_name in (USAGE_WRITER_SCRIPT_NAME, USAGE_EMITTER_MODULE_NAME):
        assert os.access(state_dir / "commands" / script_name, os.X_OK)
    recorded_at = parse_record_time(json.loads((state_dir / BASELINE_PATH).read_text())["recorded_at"])
    assert recorded_at is not None and before_provisioning <= recorded_at <= datetime.now(timezone.utc)


def test_provisioning_again_keeps_the_time_the_agent_counts_usage_from(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_antigravity_agent(local_provider, tmp_path)
    state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)
    (state_dir / BASELINE_PATH).write_text(json.dumps({"recorded_at": "2026-01-02T03:04:05.000000000Z"}))

    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)

    assert json.loads((state_dir / BASELINE_PATH).read_text()) == {"recorded_at": "2026-01-02T03:04:05.000000000Z"}


def test_provisioning_fails_when_the_baseline_cannot_be_recorded(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_antigravity_agent(local_provider, tmp_path)
    plugin_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id) / BASELINE_PATH.parent
    plugin_dir.parent.mkdir(parents=True)
    plugin_dir.write_text("a file where the antigravity plugin dir belongs")

    with pytest.raises(AntigravityUsageBaselineError, match=agent.name):
        on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)


def test_provisioning_skips_other_agents(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_agent(local_provider, tmp_path, BaseAgent, None)

    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)

    state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    assert not (state_dir / "commands" / USAGE_WRITER_SCRIPT_NAME).exists()
    assert not (state_dir / BASELINE_PATH).exists()


def test_upgrade_gives_an_antigravity_agent_exactly_the_writer_files_provisioning_writes(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_antigravity_agent(local_provider, tmp_path)

    upgrade_files = get_files_for_upgrade(agent=agent)
    on_after_provisioning(agent=agent, host=agent.host, mngr_ctx=temp_mngr_ctx)

    assert upgrade_files is not None
    assert set(upgrade_files) == {
        Path("commands") / USAGE_WRITER_SCRIPT_NAME,
        Path("commands") / USAGE_EMITTER_MODULE_NAME,
    }
    state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    assert {
        relative_path: HarnessFileSpec(
            content=(state_dir / relative_path).read_text(),
            mode=f"{stat.S_IMODE((state_dir / relative_path).stat().st_mode):04o}",
        )
        for relative_path in upgrade_files
    } == upgrade_files


def test_the_plugin_manager_gives_upgrade_the_usage_writer_files_of_an_antigravity_agent(
    local_provider: LocalProviderInstance, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    agent = _create_antigravity_agent(local_provider, tmp_path)

    assert get_files_for_upgrade(agent=agent) in temp_mngr_ctx.pm.hook.get_files_for_upgrade(agent=agent)


def test_upgrade_gives_any_other_agent_no_antigravity_usage_files(
    local_provider: LocalProviderInstance, tmp_path: Path
) -> None:
    agent = _create_agent(local_provider, tmp_path, BaseAgent, None)

    assert get_files_for_upgrade(agent=agent) is None


def test_the_final_pass_runs_the_raw_transcript_streamer_and_then_the_writer_for_an_antigravity_agent(
    local_provider: LocalProviderInstance, plugin_manager: pluggy.PluginManager, tmp_path: Path
) -> None:
    agent = _create_antigravity_agent(local_provider, tmp_path)

    assert plugin_manager.hook.usage_final_pass_scripts(agent=agent) == [
        ("stream_transcript.sh", USAGE_WRITER_SCRIPT_NAME)
    ]


def test_the_final_pass_scripts_skip_other_agents(local_provider: LocalProviderInstance, tmp_path: Path) -> None:
    agent = _create_agent(local_provider, tmp_path, BaseAgent, None)

    assert usage_final_pass_scripts(agent=agent) is None


def _request_event(message_id: str, second: int, model: str | None, tokens: dict[str, int]) -> dict[str, Any]:
    return {
        "timestamp": f"2056-01-01T00:00:{second:02d}.000000000Z",
        "type": "cost_snapshot",
        "event_id": f"evt-{message_id}-{second}",
        "source": "antigravity/usage",
        "session_id": "root",
        "message_id": message_id,
        "cost": None,
        "model": model,
        "cost_mode": CostMode.API_KEY.value,
        "tokens": tokens,
    }


def test_the_reader_sums_a_session_s_requests_once_each_and_prices_each_at_its_own_model() -> None:
    neon_tokens = {"input": 1000, "output": 100, "cache_read": 4000, "cache_creation": 0}
    flash_tokens = {"input": 500, "output": 50, "cache_read": 0, "cache_creation": 200}
    events = [
        _request_event("root:1", 1, "gemini/gemini-4-neon", neon_tokens),
        _request_event("root:2", 2, "gemini/gemini-3.8-flash", flash_tokens),
        _request_event("root:1", 3, "gemini/gemini-4-neon", neon_tokens),
    ]

    snapshot = aggregate_usage_source(
        source_name=ANTIGRAVITY_USAGE_SOURCE_NAME,
        agents_events={"agent": parse_usage_events(events, ANTIGRAVITY_USAGE_SOURCE_NAME)},
        since_seconds=_SINCE_SECONDS,
        now=_NOW,
    )

    assert snapshot is not None
    (session,) = snapshot.sessions
    neon = MODEL_PRICING["gemini/gemini-4-neon"]
    flash = MODEL_PRICING["gemini/gemini-3.8-flash"]
    assert session.tokens == TokenSnapshot(input=1500, output=150, cache_read=4000, cache_creation=200)
    assert session.cost.total_cost_usd == pytest.approx(
        1000 * neon.input_cost_per_token
        + 100 * neon.output_cost_per_token
        + 4000 * neon.cache_read_input_token_cost
        + 500 * flash.input_cost_per_token
        + 50 * flash.output_cost_per_token
        + 200 * flash.cache_write_cost_per_token
    )
    assert (session.cost_mode, session.cost_provenance) == (CostMode.API_KEY, CostProvenance.ESTIMATED)


def test_a_request_on_a_model_with_no_price_leaves_its_session_with_no_cost() -> None:
    event = _request_event("root:1", 1, None, {"input": 10, "output": 1, "cache_read": 0, "cache_creation": 0})

    snapshot = aggregate_usage_source(
        source_name=ANTIGRAVITY_USAGE_SOURCE_NAME,
        agents_events={"agent": parse_usage_events([event], ANTIGRAVITY_USAGE_SOURCE_NAME)},
        since_seconds=_SINCE_SECONDS,
        now=_NOW,
    )

    assert snapshot is not None
    (session,) = snapshot.sessions
    assert (session.cost.total_cost_usd, session.cost_provenance) == (None, CostProvenance.ESTIMATED)


def _quota_event(second: int, five_hour_used_percentage: float) -> dict[str, Any]:
    return {
        "timestamp": f"2056-01-01T00:00:{second:02d}.000000000Z",
        "type": "cost_snapshot",
        "event_id": f"evt-quota-{second}",
        "source": "antigravity/usage",
        "session_id": QUOTA_SESSION_ID,
        "cost": None,
        "rate_limits": {
            "five_hour": {
                "used_percentage": five_hour_used_percentage,
                "resets_at": _NOW + 3600,
                "window_seconds": 18000,
                "label": "gemini 5h",
            },
            "seven_day": {"used_percentage": 50.830576, "resets_at": _NOW + 86400, "window_seconds": 604800},
        },
    }


def _aggregate(events: list[dict[str, Any]]) -> UsageSnapshot:
    snapshot = aggregate_usage_source(
        source_name=ANTIGRAVITY_USAGE_SOURCE_NAME,
        agents_events={"agent": parse_usage_events(events, ANTIGRAVITY_USAGE_SOURCE_NAME)},
        since_seconds=_SINCE_SECONDS,
        now=_NOW,
    )
    assert snapshot is not None
    return snapshot


def test_quota_events_give_the_source_the_freshest_windows_and_leave_its_sessions_as_they_were() -> None:
    tokens = {"input": 1000, "output": 100, "cache_read": 4000, "cache_creation": 0}
    request_events = [
        _request_event("root:1", 2, "gemini/gemini-4-neon", tokens),
        _request_event("root:2", 5, "gemini/gemini-4-neon", tokens),
    ]
    quota_events = [_quota_event(1, 1.0), _quota_event(7, 9.5), _quota_event(3, 4.0)]

    snapshot = _aggregate(request_events + quota_events)

    assert snapshot.sessions == _aggregate(request_events).sessions
    assert snapshot.updated_at == _aggregate([_quota_event(7, 9.5)]).updated_at
    assert snapshot.windows["five_hour"] == WindowSnapshot(
        used_percentage=9.5,
        resets_at=_NOW + 3600,
        window_seconds=18000,
        label="gemini 5h",
        observed_at=snapshot.updated_at,
    )


def test_quota_events_alone_give_the_source_windows_and_no_session() -> None:
    snapshot = _aggregate([_quota_event(1, 1.767415)])

    assert (snapshot.sessions, list(snapshot.windows)) == ((), ["five_hour", "seven_day"])


def test_a_usage_wait_predicate_reads_agy_s_gemini_windows_under_the_window_keys_other_harnesses_use() -> None:
    context = build_source_cel_context(_aggregate([_quota_event(1, 1.767415)]), _NOW)

    assert (context["five_hour"]["used_percentage"], context["seven_day"]["used_percentage"]) == (
        1.767415,
        50.830576,
    )
    assert (context["five_hour"]["seconds_until_reset"], context["five_hour"]["elapsed_seconds"]) == (3600, 14400)


def test_the_reader_declines_other_sources() -> None:
    assert aggregate_usage_source(source_name="grok", agents_events={}, since_seconds=_SINCE_SECONDS, now=_NOW) is None


def test_the_real_session_is_priced_at_gemini_4_neon_s_list_price_as_subscription_cost(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent"
    (state_dir / RAW_TRANSCRIPT_PATH).parent.mkdir(parents=True)
    (state_dir / RAW_TRANSCRIPT_PATH).write_text(AGY_RAW_TRANSCRIPT_FIXTURE_PATH.read_text())
    baseline = parse_record_time("2026-12-18T07:00:00Z")
    assert baseline is not None
    record_baseline(state_dir, baseline)
    run_pass(state_dir)

    snapshot = aggregate_usage_source(
        source_name=ANTIGRAVITY_USAGE_SOURCE_NAME,
        agents_events={
            "agent": parse_events_from_content((state_dir / EVENTS_PATH).read_text(), ANTIGRAVITY_USAGE_SOURCE_NAME)
        },
        since_seconds=_SINCE_SECONDS,
        now=_NOW,
    )

    assert snapshot is not None
    (session,) = snapshot.sessions
    neon = MODEL_PRICING["gemini/gemini-4-neon"]
    assert session.session_id == AGY_RAW_TRANSCRIPT_FIXTURE_CONVERSATION_ID
    assert session.tokens == TokenSnapshot(input=25729, output=128, cache_read=17606, cache_creation=0)
    assert session.cost.total_cost_usd == pytest.approx(
        25729 * neon.input_cost_per_token + 128 * neon.output_cost_per_token + 17606 * neon.cache_read_input_token_cost
    )
    assert (session.model, session.cost_mode, session.cost_provenance) == (
        "gemini/gemini-4-neon",
        CostMode.SUBSCRIPTION,
        CostProvenance.ESTIMATED,
    )


def test_the_emitter_writes_to_the_source_the_reader_claims() -> None:
    assert EVENTS_PATH == Path(EVENTS_DIR_NAME, ANTIGRAVITY_USAGE_SOURCE_NAME, USAGE_DIR_NAME, EVENTS_JSONL_FILENAME)


def test_the_antigravity_supervisor_starts_the_writer_by_the_name_this_package_installs() -> None:
    supervisor_text = (
        importlib.resources.files(antigravity_resources).joinpath("antigravity_background_tasks.sh").read_text()
    )

    assert f'USAGE_SCRIPT="$MNGR_AGENT_STATE_DIR/commands/{USAGE_WRITER_SCRIPT_NAME}"' in supervisor_text
