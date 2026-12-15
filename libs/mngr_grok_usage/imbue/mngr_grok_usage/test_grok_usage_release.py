"""Release test: ``mngr usage`` on real mngr-managed grok agents, driven through the ``mngr`` CLI.

The agents run the pinned grok on the stub model server of ``imbue.mngr_grok.testing``. They need the pinned grok
first on PATH: without it the test skips, or fails when ``MNGR_GROK_REQUIRE_PINNED_BINARY=1``.
"""

import json
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr.agents.agent_release_testing import AgentReleaseContext
from imbue.mngr.agents.agent_release_testing import agent_state_dir_by_name
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import mngr_agent_cleanup
from imbue.mngr_grok.grok_config import CREDENTIAL_RELATIVE_PATH
from imbue.mngr_grok.grok_config import SESSION_ID_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import GROK_SESSIONS_RELATIVE_PATH
from imbue.mngr_grok.resources.grok_hook import ACTIVE_MARKER_FILENAME
from imbue.mngr_grok.testing import FOREGROUND_SUBAGENT_TRIGGER
from imbue.mngr_grok.testing import GrokReleaseProfile
from imbue.mngr_grok.testing import GrokStubScenario
from imbue.mngr_grok.testing import GrokStubServerConfig
from imbue.mngr_grok.testing import read_pinned_grok_version
from imbue.mngr_grok.testing import running_grok_profile
from imbue.mngr_grok_usage.plugin import GROK_USAGE_SOURCE_NAME
from imbue.mngr_grok_usage.resources.grok_usage_writer import EVENTS_PATH

_CREATE_TIMEOUT_SECONDS: Final[float] = 600.0
_MESSAGE_TIMEOUT_SECONDS: Final[float] = 180.0
_TURN_TIMEOUT_SECONDS: Final[float] = 120.0
_USAGE_TIMEOUT_SECONDS: Final[float] = 90.0
_USAGE_COMMAND_TIMEOUT_SECONDS: Final[float] = 120.0
_CONSUMER: Final[str] = "grok_usage_writer.read_session_reading"
_TURN_MESSAGE: Final[str] = "Reply with just OK."
# The `turnId` prefix of a subagent's entry in its root session's usage.json, e.g. `usage:<child id>:14:0:<ms>`.
_SUBAGENT_TURN_ID_PREFIX: Final[str] = "usage:"


def _run_mngr(profile: GrokReleaseProfile, ctx: AgentReleaseContext, *args: str, timeout: float) -> str:
    result = profile.run_mngr(ctx, *args, timeout=timeout)
    assert result.returncode == 0, f"mngr {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}"
    return result.stdout


@contextmanager
def _created_agent(
    profile: GrokReleaseProfile, ctx: AgentReleaseContext, agent_name: str, *create_args: str
) -> Generator[Path, None, None]:
    with mngr_agent_cleanup(agent_name, env=dict(ctx.env)):
        _run_mngr(
            profile,
            ctx,
            "create",
            agent_name,
            "grok",
            "--no-connect",
            "--yes",
            *create_args,
            timeout=_CREATE_TIMEOUT_SECONDS,
        )
        yield agent_state_dir_by_name(ctx.host_dir, agent_name)


def _run_turn(
    profile: GrokReleaseProfile, ctx: AgentReleaseContext, agent_name: str, state_dir: Path, message: str
) -> None:
    _run_mngr(profile, ctx, "message", agent_name, "--message", message, timeout=_MESSAGE_TIMEOUT_SECONDS)
    wait_for(
        lambda: not (state_dir / ACTIVE_MARKER_FILENAME).exists(),
        timeout=_TURN_TIMEOUT_SECONDS,
        poll_interval=0.2,
        error_message="the turn never ended",
    )


def _read_session_usage(state_dir: Path) -> tuple[str, dict[str, Any]]:
    """The agent's session id and grok's usage.json for it."""
    session_id = (state_dir / SESSION_ID_RELATIVE_PATH).read_text().strip()
    return session_id, json.loads((state_dir / GROK_SESSIONS_RELATIVE_PATH / session_id / "usage.json").read_text())


def _wait_for_usage_record(
    profile: GrokReleaseProfile,
    ctx: AgentReleaseContext,
    agent_name: str,
    state_dir: Path,
    session_id: str,
    expected_tokens: dict[str, int],
) -> dict[str, Any]:
    """The agent's one `mngr usage` record of the session, once its tokens are `expected_tokens`."""
    last_records: list[list[dict[str, Any]]] = [[]]

    def read_records() -> list[dict[str, Any]]:
        stdout = _run_mngr(
            profile,
            ctx,
            "usage",
            "--no-preserved",
            "--include",
            f'name == "{agent_name}"',
            "--format",
            "json",
            "--detail",
            timeout=_USAGE_COMMAND_TIMEOUT_SECONDS,
        )
        view = json.loads(stdout.strip().splitlines()[-1])
        sources = [source for source in view["sources"] if source["source"] == GROK_USAGE_SOURCE_NAME]
        return [record for source in sources for record in source["sessions"] if record["session_id"] == session_id]

    def is_reported() -> bool:
        last_records[0] = read_records()
        return len(last_records[0]) == 1 and last_records[0][0]["tokens"] == expected_tokens

    events_path = state_dir / EVENTS_PATH
    assert poll_until(is_reported, timeout=_USAGE_TIMEOUT_SECONDS, poll_interval=3.0), (
        f"mngr usage never reported session {session_id} of {agent_name} once with tokens {expected_tokens} on grok "
        f"{read_pinned_grok_version()}; last records: {last_records[0]}; usage events: "
        f"{events_path.read_text() if events_path.exists() else '(none)'}; consumer: {_CONSUMER}"
    )
    return last_records[0][0]


