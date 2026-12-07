from __future__ import annotations

import shlex
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr.agents.agent_release_testing import AgentReleaseContext
from imbue.mngr.agents.agent_release_testing import agent_state_dir
from imbue.mngr.agents.agent_release_testing import marker_path
from imbue.mngr.agents.agent_release_testing import send_expecting_success
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr_claude.testing import AGENT_DESTROY_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import ApiRequestHold
from imbue.mngr_claude.testing import ClaudeReleaseProfile
from imbue.mngr_claude.testing import INTERRUPT_HEAL_ACTIVITY_REASON
from imbue.mngr_claude.testing import RAW_TRANSCRIPT_RELPATH
from imbue.mngr_claude.testing import SESSION_RECORD_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import TURN_PROGRESS_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import claude_release_profile_with_request_hold
from imbue.mngr_claude.testing import commit_project_claude_settings
from imbue.mngr_claude.testing import created_agent
from imbue.mngr_claude.testing import drift_note
from imbue.mngr_claude.testing import held_tool_command
from imbue.mngr_claude.testing import is_queue_operation_carrying
from imbue.mngr_claude.testing import is_stop_hook_summary
from imbue.mngr_claude.testing import read_activity_events
from imbue.mngr_claude.testing import read_session_records
from imbue.mngr_claude.testing import send_keys_to_agent_pane
from imbue.mngr_claude.testing import session_message_text
from imbue.mngr_claude.testing import wait_for_agent_to_stop_running
from imbue.mngr_claude.testing import wait_for_native_session_file
from imbue.mngr_claude.testing import wait_for_session_record
from imbue.mngr_claude.testing import wait_for_turn_to_end

_HEAL_CONSUMER: Final[str] = "stream_transcript.sh _is_interrupt_flushing_queued_prompt"
_INTERRUPT_SENTINEL_PREFIX: Final[str] = "[Request interrupted by user"
_TASK_NOTIFICATION_TAG: Final[str] = "<task-notification>"
_WAKE_SLEEP_SECONDS: Final[int] = 41
_WAKE_PROMPT: Final[str] = (
    f"Use the Bash tool with run_in_background set to true to run exactly: sleep {_WAKE_SLEEP_SECONDS} "
    "-- do not wait for it or check on it, and then reply with just STARTED. "
    "When you are notified that it finished, reply with just DONE."
)
# Past the heal's mtime guard, so only its queued-prompt check decides.
_MARKER_AGE_PAST_HEAL_GUARD_SECONDS: Final[float] = 2.0
_HEAL_TIMEOUT_SECONDS: Final[float] = 30.0
# Several of stream_transcript.sh's poll cycles.
_STREAMER_CYCLES_SECONDS: Final[float] = 5.0


def _is_interrupt_sentinel(record: Mapping[str, Any]) -> bool:
    return record.get("type") == "user" and session_message_text(record).lstrip().startswith(
        _INTERRUPT_SENTINEL_PREFIX
    )


def _is_dequeue(record: Mapping[str, Any]) -> bool:
    return record.get("type") == "queue-operation" and record.get("operation") == "dequeue"


def _has_interrupt_heal_event(ctx: AgentReleaseContext) -> bool:
    return any(event.get("reason") == INTERRUPT_HEAL_ACTIVITY_REASON for event in read_activity_events(ctx))


def _wait_until_marker_is_past_heal_guard(ctx: AgentReleaseContext) -> None:
    marker = marker_path(ctx.host_dir)
    assert poll_until(
        lambda: marker.exists() and time.time() - marker.stat().st_mtime >= _MARKER_AGE_PAST_HEAL_GUARD_SECONDS,
        timeout=SESSION_RECORD_TIMEOUT_SECONDS,
        poll_interval=0.2,
    ), "the active marker went away before it aged past the heal's mtime guard"


