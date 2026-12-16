"""Unit tests for the mngr_usage plugin hooks."""

import shlex
from pathlib import Path
from typing import Final

import pluggy
import pytest

from imbue.imbue_common.model_update import to_update
from imbue.mngr import hookimpl
from imbue.mngr.agents.base_agent import BaseAgent
from imbue.mngr.api.preservation import get_local_preserved_agent_dir
from imbue.mngr.cli.testing import create_test_agent
from imbue.mngr.hosts.common import get_agent_state_dir_path
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.primitives import PluginName
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.utils.testing import allow_warnings
from imbue.mngr_usage.data_types import UsagePluginConfig
from imbue.mngr_usage.plugin import on_before_agent_destroy
from imbue.mngr_usage.plugin import register_help_topics

_USAGE_EVENTS_REL_PATH: Final[Path] = Path("events/final-pass-test/usage/events.jsonl")
_EARLIER_SNAPSHOT_LINE: Final[str] = '{"type": "cost_snapshot", "event_id": "earlier-reading-7342"}'
_FINAL_SNAPSHOT_LINE: Final[str] = '{"type": "cost_snapshot", "event_id": "final-reading-5819"}'
_OTHER_FINAL_SNAPSHOT_LINE: Final[str] = '{"type": "cost_snapshot", "event_id": "other-final-reading-2604"}'
_STAGING_REL_PATH: Final[Path] = Path("final-pass-staging.jsonl")
_WRITER_SCRIPT_NAME: Final[str] = "final_pass_writer.sh"
_OTHER_WRITER_SCRIPT_NAME: Final[str] = "final_pass_other_writer.sh"
_STAGE_SCRIPT_NAME: Final[str] = "final_pass_stage.sh"
_STAGED_WRITER_SCRIPT_NAME: Final[str] = "final_pass_staged_writer.sh"
_FAILING_SCRIPT_NAME: Final[str] = "final_pass_failing.sh"


def test_register_help_topics_exposes_cron_recipes() -> None:
    """The plugin contributes the cron_recipes doc as a namespaced help topic.

    The key and description are namespaced ('usage_' / 'mngr usage:') so they are
    unambiguous in the global help topic list, and the body loads from the
    plugin's markdown doc file.
    """
    topics = register_help_topics()
    by_key = {topic.key: topic for topic in topics}
    assert "usage_cron_recipes" in by_key
    cron_recipes = by_key["usage_cron_recipes"]
    assert cron_recipes.one_line_description == "mngr usage: Cron automation recipes"
    assert "cron" in cron_recipes.load_body().lower()
    # The topic carries a GitHub source_url so its relative links render as
    # clickable absolute URLs in the terminal.
    link_base = cron_recipes.link_base_url()
    assert link_base is not None
    assert link_base.startswith("https://github.com/imbue-ai/mngr/blob/")
    assert link_base.endswith("/libs/mngr_usage/docs/cron_recipes.md")


def _register_final_pass_scripts(plugin_manager: pluggy.PluginManager, script_names: tuple[str, ...]) -> None:
    class _FinalPassScriptsPlugin:
        @staticmethod
        @hookimpl
        def usage_final_pass_scripts(agent: AgentInterface) -> tuple[str, ...] | None:
            return script_names

    plugin_manager.register(_FinalPassScriptsPlugin())


def _create_usage_writing_agent(local_provider: LocalProviderInstance, work_dir: Path) -> BaseAgent:
    """An agent with one earlier usage reading, an env naming its state dir, and the final-pass scripts installed."""
    agent = create_test_agent(
        local_provider, work_dir, agent_config=None, agent_type=None, extra_data=None, agent_class=BaseAgent
    )
    state_dir = get_agent_state_dir_path(agent.host.host_dir, agent.id)
    (state_dir / "env").write_text(f"export MNGR_AGENT_STATE_DIR={shlex.quote(str(state_dir))}\n")
    events_path = state_dir / _USAGE_EVENTS_REL_PATH
    events_path.parent.mkdir(parents=True)
    events_path.write_text(_EARLIER_SNAPSHOT_LINE + "\n")
    events = f'"$MNGR_AGENT_STATE_DIR/{_USAGE_EVENTS_REL_PATH}"'
    staging = f'"$MNGR_AGENT_STATE_DIR/{_STAGING_REL_PATH}"'
    scripts = {
        _WRITER_SCRIPT_NAME: (
            f'[ "$1" = "--single-pass" ] || exit 3\necho {shlex.quote(_FINAL_SNAPSHOT_LINE)} >> {events}\n'
        ),
        _OTHER_WRITER_SCRIPT_NAME: f"echo {shlex.quote(_OTHER_FINAL_SNAPSHOT_LINE)} >> {events}\n",
        _STAGE_SCRIPT_NAME: f"echo {shlex.quote(_FINAL_SNAPSHOT_LINE)} > {staging}\n",
        _STAGED_WRITER_SCRIPT_NAME: f"if [ -f {staging} ]; then cat {staging} >> {events}; fi\n",
        _FAILING_SCRIPT_NAME: "echo final-pass-broke-4471 >&2\nexit 9\n",
    }
    commands_dir = state_dir / "commands"
    commands_dir.mkdir()
    for script_name, script in scripts.items():
        (commands_dir / script_name).write_text(script)
    return agent