def _read_usage_events(state_dir: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (state_dir / EVENTS_PATH).read_text().splitlines() if line.strip()]


def _read_token_buckets(totals: dict[str, Any]) -> dict[str, int]:
    """`mngr usage`'s token buckets for usage.json session totals, whose inputTokens include the cached tokens."""
    cache_read = totals["cachedReadTokens"]
    cache_creation = totals["cacheCreationTokens"]
    return {
        "input": totals["inputTokens"] - cache_read - cache_creation,
        "output": totals["outputTokens"],
        "cache_read": cache_read,
        "cache_creation": cache_creation,
    }


@pytest.mark.release
@pytest.mark.harness_internals(harness="grok")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(900)
def test_mngr_usage_reports_a_grok_session_s_totals_and_a_clone_s_own_turns(
    build_hermetic_grok_agent_environment: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    with running_grok_profile(build_hermetic_grok_agent_environment, tmp_path, GrokStubServerConfig()) as (
        profile,
        ctx,
    ):
        profile.stub_server.set_scenario(GrokStubScenario(is_prompt_mostly_cached=True))
        source_name = f"grok-usage-source-{get_short_random_string()}"
        with _created_agent(profile, ctx, source_name, *profile.create_extra_args(ctx)) as source_state_dir:
            _run_turn(profile, ctx, source_name, source_state_dir, _TURN_MESSAGE)
            _run_turn(profile, ctx, source_name, source_state_dir, f"{FOREGROUND_SUBAGENT_TRIGGER} {_TURN_MESSAGE}")
            session_id, source_usage = _read_session_usage(source_state_dir)
            source_totals = source_usage["session"]
            source_tokens = _read_token_buckets(source_totals)
            source_record = _wait_for_usage_record(
                profile, ctx, source_name, source_state_dir, session_id, source_tokens
            )

            clone_name = f"grok-usage-clone-{get_short_random_string()}"
            with _created_agent(profile, ctx, clone_name, "--no-ensure-clean", "--from", source_name) as (
                clone_state_dir
            ):
                _run_turn(profile, ctx, clone_name, clone_state_dir, _TURN_MESSAGE)
                clone_session_id, clone_usage = _read_session_usage(clone_state_dir)
                clone_tokens = {
                    bucket: count - source_tokens[bucket]
                    for bucket, count in _read_token_buckets(clone_usage["session"]).items()
                }
                clone_record = _wait_for_usage_record(
                    profile, ctx, clone_name, clone_state_dir, clone_session_id, clone_tokens
                )
                source_credential = (source_state_dir / CREDENTIAL_RELATIVE_PATH).read_text()
                clone_credential = (clone_state_dir / CREDENTIAL_RELATIVE_PATH).read_text()
                source_events = _read_usage_events(source_state_dir)
                clone_events = _read_usage_events(clone_state_dir)

    source_turns = source_usage["turns"]
    assert any(turn["turnId"].startswith(_SUBAGENT_TURN_ID_PREFIX) for turn in source_turns) and all(
        source_totals[field] == sum(turn[field] for turn in source_turns) for field in ("inputTokens", "outputTokens")
    ), (
        f"{_CONSUMER} takes a subagent's tokens from its root session's totals, which on grok "
        f"{read_pinned_grok_version()} add up every turn, the subagent's `{_SUBAGENT_TURN_ID_PREFIX}<id>` entry "
        f"included; usage.json: {source_usage}"
    )
    assert 0 < source_totals["cachedReadTokens"] < source_totals["inputTokens"], (
        f"{_CONSUMER} takes the cached tokens out of inputTokens, which on grok {read_pinned_grok_version()} holds "
        f"every prompt token the model reports, the cached ones included; session totals: {source_totals}"
    )
    assert clone_session_id == session_id
    assert clone_tokens["input"] > 0 and clone_tokens["output"] > 0, clone_tokens
    assert (source_record["model"], clone_record["model"]) == ("stub", "stub")
    assert (source_record["cost"]["total_cost_usd"], clone_record["cost"]["total_cost_usd"]) == (None, None)
    # The stub is a custom model with its own key, and no sign-in reaches these agents.
    assert (source_credential, clone_credential) == ("api_key\n", "api_key\n")
    assert {event["cost_mode"] for event in source_events + clone_events} == {"API_KEY"}
    assert (source_record["cost_mode"], clone_record["cost_mode"]) == ("API_KEY", "API_KEY")