def _interrupt_with_a_queued_prompt(
    profile: ClaudeReleaseProfile,
    ctx: AgentReleaseContext,
    agent_name: str,
    hold: ApiRequestHold,
    queued_prompt: str,
    drift: str,
) -> Path:
    """Queue ``queued_prompt`` while the agent is busy, press Esc, and wait until the streamer has read the sentinel."""
    send_expecting_success(profile, ctx, agent_name, queued_prompt)
    session_file = wait_for_native_session_file(ctx)
    wait_for_session_record(
        session_file,
        lambda r: is_queue_operation_carrying(r, "enqueue", hold.token),
        failure=f"the prompt sent while the agent was busy wrote no enqueue record {drift}",
    )
    assert profile.is_reporting_running(ctx.host_dir), (
        "the agent is not RUNNING with a prompt queued, so nothing is tested"
    )
    _wait_until_marker_is_past_heal_guard(ctx)

    send_keys_to_agent_pane(ctx, agent_name, "Escape", is_literal=False)
    assert hold.wait_until_held(timeout=TURN_PROGRESS_TIMEOUT_SECONDS), (
        f"Esc with a prompt queued started no turn for that prompt {drift}; consumer: {_HEAL_CONSUMER}"
    )
    raw_transcript = agent_state_dir(ctx.host_dir) / RAW_TRANSCRIPT_RELPATH
    assert poll_until(
        lambda: any(_is_interrupt_sentinel(record) for record in read_session_records(raw_transcript)),
        timeout=SESSION_RECORD_TIMEOUT_SECONDS,
        poll_interval=0.5,
    ), f"the interrupt sentinel never reached {RAW_TRANSCRIPT_RELPATH} {drift}; consumer: {_HEAL_CONSUMER}"
    return session_file


