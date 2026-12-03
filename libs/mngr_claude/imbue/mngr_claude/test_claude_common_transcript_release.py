from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr.agents.agent_release_testing import agent_state_dir
from imbue.mngr.agents.agent_release_testing import count_user_steps_containing
from imbue.mngr.agents.agent_release_testing import is_step_from
from imbue.mngr.agents.agent_release_testing import send_expecting_success
from imbue.mngr.agents.agent_release_testing import step_message
from imbue.mngr.agents.agent_release_testing import wait_for_records
from imbue.mngr.hosts.tmux import LONG_MESSAGE_THRESHOLD
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr_claude.resources.common_transcript_convert import thinking_block_kind
from imbue.mngr_claude.resources.common_transcript_convert import unwrap_pasted_content
from imbue.mngr_claude.testing import AGENT_DESTROY_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import ClaudeReleaseProfile
from imbue.mngr_claude.testing import LocalLoginClaudeProfile
from imbue.mngr_claude.testing import RAW_TRANSCRIPT_RELPATH
from imbue.mngr_claude.testing import TURN_PROGRESS_TIMEOUT_SECONDS
from imbue.mngr_claude.testing import content_text
from imbue.mngr_claude.testing import created_agent
from imbue.mngr_claude.testing import drift_note
from imbue.mngr_claude.testing import read_session_records
from imbue.mngr_claude.testing import session_message_text
from imbue.mngr_claude.testing import start_held_tool_call
from imbue.mngr_claude.testing import wait_for_native_session_file
from imbue.mngr_claude.testing import wait_for_turn_to_end

_GROUPING_CONSUMER: Final[str] = (
    "common_transcript_convert._group_assistant_records, which builds one step per message.id"
)
_METRICS_CONSUMER: Final[str] = (
    "common_transcript_convert._build_metrics, which reads usage.output_tokens as the step's completion_tokens"
)
_FAN_OUT_PROMPT: Final[str] = (
    "In a single reply, first write the word PLANNING, then call the Bash tool twice in parallel: one call "
    "runs exactly `echo FANOUT-ONE` and the other runs exactly `echo FANOUT-TWO`. After both finish, reply "
    "with just DONE."
)


def _agent_steps_for(common_records: Sequence[Mapping[str, Any]], message_id: str) -> list[Mapping[str, Any]]:
    return [
        record
        for record in common_records
        if is_step_from(record, "agent") and (record.get("extra") or {}).get("message_id") == message_id
    ]


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_response_written_over_several_lines_becomes_one_agent_step(tmp_path: Path) -> None:
    """A response claude writes over several assistant lines reaches the common transcript as one agent step.

    Pins how claude writes one API response: assistant records, one per content block, that share a
    ``message.id`` and each repeat the response's ``usage``, whose ``output_tokens`` is an integer.
    """
    profile = ClaudeReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    agent_name = f"claude-fanout-{get_short_random_string()}"
    drift = drift_note(ctx, "the assistant records of one response")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        send_expecting_success(profile, ctx, agent_name, _FAN_OUT_PROMPT)
        wait_for_turn_to_end(profile, ctx, _FAN_OUT_PROMPT, drift)

        lines_by_message_id: dict[str, list[dict[str, Any]]] = {}
        for record in read_session_records(wait_for_native_session_file(ctx)):
            message_id = (record.get("message") or {}).get("id")
            if record.get("type") == "assistant" and isinstance(message_id, str) and message_id:
                lines_by_message_id.setdefault(message_id, []).append(record)
        fanned_out_lines_by_message_id = {
            message_id: lines for message_id, lines in lines_by_message_id.items() if len(lines) > 1
        }
        assert fanned_out_lines_by_message_id, (
            f"no response to a prompt asking for text and two tool calls in one reply was written over more than one "
            f"assistant record sharing a message.id {drift}, or the model answered in separate replies; "
            f"consumer: {_GROUPING_CONSUMER}"
        )
        for message_id, lines in fanned_out_lines_by_message_id.items():
            usages = [line["message"].get("usage") for line in lines]
            assert all(isinstance(usage, dict) for usage in usages) and all(u == usages[0] for u in usages), (
                f"the {len(lines)} assistant records of response {message_id} do not each carry the same "
                f"message.usage {drift}; consumer: {_GROUPING_CONSUMER}, which reads one usage per response"
            )
            assert isinstance(usages[0].get("output_tokens"), int), (
                f"response {message_id}'s message.usage has no integer output_tokens (keys: {sorted(usages[0])}) "
                f"{drift}; consumer: {_METRICS_CONSUMER}"
            )

        common_records = wait_for_records(
            ctx.host_dir,
            profile.common_transcript_subdir,
            lambda rs: all(_agent_steps_for(rs, message_id) for message_id in fanned_out_lines_by_message_id),
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            description=f"the fanned-out responses never all reached the common transcript as agent steps {drift}; "
            f"consumer: {_GROUPING_CONSUMER}",
        )
        for message_id, lines in fanned_out_lines_by_message_id.items():
            steps = _agent_steps_for(common_records, message_id)
            assert len(steps) == 1, (
                f"response {message_id}, written over {len(lines)} assistant records, became {len(steps)} agent steps, "
                f"not one {drift}; consumer: {_GROUPING_CONSUMER}"
            )


