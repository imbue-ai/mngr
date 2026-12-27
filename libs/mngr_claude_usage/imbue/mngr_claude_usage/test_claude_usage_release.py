from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final

import pytest
from pydantic import ValidationError

from imbue.mngr.agents.agent_release_testing import AgentReleaseContext
from imbue.mngr.agents.agent_release_testing import agent_state_dir
from imbue.mngr.agents.agent_release_testing import send_expecting_success
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr_claude.claude_config import get_managed_settings_path
from imbue.mngr_claude.testing import AGENT_DESTROY_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import ClaudeReleaseProfile
from imbue.mngr_claude.testing import append_project_settings
from imbue.mngr_claude.testing import build_payload_saving_command
from imbue.mngr_claude.testing import commit_project_claude_settings
from imbue.mngr_claude.testing import created_agent
from imbue.mngr_claude.testing import drift_note
from imbue.mngr_claude.testing import read_saved_payloads
from imbue.mngr_claude.testing import read_session_records
from imbue.mngr_claude.testing import wait_for_turn_to_end
from imbue.mngr_claude_usage.plugin import _stable_shim_path
from imbue.mngr_usage.data_types import CostSnapshot

_PAYLOAD_TIMEOUT_SECONDS: Final[float] = 90.0
_USAGE_TIMEOUT_SECONDS: Final[float] = 120.0
_USAGE_COMMAND_TIMEOUT_SECONDS: Final[float] = 120.0
_EVENTS_TAIL_LINES: Final[int] = 5
_TURN_PROMPT: Final[str] = "Reply with just OK."
_CLAUDE_USAGE_SOURCE: Final[str] = "claude"
_USER_STATUSLINE_CMD_RELPATH: Final[str] = "commands/user_statusline_cmd"
_USAGE_EVENTS_RELPATH: Final[str] = "events/claude/usage/events.jsonl"
_WRITER_CONSUMER: Final[str] = "claude_usage_writer.sh's session_id and cost reads"
_READER_CONSUMERS: Final[str] = (
    "mngr_usage.api._parse_usage_event, _cost_from_event, _walk_agent_events and _classify_process"
)
_SETTINGS_SOURCES_CONSUMERS: Final[str] = (
    "ClaudeCoreAgent.read_settings_sources, mngr_claude.claude_config.parse_settings_sources "
    "and mngr_claude_usage.plugin._find_user_statusline"
)
_GET_SETTINGS_DRIFT_SUBJECT: Final[str] = "claude's get_settings answer"


def _total_cost_usd(payload: Mapping[str, Any]) -> float:
    cost = payload.get("cost")
    value = cost.get("total_cost_usd") if isinstance(cost, dict) else None
    return float(value) if isinstance(value, (int, float)) else 0.0