def _read_preserved_usage_lines(local_provider: LocalProviderInstance, agent: AgentInterface) -> list[str]:
    preserved_dir = get_local_preserved_agent_dir(local_provider.mngr_ctx, agent.name, agent.id)
    return (preserved_dir / _USAGE_EVENTS_REL_PATH).read_text().splitlines()


@pytest.mark.rsync
def test_destroy_runs_the_named_final_pass_before_copying_usage_events(
    local_provider: LocalProviderInstance, plugin_manager: pluggy.PluginManager, temp_work_dir: Path
) -> None:
    agent = _create_usage_writing_agent(local_provider, temp_work_dir)
    _register_final_pass_scripts(plugin_manager, (_WRITER_SCRIPT_NAME,))

    on_before_agent_destroy(agent=agent, host=agent.host)

    assert _read_preserved_usage_lines(local_provider, agent) == [_EARLIER_SNAPSHOT_LINE, _FINAL_SNAPSHOT_LINE]


@pytest.mark.rsync
def test_destroy_skips_a_named_final_pass_script_that_is_not_installed(
    local_provider: LocalProviderInstance,
    plugin_manager: pluggy.PluginManager,
    temp_work_dir: Path,
    log_warnings: list[str],
) -> None:
    agent = _create_usage_writing_agent(local_provider, temp_work_dir)
    _register_final_pass_scripts(plugin_manager, ("final_pass_not_installed.sh", _WRITER_SCRIPT_NAME))

    on_before_agent_destroy(agent=agent, host=agent.host)

    assert log_warnings == []
    assert _read_preserved_usage_lines(local_provider, agent) == [_EARLIER_SNAPSHOT_LINE, _FINAL_SNAPSHOT_LINE]


@pytest.mark.rsync
def test_destroy_continues_past_a_failing_final_pass_script(
    local_provider: LocalProviderInstance,
    plugin_manager: pluggy.PluginManager,
    temp_work_dir: Path,
    log_warnings: list[str],
) -> None:
    agent = _create_usage_writing_agent(local_provider, temp_work_dir)
    _register_final_pass_scripts(plugin_manager, (_FAILING_SCRIPT_NAME, _WRITER_SCRIPT_NAME))

    with allow_warnings(match="Final producer pass failed"):
        on_before_agent_destroy(agent=agent, host=agent.host)

    assert any(_FAILING_SCRIPT_NAME in message and "final-pass-broke-4471" in message for message in log_warnings)
    assert _read_preserved_usage_lines(local_provider, agent) == [_EARLIER_SNAPSHOT_LINE, _FINAL_SNAPSHOT_LINE]


@pytest.mark.rsync
def test_destroy_runs_one_provider_s_final_pass_scripts_in_the_order_named(
    local_provider: LocalProviderInstance, plugin_manager: pluggy.PluginManager, temp_work_dir: Path
) -> None:
    agent = _create_usage_writing_agent(local_provider, temp_work_dir)
    _register_final_pass_scripts(plugin_manager, (_STAGE_SCRIPT_NAME, _STAGED_WRITER_SCRIPT_NAME))

    on_before_agent_destroy(agent=agent, host=agent.host)

    assert _read_preserved_usage_lines(local_provider, agent) == [_EARLIER_SNAPSHOT_LINE, _FINAL_SNAPSHOT_LINE]


@pytest.mark.rsync
def test_destroy_runs_the_final_pass_scripts_of_every_provider(
    local_provider: LocalProviderInstance, plugin_manager: pluggy.PluginManager, temp_work_dir: Path
) -> None:
    agent = _create_usage_writing_agent(local_provider, temp_work_dir)
    _register_final_pass_scripts(plugin_manager, (_WRITER_SCRIPT_NAME,))
    _register_final_pass_scripts(plugin_manager, (_OTHER_WRITER_SCRIPT_NAME,))

    on_before_agent_destroy(agent=agent, host=agent.host)

    assert sorted(_read_preserved_usage_lines(local_provider, agent)) == sorted(
        [_EARLIER_SNAPSHOT_LINE, _FINAL_SNAPSHOT_LINE, _OTHER_FINAL_SNAPSHOT_LINE]
    )


def test_destroy_runs_no_final_pass_and_preserves_nothing_when_preserve_on_destroy_is_off(
    local_provider: LocalProviderInstance, plugin_manager: pluggy.PluginManager, temp_work_dir: Path
) -> None:
    created_agent = _create_usage_writing_agent(local_provider, temp_work_dir)
    mngr_ctx = created_agent.mngr_ctx
    opted_out_config = mngr_ctx.config.model_copy_update(
        to_update(
            mngr_ctx.config.field_ref().plugins,
            {PluginName("usage"): UsagePluginConfig(preserve_on_destroy=False)},
        )
    )
    agent = created_agent.model_copy_update(
        to_update(
            created_agent.field_ref().mngr_ctx,
            mngr_ctx.model_copy_update(to_update(mngr_ctx.field_ref().config, opted_out_config)),
        )
    )
    _register_final_pass_scripts(plugin_manager, (_WRITER_SCRIPT_NAME,))

    on_before_agent_destroy(agent=agent, host=agent.host)

    events_path = get_agent_state_dir_path(agent.host.host_dir, agent.id) / _USAGE_EVENTS_REL_PATH
    assert events_path.read_text().splitlines() == [_EARLIER_SNAPSHOT_LINE]
    assert not get_local_preserved_agent_dir(local_provider.mngr_ctx, agent.name, agent.id).exists()