_TOOL_RESULT_CONSUMER: Final[str] = "common_transcript_convert._build_user_records (tool_result to observation)"


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_failed_tool_call_reaches_the_common_transcript_as_an_error(tmp_path: Path) -> None:
    """A Bash call that exits non-zero reaches the common transcript as an error observation carrying its output.

    Pins the tool_result block the converter reads for it: ``tool_use_id`` naming the call,
    ``is_error`` true, and ``content`` as a string or text blocks carrying the output.
    """
    profile = ClaudeReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    agent_name = f"claude-toolerror-{get_short_random_string()}"
    token = f"TOOLFAIL-{get_short_random_string()}"
    drift = drift_note(ctx, "the tool_result block")
    prompt = f"Use the Bash tool to run exactly: echo {token} && exit 3. Then reply with just DONE."
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        send_expecting_success(profile, ctx, agent_name, prompt)
        wait_for_turn_to_end(profile, ctx, prompt, drift)

        records = read_session_records(wait_for_native_session_file(ctx))
        bash_call_ids = [
            block["id"]
            for record in records
            if record.get("type") == "assistant"
            for block in (record.get("message") or {}).get("content") or []
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Bash"
        ]
        results = [
            block
            for record in records
            if record.get("type") == "user" and isinstance((record.get("message") or {}).get("content"), list)
            for block in record["message"]["content"]
            if isinstance(block, dict)
            and block.get("type") == "tool_result"
            and block.get("tool_use_id") in bash_call_ids
        ]
        assert bash_call_ids and results, (
            f"no tool_result block names the Bash call's id {drift}; calls: {bash_call_ids}; "
            f"consumer: {_TOOL_RESULT_CONSUMER}"
        )
        failed = [block for block in results if token in content_text(block.get("content"))]
        assert failed and failed[0].get("is_error") is True, (
            f"the failed Bash call's tool_result does not carry is_error true and its output as content "
            f"({[(b.get('is_error'), type(b.get('content')).__name__) for b in results]}) {drift}; "
            f"consumer: {_TOOL_RESULT_CONSUMER}"
        )
        call_id = failed[0]["tool_use_id"]

        def error_observation(common_records: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
            for record in common_records:
                if record.get("type") != "observation":
                    continue
                for result in record.get("results") or []:
                    if result.get("source_call_id") == call_id:
                        return result
            return None

        common_records = wait_for_records(
            ctx.host_dir,
            profile.common_transcript_subdir,
            lambda rs: error_observation(rs) is not None,
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            description=f"the failed Bash call's result never reached the common transcript {drift}; "
            f"consumer: {_TOOL_RESULT_CONSUMER}",
        )
        observation = error_observation(common_records)
        assert observation is not None
        extra = observation.get("extra") or {}
        assert (
            extra.get("is_error") is True
            and extra.get("tool_name") == "Bash"
            and token in str(observation.get("content"))
        ), (
            f"the failed Bash call reached the common transcript as {observation}, not an error result from Bash "
            f"carrying its output {drift}; consumer: {_TOOL_RESULT_CONSUMER}"
        )


_PASTE_CONSUMER: Final[str] = (
    "common_transcript_convert.unwrap_pasted_content, which leaves a user step reading as the message was sent"
)
_PASTE_FILLER_LINE: Final[str] = "The quick brown fox jumps over the lazy dog."


def _message_delivered_as_a_paste(token: str) -> str:
    message = "\n".join([f"Remember this exact value: {token}. Reply with just OK.", *[_PASTE_FILLER_LINE] * 40])
    assert len(message) >= LONG_MESSAGE_THRESHOLD
    return message


def _ends_of(texts: Sequence[str]) -> list[tuple[str, str]]:
    return [(text[:80], text[-80:]) for text in texts]


def _wait_for_user_steps_carrying(host_dir: Path, subdir: str, token: str, drift: str) -> list[str]:
    common_records = wait_for_records(
        host_dir,
        subdir,
        lambda rs: count_user_steps_containing(rs, token) >= 1,
        timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
        description=f"the pasted message carrying {token} never reached the common transcript as a user step {drift}; "
        f"consumer: {_PASTE_CONSUMER}",
    )
    return [step_message(r) for r in common_records if is_step_from(r, "user") and token in step_message(r)]


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_message_delivered_as_a_paste_becomes_a_user_step_reading_as_sent(tmp_path: Path) -> None:
    """A message long enough that mngr pastes it becomes a user step reading exactly as sent, idle or mid-turn.

    Pins how claude records a large paste in a user record: verbatim, or inside the
    ``<pasted_content id="...">`` pair the converter removes.
    """
    profile = LocalLoginClaudeProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    agent_name = f"claude-paste-{get_short_random_string()}"
    subdir = profile.common_transcript_subdir
    drift = drift_note(ctx, "the user record of a pasted message")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        idle_token = f"PASTEIDLE-{get_short_random_string()}"
        idle_message = _message_delivered_as_a_paste(idle_token)
        send_expecting_success(profile, ctx, agent_name, idle_message)
        idle_steps = _wait_for_user_steps_carrying(ctx.host_dir, subdir, idle_token, drift)

        recorded = [
            session_message_text(record)
            for record in read_session_records(agent_state_dir(ctx.host_dir) / RAW_TRANSCRIPT_RELPATH)
            if record.get("type") == "user" and idle_token in session_message_text(record)
        ]
        assert len(recorded) == 1 and unwrap_pasted_content(recorded[0]) == idle_message, (
            f"claude recorded the pasted message as {_ends_of(recorded)}, which is "
            f"neither the message nor the message inside one <pasted_content> pair {drift}; "
            f"consumer: {_PASTE_CONSUMER}"
        )
        assert idle_steps == [idle_message], (
            f"the pasted message became user steps {_ends_of(idle_steps)}, not one "
            f"reading as sent {drift}; consumer: {_PASTE_CONSUMER}"
        )

        release = start_held_tool_call(profile, ctx, agent_name, tmp_path / "held-tool-started")
        busy_token = f"PASTEBUSY-{get_short_random_string()}"
        busy_message = _message_delivered_as_a_paste(busy_token)
        send_expecting_success(profile, ctx, agent_name, busy_message)
        release.touch()
        busy_steps = _wait_for_user_steps_carrying(ctx.host_dir, subdir, busy_token, drift)
        assert busy_steps == [busy_message], (
            f"the message pasted while a turn was running became user steps "
            f"{_ends_of(busy_steps)}, not one reading as sent {drift}; "
            f"consumer: {_PASTE_CONSUMER}"
        )


_SESSION_ID_CONSUMER: Final[str] = (
    "common_transcript_convert._build_agent_step (extra.harness_session_id), which minds_evals joins to the "
    "x-claude-code-session-id header a proxy records"
)


@pytest.mark.release
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_agent_steps_carry_the_session_id_claude_reports(tmp_path: Path) -> None:
    """Every agent step carries, as ``extra.harness_session_id``, the session id claude reports to its hooks.

    Pins the ``sessionId`` claude writes on each assistant record of its session file.
    """
    profile = ClaudeReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    agent_name = f"claude-sessionid-{get_short_random_string()}"
    drift = drift_note(ctx, "the sessionId on assistant records")
    prompt = "Reply with just OK."
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        send_expecting_success(profile, ctx, agent_name, prompt)
        wait_for_turn_to_end(profile, ctx, prompt, drift)
        session_id = (agent_state_dir(ctx.host_dir) / "claude_session_id").read_text().strip()

        common_records = wait_for_records(
            ctx.host_dir,
            profile.common_transcript_subdir,
            lambda rs: any(is_step_from(r, "agent") for r in rs),
            timeout=TURN_PROGRESS_TIMEOUT_SECONDS,
            description=f"no agent step reached the common transcript {drift}",
        )
        stamped = [
            (r.get("extra") or {}).get("harness_session_id") for r in common_records if is_step_from(r, "agent")
        ]
        assert session_id and stamped and all(value == session_id for value in stamped), (
            f"agent steps carry harness_session_id {stamped}, not the session id {session_id!r} claude reported "
            f"{drift}; consumer: {_SESSION_ID_CONSUMER}"
        )


_SIGNATURE_CONSUMER: Final[str] = (
    "common_transcript_convert.thinking_block_kind, which reads a thinking block's signature (field 2 > 1 > 8 "
    "is the block kind) so that a progress update becomes the step's message rather than its reasoning"
)
# The block kinds a Claude 5 thinking signature is known to carry: a progress update and reasoning.
_KNOWN_THINKING_BLOCK_KINDS: Final[frozenset[bytes]] = frozenset({b"narration", b"thinking"})
_THINKING_PROMPT: Final[str] = (
    "Think it through carefully before you answer: which is larger, 17 * 23 or 19 * 21? Then use the Bash tool "
    "to run exactly `echo <the larger product>`, and reply with just DONE."
)


class _ThinkingClaudeReleaseProfile(ClaudeReleaseProfile):
    """Opus 5.5, the model the chat runs, where progress updates are written; Haiku 5.5 writes none."""

    model = "claude-opus-5-5"


@pytest.mark.release
@pytest.mark.flaky
@pytest.mark.harness_internals(harness="claude")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(1500)
def test_claude_thinking_signatures_carry_the_block_kind(tmp_path: Path) -> None:
    """Every thinking block claude records carries its block kind where the converter reads it.

    Pins the signature layout a progress update is told apart by: a base64 protobuf message whose
    field 2 > field 1 > field 8 is ``narration`` for a progress update and ``thinking`` for reasoning.
    Whether the model writes a progress update is its own choice, so the test pins the layout on
    whatever thinking blocks the turn has rather than waiting for an update.
    """
    profile = _ThinkingClaudeReleaseProfile()
    reason = profile.unavailable_reason()
    if reason is not None:
        pytest.skip(reason)

    ctx = profile.setup(tmp_path)
    agent_name = f"claude-thinking-{get_short_random_string()}"
    drift = drift_note(ctx, "the thinking block signature")
    with created_agent(profile, ctx, agent_name, destroy_timeout=AGENT_DESTROY_TIMEOUT_SECONDS):
        send_expecting_success(profile, ctx, agent_name, _THINKING_PROMPT)
        wait_for_turn_to_end(profile, ctx, _THINKING_PROMPT, drift)

        thinking_blocks = [
            block
            for record in read_session_records(wait_for_native_session_file(ctx))
            if record.get("type") == "assistant"
            for block in (record.get("message") or {}).get("content") or []
            if isinstance(block, dict) and block.get("type") == "thinking"
        ]
        assert thinking_blocks, (
            f"a turn asked to think before answering recorded no thinking block {drift}; consumer: {_SIGNATURE_CONSUMER}"
        )
        kinds = [thinking_block_kind(block) for block in thinking_blocks]
        assert all(kind in _KNOWN_THINKING_BLOCK_KINDS for kind in kinds), (
            f"thinking block signatures decode to the kinds {kinds}, not only {sorted(_KNOWN_THINKING_BLOCK_KINDS)} "
            f"{drift}; consumer: {_SIGNATURE_CONSUMER}"
        )