def _run_usage(
    profile: ClaudeReleaseProfile, ctx: AgentReleaseContext, agent_name: str
) -> subprocess.CompletedProcess[str]:
    return profile.run_mngr(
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


def _events_tail(ctx: AgentReleaseContext) -> str:
    events_path = agent_state_dir(ctx.host_dir) / _USAGE_EVENTS_RELPATH
    if not events_path.exists():
        return f"({_USAGE_EVENTS_RELPATH} does not exist)"
    return "\n".join(events_path.read_text().splitlines()[-_EVENTS_TAIL_LINES:])


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_statusline_cost_reaches_mngr_usage_as_api_spend(tmp_path: Path) -> None:
    """``mngr usage`` reports an API-key agent's turn as API spend equal to the cost claude gave its statusline.

    Pins the statusline stdin fields claude_usage_writer.sh reads: ``session_id``, ``cost`` and ``rate_limits``.
    """
    profile = ClaudeReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    dump_dir = tmp_path / "statusline-payloads"
    dump_dir.mkdir()
    statusline_command = f"{build_payload_saving_command(dump_dir)}; echo mngr-usage-probe"
    commit_project_claude_settings(
        ctx.project_dir,
        {"statusLine": {"type": "command", "command": statusline_command}},
        "Add a statusLine that saves its stdin",
    )
    agent_name = f"claude-usage-{get_short_random_string()}"
    drift = drift_note(ctx, "the statusline payload")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        state_dir = agent_state_dir(ctx.host_dir)
        assert (state_dir / _USER_STATUSLINE_CMD_RELPATH).read_text() == statusline_command, (
            "mngr did not capture the project's statusLine command as the shim's chained user command "
            f"{drift_note(ctx, _GET_SETTINGS_DRIFT_SUBJECT)}; consumers: {_SETTINGS_SOURCES_CONSUMERS}"
        )

        send_expecting_success(profile, ctx, agent_name, _TURN_PROMPT)
        wait_for_turn_to_end(profile, ctx, _TURN_PROMPT, drift)
        session_id = (state_dir / "claude_session_id").read_text().strip()

        def session_payloads() -> list[dict[str, Any]]:
            return [payload for payload in read_saved_payloads(dump_dir) if payload.get("session_id") == session_id]

        assert poll_until(
            lambda: any(_total_cost_usd(payload) > 0 for payload in session_payloads()),
            timeout=_PAYLOAD_TIMEOUT_SECONDS,
            poll_interval=2.0,
        ), (
            f"no statusline payload carries the agent's session_id {session_id} and a positive cost.total_cost_usd "
            f"{drift}; session_ids seen: {sorted({str(p.get('session_id')) for p in read_saved_payloads(dump_dir)})}; "
            f"keys seen: {sorted({k for p in read_saved_payloads(dump_dir) for k in p})}; consumer: {_WRITER_CONSUMER}"
        )
        for cost in [payload["cost"] for payload in session_payloads() if isinstance(payload.get("cost"), dict)]:
            try:
                CostSnapshot.model_validate(cost)
            except ValidationError as error:
                pytest.fail(
                    f"the statusline payload's cost no longer validates as CostSnapshot {drift}: {error}; "
                    "consumer: mngr_usage.api._cost_from_event, which drops the whole cost block with only a debug "
                    "log, so mngr usage shows no spend"
                )
        assert not any(payload.get("rate_limits") for payload in session_payloads()), (
            f"the statusline payload carries rate_limits under an ANTHROPIC_API_KEY login {drift}; "
            "consumer: mngr_usage.api._classify_process, which then files real API spend as SUBSCRIPTION (imputed)"
        )

        last_view: dict[str, Any] = {}

        def usage_reports_the_session_cost() -> bool:
            expected = max(_total_cost_usd(payload) for payload in session_payloads())
            result = _run_usage(profile, ctx, agent_name)
            assert result.returncode == 0, f"mngr usage failed:\n{result.stdout}\n{result.stderr}"
            view = json.loads(result.stdout.strip().splitlines()[-1])
            last_view["view"] = view
            last_view["expected"] = expected
            for source in view.get("sources", []):
                if source.get("source") != _CLAUDE_USAGE_SOURCE:
                    continue
                records = [s for s in source.get("sessions", []) if s.get("session_id") == session_id]
                return (
                    len(records) == 1
                    and records[0]["cost"]["total_cost_usd"] == pytest.approx(expected)
                    and source["api_cost"]["total_cost_usd"] == pytest.approx(expected)
                )
            return False

        assert poll_until(usage_reports_the_session_cost, timeout=_USAGE_TIMEOUT_SECONDS, poll_interval=5.0), (
            f"mngr usage does not report session {session_id} once, as API spend at the statusline's "
            f"cost.total_cost_usd of {last_view.get('expected')}, although the raw statusline checks passed {drift}; "
            f"last view: {last_view.get('view')}; usage events tail:\n{_events_tail(ctx)}\n"
            f"consumers: {_WRITER_CONSUMER}, {_READER_CONSUMERS}, "
            "and claude honouring the managed --settings file's statusLine over the project's"
        )


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_usage_is_recorded_in_a_worktree_whose_main_checkout_sets_a_local_statusline(tmp_path: Path) -> None:
    """An isolated agent in a git worktree records usage under a statusLine in the main checkout's settings.local.json.

    Pins claude's ``get_settings`` answer listing that statusLine for the worktree, and the ``--settings`` file's
    statusLine outranking it.
    """
    profile = ClaudeReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    append_project_settings(ctx, "\n[agent_types.claude]\nisolate_local_config_dir = true\n")
    dump_dir = tmp_path / "statusline-payloads"
    dump_dir.mkdir()
    statusline_command = f"{build_payload_saving_command(dump_dir)}; echo mngr-usage-probe"
    main_checkout_claude_dir = ctx.project_dir / ".claude"
    main_checkout_claude_dir.mkdir(exist_ok=True)
    (main_checkout_claude_dir / "settings.local.json").write_text(
        json.dumps({"statusLine": {"type": "command", "command": statusline_command}})
    )
    agent_name = f"claude-usage-{get_short_random_string()}"
    drift = drift_note(ctx, f"{_GET_SETTINGS_DRIFT_SUBJECT} or the precedence of its --settings file")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        state_dir = agent_state_dir(ctx.host_dir)
        work_dir = Path(json.loads((state_dir / "data.json").read_text())["work_dir"])
        assert (work_dir / ".git").is_file(), (
            f"the agent's work dir {work_dir} is not a git worktree, so its claude does not read the "
            f"settings.local.json of the main checkout {ctx.project_dir}"
        )
        assert (state_dir / _USER_STATUSLINE_CMD_RELPATH).read_text() == statusline_command, (
            "mngr did not capture the statusLine command of the main checkout's settings.local.json as the shim's "
            f"chained user command {drift}; consumers: {_SETTINGS_SOURCES_CONSUMERS}"
        )
        managed_statusline = json.loads(get_managed_settings_path(state_dir).read_text()).get("statusLine", {})
        shim_path = _stable_shim_path(ctx.host_dir)
        assert Path(str(managed_statusline.get("command"))).resolve() == shim_path.resolve(), (
            f"the statusLine of the managed --settings file does not run the usage shim {shim_path}: "
            f"{managed_statusline}; consumers: ClaudeCoreAgent.is_managed_settings_file_loaded and "
            "mngr_claude_usage.plugin.on_after_provisioning"
        )

        send_expecting_success(profile, ctx, agent_name, _TURN_PROMPT)
        wait_for_turn_to_end(profile, ctx, _TURN_PROMPT, drift)
        session_id = (state_dir / "claude_session_id").read_text().strip()
        events_path = state_dir / _USAGE_EVENTS_RELPATH

        def is_session_usage_recorded() -> bool:
            return events_path.exists() and any(
                event.get("session_id") == session_id for event in read_session_records(events_path)
            )

        assert poll_until(is_session_usage_recorded, timeout=_USAGE_TIMEOUT_SECONDS, poll_interval=2.0), (
            f"no usage event carries the agent's session_id {session_id}, so claude did not render the usage shim "
            f"from the managed --settings file {drift}; usage events tail:\n{_events_tail(ctx)}\n"
            f"consumers: {_SETTINGS_SOURCES_CONSUMERS}, and claude_statusline.sh"
        )
        assert poll_until(
            lambda: any(payload.get("session_id") == session_id for payload in read_saved_payloads(dump_dir)),
            timeout=_PAYLOAD_TIMEOUT_SECONDS,
            poll_interval=2.0,
        ), (
            f"the main checkout's statusLine command received no payload for session {session_id} {drift}; "
            f"session_ids seen: {sorted({str(p.get('session_id')) for p in read_saved_payloads(dump_dir)})}; "
            "consumer: claude_statusline.sh, which replays each payload to the command in "
            f"{_USER_STATUSLINE_CMD_RELPATH}"
        )