def _assert_flushed_turn_keeps_reporting_running(profile: ClaudeReleaseProfile, ctx: AgentReleaseContext) -> None:
    """Check over several streamer cycles that the flushed prompt's turn reports RUNNING and is not healed."""
    assert not poll_until(
        lambda: not profile.is_reporting_running(ctx.host_dir) or _has_interrupt_heal_event(ctx),
        timeout=_STREAMER_CYCLES_SECONDS,
        poll_interval=0.2,
    ), (
        f"the agent stopped reporting RUNNING while the flushed prompt's turn ran (interrupt heal event: "
        f"{_has_interrupt_heal_event(ctx)}); consumer: {_HEAL_CONSUMER}"
    )


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_notice_turn_interrupted_before_its_first_reply_stops_reporting_running(tmp_path: Path) -> None:
    """Esc on a turn a background task's notice started, before its first reply, stops the agent reporting RUNNING."""
    reason = ClaudeReleaseProfile().unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    hold = ApiRequestHold(token=_TASK_NOTIFICATION_TAG)
    with claude_release_profile_with_request_hold(hold) as profile:
        ctx = profile.setup(tmp_path)
        agent_name = f"claude-wake-{get_short_random_string()}"
        drift = drift_note(ctx, "the records of a turn a background task's notice starts")
        with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
            send_expecting_success(profile, ctx, agent_name, _WAKE_PROMPT)
            wait_for_turn_to_end(profile, ctx, _WAKE_PROMPT, drift)
            assert hold.wait_until_held(timeout=_WAKE_SLEEP_SECONDS + TURN_PROGRESS_TIMEOUT_SECONDS), (
                f"no turn started on the background task's {_TASK_NOTIFICATION_TAG} {drift}"
            )
            session_file = wait_for_native_session_file(ctx)
            notice = wait_for_session_record(
                session_file,
                lambda r: r.get("type") == "user" and _TASK_NOTIFICATION_TAG in session_message_text(r),
                failure=f"the turn the background task's notice started wrote no user record carrying it {drift}",
            )
            records = read_session_records(session_file)
            notice_index = records.index(notice)
            turn_end_index = max(i for i in range(notice_index) if is_stop_hook_summary(records[i]))
            previous_turn_record = [r for r in records[:turn_end_index] if r.get("type") in ("user", "assistant")][-1]
            assert previous_turn_record.get("type") == "assistant", (
                f"the turn before the notice did not end on a stop_hook_summary right after its reply {drift}; "
                f"consumer: {_HEAL_CONSUMER}"
            )
            records_since_turn_end = records[turn_end_index + 1 : notice_index]
            assert any(_is_dequeue(r) for r in records_since_turn_end) and not any(
                r.get("type") in ("user", "assistant") for r in records_since_turn_end
            ), f"the notice's turn did not start with a dequeue right after the previous turn end {drift}"
            assert profile.is_reporting_running(ctx.host_dir), (
                "the agent is not RUNNING on the notice's turn, so nothing is tested"
            )
            _wait_until_marker_is_past_heal_guard(ctx)

            send_keys_to_agent_pane(ctx, agent_name, "Escape", is_literal=False)
            sentinel = wait_for_session_record(
                session_file,
                _is_interrupt_sentinel,
                failure=f"Esc on the notice's turn wrote no interrupt sentinel {drift}; consumer: {_HEAL_CONSUMER}",
            )
            records = read_session_records(session_file)
            assert not any(
                r.get("type") == "assistant" for r in records[records.index(notice) : records.index(sentinel)]
            ), "the notice's turn replied before Esc, so nothing is tested"
            wait_for_agent_to_stop_running(
                profile,
                ctx,
                timeout=_HEAL_TIMEOUT_SECONDS,
                failure=f"the agent still reports RUNNING {_HEAL_TIMEOUT_SECONDS:.0f}s after Esc interrupted the "
                f"notice's turn before its first reply; consumer: {_HEAL_CONSUMER}",
            )
            assert _has_interrupt_heal_event(ctx), (
                "RUNNING cleared without stream_transcript.sh's interrupt heal, so nothing is tested"
            )


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_interrupt_flushing_a_prompt_queued_during_the_stop_hooks_keeps_reporting_running(
    tmp_path: Path,
) -> None:
    """Esc with a prompt queued during the Stop hooks starts its turn RUNNING, with no turn-end summary before the dequeue."""
    reason = ClaudeReleaseProfile().unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    queued_prompt = f"Reply with just FLUSHED-{get_short_random_string()}."
    hold = ApiRequestHold(token=queued_prompt)
    with claude_release_profile_with_request_hold(hold) as profile:
        ctx = profile.setup(tmp_path)
        held_marker = tmp_path / "turn-end-held"
        hook_release = tmp_path / "turn-end-release"
        hook_relpath = ".claude/hold_first_turn_end.sh"
        (ctx.project_dir / ".claude").mkdir()
        (ctx.project_dir / hook_relpath).write_text(
            f"cat > /dev/null\n[ -e {shlex.quote(str(held_marker))} ] && exit 0\n"
            f"{held_tool_command(held_marker, hook_release)}\n"
        )
        hook_command = f'bash "$CLAUDE_PROJECT_DIR/{hook_relpath}"'
        commit_project_claude_settings(
            ctx.project_dir,
            {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": hook_command}]}]}},
            "Add a Stop hook that holds the first turn end",
        )
        agent_name = f"claude-flush-stop-{get_short_random_string()}"
        drift = drift_note(ctx, "how an interrupt during the Stop hooks flushes a queued prompt")
        with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
            send_expecting_success(profile, ctx, agent_name, "Reply with just OK.")
            assert poll_until(held_marker.exists, timeout=TURN_PROGRESS_TIMEOUT_SECONDS, poll_interval=1.0), (
                "the turn end never ran the Stop hook that holds it"
            )
            session_file = _interrupt_with_a_queued_prompt(profile, ctx, agent_name, hold, queued_prompt, drift)
            _assert_flushed_turn_keeps_reporting_running(profile, ctx)
            records = read_session_records(session_file)
            dequeue_index = max(i for i, r in enumerate(records) if _is_dequeue(r))
            reply_index = max(i for i in range(dequeue_index) if records[i].get("type") == "assistant")
            assert not any(is_stop_hook_summary(r) for r in records[reply_index + 1 : dequeue_index]), (
                f"a stop_hook_summary sits between the reply and the dequeue of a prompt an interrupt during the Stop "
                f"hooks flushed {drift}; consumer: {_HEAL_CONSUMER}, which reads such a summary as a turn end"
            )

            hook_release.touch()
            hold.release()
            wait_for_turn_to_end(profile, ctx, queued_prompt, drift)
            assert not _has_interrupt_heal_event(ctx), (
                f"the interrupt heal ran on a flushed turn; consumer: {_HEAL_CONSUMER}"
            )
