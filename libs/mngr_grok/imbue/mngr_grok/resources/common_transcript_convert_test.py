import json
import logging
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr.agents.common_transcript_records import validate_common_transcript_record
from imbue.mngr_grok.resources import common_transcript_convert as convert_module
from imbue.mngr_grok.resources.testing import BACKGROUND_SUBAGENT_FOLLOW_UP_TEXT
from imbue.mngr_grok.resources.testing import SESSION_FIXTURE_NAMES
from imbue.mngr_grok.resources.testing import describe_common_record
from imbue.mngr_grok.resources.testing import find_fixture_id
from imbue.mngr_grok.resources.testing import read_raw_transcript_entries
from imbue.mngr_grok.resources.testing import read_session_fixture
from imbue.mngr_grok.resources.testing import render_jsonl
from imbue.mngr_grok.resources.testing import replay_session_fixture

_AGENT_ID: Final[str] = "agent-0a1b"
_ROOT: Final[str] = "0199aaaa-0000-7000-8000-00000000000a"
_CHILD: Final[str] = "0199aaaa-0000-7000-8000-00000000000c"
_PROMPT: Final[str] = "0199aaaa-0000-7000-8000-000000000001"
_READ_AT: Final[str] = "2026-12-04T10:15:33.799094000Z"
_HOOK_TIMESTAMP: Final[str] = "2026-12-04T10:15:34.269441000Z"
_FOLLOW_UP_STEP: Final[str] = f"R system {BACKGROUND_SUBAGENT_FOLLOW_UP_TEXT!r}"

# What each captured scenario converts to when a pass follows every step: one line per step, in emission order.
_EXPECTED_STEPS_BY_SCENARIO: Final[Mapping[str, tuple[str, ...]]] = {
    "bgshell": (
        "R user 'BGTEST run something in the background' prompt_id=p1",
        "R agent '' call:Shell",
        "R result:Shell",
        "R agent 'STUB_REPLY k=3: tool finished' prompt_id=p1 finish_reason=end_turn",
        "R agent 'STUB_WAKE_REPLY k=5: acknowledged background completion' prompt_id=wake1 finish_reason=end_turn",
    ),
    "bgsubagent": (
        "R user 'SUBAGENTBG delegate in the background' prompt_id=p1",
        "R agent '' call:Task",
        "R result:Task->C1",
        "C1<R user 'say hi from the subagent'",
        "R agent 'STUB_REPLY k=4: tool finished' prompt_id=p1 finish_reason=end_turn",
        "C1<R agent 'STUB_CHILD_REPLY k=3: w1 w2 w3 w4 w5 w6 w7 w8 w9' finish_reason=success",
        _FOLLOW_UP_STEP,
        "R agent 'STUB_WAKE_REPLY k=6: acknowledged background completion' prompt_id=wake1 finish_reason=end_turn",
    ),
    "bgsubagent_busy_root": (
        "R user 'SUBAGENTBG delegate in the background' prompt_id=p1",
        "R agent '' call:Task",
        "R result:Task->C1",
        "C1<R user 'say hi from the subagent'",
        "R agent 'STUB_REPLY k=3: tool finished' prompt_id=p1 finish_reason=end_turn",
        "R user 'SLOWTEST second turn while the child runs' prompt_id=p2",
        "C1<R agent 'STUB_CHILD_REPLY k=4: w1 w2 w3 w4 w5 w6 w7 w8 w9' finish_reason=success",
        "R agent 'STUB_SLOW_REPLY k=6: w1 w2 w3 w4 w5 w6 w7 w8 w9' prompt_id=p2 finish_reason=end_turn",
        _FOLLOW_UP_STEP,
        "R agent 'STUB_WAKE_REPLY k=8: acknowledged background completion' prompt_id=wake1 finish_reason=end_turn",
    ),
    "cancel_before_reply": (
        "R user 'HOLDTEST nothing arrives before the cancel' prompt_id=p1",
        "R agent '' prompt_id=p1 finish_reason=user_interrupt",
        "R user 'hello after the dropped prompt' prompt_id=p2",
        "R agent 'STUB_REPLY k=3: OK' prompt_id=p2 finish_reason=end_turn",
    ),
    "clone": (
        "R user 'What was the exact secret I asked you to remember earlier? Reply with just the secret.' prompt_id=p1",
        "R agent 'STUB_RECALL: SECRET-clone1' prompt_id=p1 finish_reason=end_turn",
        "R user 'hello after the second resume' prompt_id=p2",
        "R agent 'STUB_REPLY k=3: OK' prompt_id=p2 finish_reason=end_turn",
    ),
    "compact_resume": (
        "R user 'hello before the compaction' prompt_id=p1",
        "R agent 'STUB_REPLY k=2: OK' prompt_id=p1 finish_reason=end_turn",
        "R user 'TOOLTEST tool before the compaction' prompt_id=p2",
        "R agent '' call:Shell",
        "R result:Shell",
        "R agent 'STUB_REPLY k=5: tool finished' prompt_id=p2 finish_reason=end_turn",
        "R system 'Context compaction performed' prompt_id=compact1 trigger=manual",
        "R system 'TOOLTEST tool before the compaction'",
        "R user 'hello after the compaction' prompt_id=p3",
        "R agent 'STUB_REPLY k=9: OK' prompt_id=p3 finish_reason=end_turn",
        "R user 'hello after the resume' prompt_id=p4",
        "R agent 'STUB_REPLY k=11: OK' prompt_id=p4 finish_reason=end_turn",
    ),
    "failed_turn": (
        'R user "ERRTEST this turn\'s model request fails" prompt_id=p1',
        "R agent '' prompt_id=p1 finish_reason=invalid_request",
        "R user 'hello after the failure' prompt_id=p2",
        "R agent 'STUB_REPLY k=2: OK' prompt_id=p2 finish_reason=end_turn",
    ),
    "failed_wake": (
        "R user 'BGTEST run something in the background' prompt_id=p1",
        "R agent '' call:Shell",
        "R result:Shell",
        "R agent 'STUB_REPLY k=3: tool finished' prompt_id=p1 finish_reason=end_turn",
        "R agent '' prompt_id=wake1 finish_reason=invalid_request",
    ),
    "fg_subagent": (
        "R user 'hello before the tools' prompt_id=p1",
        "R agent 'STUB_REPLY k=2: OK' prompt_id=p1 finish_reason=end_turn",
        "R user 'TOOLTEST first tool turn' prompt_id=p2",
        "R agent '' call:Shell",
        "R result:Shell",
        "R agent 'STUB_REPLY k=5: tool finished' prompt_id=p2 finish_reason=end_turn",
        "R user 'TOOLTEST second tool turn' prompt_id=p3",
        "R agent '' call:Shell",
        "R result:Shell",
        "R agent 'STUB_REPLY k=9: tool finished' prompt_id=p3 finish_reason=end_turn",
        "R user 'SUBAGENTFG delegate in the foreground' prompt_id=p4",
        "R agent '' call:Task",
        "C1<R user 'say hi from the subagent'",
        "C1<R agent 'STUB_CHILD_REPLY k=12: hi from the subagent' finish_reason=success",
        "R result:Task->C1",
        "R agent 'STUB_REPLY k=13: tool finished' prompt_id=p4 finish_reason=end_turn",
        "R user 'hello after the resume' prompt_id=p5",
        "R agent 'STUB_REPLY k=15: OK' prompt_id=p5 finish_reason=end_turn",
    ),
    "interrupt": (
        "R user 'SLOWTEST stream slowly then get cancelled' prompt_id=p1",
        "R agent 'STUB_SLOW_REPLY k=2: w1' prompt_id=p1 finish_reason=user_interrupt",
        "R user 'SLOWTOOL run a slow tool then get cancelled' prompt_id=p2",
        "R agent '' call:Shell",
        "R agent '' prompt_id=p2 finish_reason=user_interrupt",
        "R user 'hello after the cancels' prompt_id=p3",
        "R agent 'STUB_REPLY k=4: OK' prompt_id=p3 finish_reason=end_turn",
    ),
    "kill_resume": (
        "R user 'hello before the kill' prompt_id=p1",
        "R agent 'STUB_REPLY k=2: OK' prompt_id=p1 finish_reason=end_turn",
        "R user 'SLOWTEST killed mid reply' prompt_id=p2",
        "R agent 'STUB_SLOW_REPLY k=4: w1 w2'",
        "R user 'hello after the kill' prompt_id=p3",
        "R agent 'STUB_REPLY k=5: OK' prompt_id=p3 finish_reason=end_turn",
    ),
    "narrated_tools": (
        "R user 'SLOWTOOL NARRATETEST run a slow tool' prompt_id=p1",
        "R agent '' call:Shell",
        "R agent 'STUB_NARRATION before the tool' text_of:call_stub_2",
        "R result:Shell",
        "R agent 'STUB_REPLY k=3: tool finished' prompt_id=p1 finish_reason=end_turn",
        "R user 'AWAITTASK NARRATETEST wait on a background command' prompt_id=p2",
        "R agent '' call:Shell",
        "R result:Shell",
        "R agent 'STUB_NARRATION before the tool' text_of:call_stub_5",
        "R agent '' call:Await",
        "R agent 'STUB_NARRATION before the tool' text_of:call_stub_6",
        "R result:Await",
        "R agent 'STUB_REPLY k=7: tool finished' prompt_id=p2 finish_reason=end_turn",
        "R user 'TOOLTEST NARRATETEST run a quick tool' prompt_id=p3",
        "R agent '' call:Shell",
        "R result:Shell",
        "R agent 'STUB_NARRATION before the tool' text_of:call_stub_10",
        "R agent 'STUB_REPLY k=11: tool finished' prompt_id=p3 finish_reason=end_turn",
    ),
    "new_session": (
        "R user 'hello first root' prompt_id=p1",
        "R agent 'STUB_REPLY k=2: OK' prompt_id=p1 finish_reason=end_turn",
        "R2 user 'hello second root' prompt_id=p2",
        "R2 agent 'STUB_REPLY k=5: OK' prompt_id=p2 finish_reason=end_turn",
        "R user 'hello first root again' prompt_id=p3",
        "R agent 'STUB_REPLY k=7: OK' prompt_id=p3 finish_reason=end_turn",
    ),
    "plain": (
        "R user 'hello plain turn' prompt_id=p1",
        "R agent 'STUB_REPLY k=2: OK' prompt_id=p1 finish_reason=end_turn",
        "R user 'hello second plain turn' prompt_id=p2",
        "R agent 'STUB_REPLY k=4: OK' prompt_id=p2 finish_reason=end_turn",
    ),
    "queued": (
        "R user 'SLOWTEST a long turn with a queued message' prompt_id=p1",
        "R agent 'STUB_SLOW_REPLY k=2: w1 w2 w3 w4 w5 w6 w7 w8 w9' prompt_id=p1 finish_reason=end_turn",
        "R user 'queued follow up message' prompt_id=p2",
        "R agent 'STUB_REPLY k=3: OK' prompt_id=p2 finish_reason=end_turn",
    ),
    "refused_tools": (
        "R user 'TOOLTEST NARRATETEST run a command the guard refuses' prompt_id=p1",
        "R agent '' call:Shell",
        "R agent 'STUB_NARRATION before the tool' text_of:call_stub_2",
        "R result:Shell is_error is_result_missing",
        "R agent 'STUB_REPLY k=3: tool finished' prompt_id=p1 finish_reason=end_turn",
        "R user 'READTEST read a file a deny rule covers' prompt_id=p2",
        "R agent '' call:Read",
        "R result:Read is_error is_permission_denied",
        "R agent 'STUB_REPLY k=6: tool finished' prompt_id=p2 finish_reason=end_turn",
        "R user 'SLOWTOOL run a command that is allowed' prompt_id=p3",
        "R agent '' call:Shell",
        "R result:Shell",
        "R agent 'STUB_REPLY k=10: tool finished' prompt_id=p3 finish_reason=end_turn",
    ),
    "send_now": (
        "R user 'SLOWTEST a long turn to be replaced' prompt_id=p1",
        "R agent 'STUB_SLOW_REPLY k=2: w1'",
        "R user 'replacement message sent now' prompt_id=p2",
        "R agent 'STUB_REPLY k=3: OK' prompt_id=p2 finish_reason=end_turn",
    ),
    "slow_tool": (
        "R user 'SLOWTEST stream slowly' prompt_id=p1",
        "R agent 'STUB_SLOW_REPLY k=2: w1 w2 w3' prompt_id=p1 finish_reason=end_turn",
        "R user 'SLOWTOOL SLOWTEST run a slow tool then answer slowly' prompt_id=p2",
        "R agent '' call:Shell",
        "R result:Shell",
        "R agent 'STUB_SLOW_REPLY k=5: tool finished w1' prompt_id=p2 finish_reason=end_turn",
    ),
    "stop_block": (
        "R user 'hello gated turn' prompt_id=p1",
        "R agent 'STUB_REPLY k=2: OK' prompt_id=p1 finish_reason=end_turn",
        "R system 'Stop hook feedback:\\n- STOPGATE: continue once more, then stop\\n'",
        "R agent 'STUB_REPLY k=3: OK' prompt_id=p1 finish_reason=end_turn",
        "R user 'BGTEST gated background turn' prompt_id=p2",
        "R agent '' call:Shell",
        "R result:Shell",
        "R agent 'STUB_REPLY k=6: tool finished' prompt_id=p2 finish_reason=end_turn",
        "R system 'Stop hook feedback:\\n- STOPGATE: continue once more, then stop\\n'",
        "R agent 'STUB_REPLY k=7: OK' prompt_id=p2 finish_reason=end_turn",
        "R agent 'STUB_WAKE_REPLY k=10: acknowledged background completion' prompt_id=wake1 finish_reason=end_turn",
        "R system 'Stop hook feedback:\\n- STOPGATE: continue once more, then stop\\n'",
        "R agent 'STUB_REPLY k=11: OK' prompt_id=wake1 finish_reason=end_turn",
    ),
    "stop_gate_cancel": (
        "R user 'hello turn whose stop hook sleeps' prompt_id=p1",
        "R agent 'STUB_REPLY k=2: OK' prompt_id=p1 finish_reason=end_turn",
        "R agent '' prompt_id=p1 finish_reason=user_interrupt",
        "R user 'hello after the cancelled stop hook' prompt_id=p2",
        "R agent 'STUB_REPLY k=3: OK' prompt_id=p2 finish_reason=end_turn",
    ),
    "subagent_cancel": (
        "R user 'SUBAGENTFG delegate in the foreground' prompt_id=p1",
        "R agent '' call:Task",
        "C1<R user 'say hi from the subagent'",
        "R result:Task->C1",
        "R agent '' prompt_id=p1 finish_reason=user_interrupt",
        "R user 'hello after the cancelled subagent' prompt_id=p2",
        "R agent 'STUB_REPLY k=4: OK' prompt_id=p2 finish_reason=end_turn",
        "C1<R agent 'STUB_CHILD_REPLY k=3: w1 w2 w3 w4 w5 w6 w7 w8' finish_reason=aborted",
    ),
    "tool": (
        "R user 'TOOLTEST write the marker' prompt_id=p1",
        "R agent '' call:Shell",
        "R result:Shell",
        "R agent 'STUB_REPLY k=3: tool finished' prompt_id=p1 finish_reason=end_turn",
    ),
}


def _convert_fixture(tmp_path: Path, scenario: str) -> list[dict[str, Any]]:
    """The common records of a captured scenario replayed with a streamer pass after every step."""
    state_dir = tmp_path / "agent-state"
    replay_session_fixture(state_dir, scenario, 1)
    return convert_module.build_common_records(
        read_raw_transcript_entries(state_dir), is_emitting_open_steps=True, agent_id=_AGENT_ID
    )


def _line(
    line_index: int, record: Mapping[str, Any], session_id: str = _ROOT, parent_session_id: str | None = None
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "parent_session_id": parent_session_id,
        "line_index": line_index,
        "read_at": _READ_AT,
        "record": dict(record),
    }


def _message(role: str, *parts: Mapping[str, Any]) -> dict[str, Any]:
    return {"role": role, "message": {"content": [dict(part) for part in parts]}}


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _tool_use(call_id: str, name: str, tool_input: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": call_id, "name": name, "input": tool_input}


def _event(event_type: str, **fields: Any) -> dict[str, Any]:
    event = {"type": event_type, "session_id": _ROOT, "timestamp": _HOOK_TIMESTAMP, "transcript_size": 0, **fields}
    return {"session_id": _ROOT, "parent_session_id": None, "event": event}


def _submission(prompt: str, prompt_id: str = _PROMPT, **fields: Any) -> dict[str, Any]:
    return _event("user_prompt", prompt_id=prompt_id, prompt=prompt, **fields)


def _tool_result(call_id: str, result: Any, tool_name: str = "run_terminal_command", **fields: Any) -> dict[str, Any]:
    return _event("tool_result", tool_use_id=call_id, tool_name=tool_name, result=result, **fields)


def _observations(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [record for record in records if record["type"] == "observation"]


def _steps(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [record for record in records if record["type"] == "step"]


def _turn_end(prompt_id: str, native_type: str, usage: Sequence[Mapping[str, Any]], **fields: Any) -> dict[str, Any]:
    entry = _event("turn_end", prompt_id=prompt_id, kind="COMPLETED", native_type=native_type, **fields)
    return {**entry, "usage": [dict(usage_entry) for usage_entry in usage]}


def _convert(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return convert_module.build_common_records(entries, is_emitting_open_steps=True, agent_id=_AGENT_ID)


def test_every_sessions_fixture_has_its_expected_steps() -> None:
    assert sorted(_EXPECTED_STEPS_BY_SCENARIO) == list(SESSION_FIXTURE_NAMES)


@pytest.mark.parametrize("scenario", SESSION_FIXTURE_NAMES)
def test_a_captured_session_converts_to_its_messages_and_results_closed_by_how_its_turn_ended(
    tmp_path: Path, scenario: str
) -> None:
    label_by_id, _ = read_session_fixture(scenario)

    records = _convert_fixture(tmp_path, scenario)

    assert (
        tuple(describe_common_record(record, label_by_id) for record in records)
        == _EXPECTED_STEPS_BY_SCENARIO[scenario]
    )
    assert len({record["event_id"] for record in records}) == len(records)
    for record in records:
        assert validate_common_transcript_record(record) is None, record


def test_a_closing_step_carries_its_turn_s_usage_and_the_model_grok_names_for_it(tmp_path: Path) -> None:
    records = _convert_fixture(tmp_path, "tool")

    tool_step, closing_step = _steps(records)[1:]
    assert tool_step["tool_calls"] == [
        {
            "tool_call_id": "call_stub_2",
            "function_name": "Shell",
            "arguments": {
                "command": "echo stub-tool-ran > tool_ran.txt && echo done",
                "description": "write marker file",
            },
        }
    ]
    assert "metrics" not in tool_step and "model_name" not in tool_step
    assert closing_step["model_name"] == "stub"
    assert closing_step["metrics"] == {
        "prompt_tokens": 12,
        "completion_tokens": 5,
        "cached_tokens": 0,
        "extra": {"total_tokens": 17, "reasoning_tokens": 0, "cache_creation_tokens": 0, "model_calls": 2},
    }


def test_a_turn_continued_by_a_stop_hook_reports_each_part_s_usage_once(tmp_path: Path) -> None:
    records = _convert_fixture(tmp_path, "stop_block")

    first_prompt_id = find_fixture_id("stop_block", "p1")
    closing_steps = [
        record
        for record in _steps(records)
        if record["source"] == "agent" and record["extra"].get("prompt_id") == first_prompt_id
    ]
    assert [(step["message"], step["metrics"]["extra"]["total_tokens"]) for step in closing_steps] == [
        ("STUB_REPLY k=2: OK", 6),
        ("STUB_REPLY k=3: OK", 11),
    ]


def test_usage_a_later_end_of_the_same_prompt_repeats_is_not_reported_twice() -> None:
    first_usage = {"turnId": _PROMPT, "inputTokens": 4, "outputTokens": 2, "totalTokens": 6, "modelCalls": 1}
    later_usage = {"turnId": f"usage:{_PROMPT}:23:0:1", "inputTokens": 8, "outputTokens": 3, "totalTokens": 11}
    entries = [
        _line(0, _message("assistant", _text("first reply"))),
        _turn_end(_PROMPT, "end_turn", [first_usage, later_usage]),
        _line(1, _message("assistant", _text("second reply"))),
        _turn_end(_PROMPT, "end_turn", [later_usage, first_usage]),
    ]

    first_step, second_step = _convert(entries)

    assert first_step["metrics"] == {
        "prompt_tokens": 12,
        "completion_tokens": 5,
        "extra": {"total_tokens": 17, "model_calls": 1},
    }
    assert second_step["metrics"] == {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "extra": {"total_tokens": 0, "model_calls": 0},
    }


def test_a_failed_turn_s_empty_step_carries_grok_s_error_and_the_hook_s_time(tmp_path: Path) -> None:
    records = _convert_fixture(tmp_path, "failed_turn")

    failed_step = records[1]
    failed_prompt_id = find_fixture_id("failed_turn", "p1")
    assert failed_step["event_id"] == (
        f"grok-{_AGENT_ID}-{find_fixture_id('failed_turn', 'R')}-{failed_prompt_id}-turn-end"
    )
    assert failed_step["extra"]["error_details"] == (
        "API error (status 400 Bad Request): invalid_request_error: STUB_ERROR_400 scripted failure"
    )
    assert failed_step["timestamp"] != records[0]["timestamp"]


def test_a_step_is_never_timed_before_the_step_before_it_in_its_session() -> None:
    late_read = "2026-12-04T10:15:35.000000000Z"
    early_hook = "2026-12-04T10:15:30.000000000Z"
    entries = [
        {**_line(0, _message("user", _text("a line grok wrote"))), "read_at": late_read},
        _submission("a prompt that fails", timestamp=early_hook),
        _line(1, _message("user", _text("a prompt that fails"))),
        _turn_end(_PROMPT, "invalid_request", [], timestamp=early_hook),
        _event("compaction", phase="post", source="auto", prompt_id=_PROMPT, timestamp=early_hook),
        _line(0, _message("user", _text("a subagent's prompt")), session_id=_CHILD, parent_session_id=_ROOT),
    ]

    records = _convert(entries)

    assert [(record["source"], record["timestamp"]) for record in records] == [
        ("system", late_read),
        ("user", late_read),
        ("agent", late_read),
        ("system", late_read),
        ("user", _READ_AT),
    ]


def test_a_compaction_is_a_system_step_marked_as_replacing_the_context(tmp_path: Path) -> None:
    records = _convert_fixture(tmp_path, "compact_resume")

    (compaction_step,) = [record for record in _steps(records) if record["message"] == "Context compaction performed"]
    compaction_prompt_id = find_fixture_id("compact_resume", "compact1")
    root_id = find_fixture_id("compact_resume", "R")
    assert compaction_step["source"] == "system"
    assert compaction_step["event_id"] == f"grok-{_AGENT_ID}-{root_id}-compaction-0"
    assert compaction_step["extra"] == {
        "session_id": root_id,
        "context_management": {"type": "compaction", "boundary": "replace"},
        "prompt_id": compaction_prompt_id,
        "trigger": "manual",
    }


def test_two_compactions_under_one_prompt_id_are_two_steps() -> None:
    entries = [
        _event("compaction", phase=phase, source="auto", prompt_id=_PROMPT) for phase in ("pre", "post", "pre", "post")
    ]

    records = _convert(entries)

    assert [record["event_id"] for record in records] == [
        f"grok-{_AGENT_ID}-{_ROOT}-compaction-0",
        f"grok-{_AGENT_ID}-{_ROOT}-compaction-1",
    ]
    assert [record["extra"]["trigger"] for record in records] == ["auto", "auto"]


def test_a_compaction_grok_only_started_is_no_step() -> None:
    entries = [_event("compaction", phase="pre", source="auto", prompt_id=_PROMPT)]

    assert _convert(entries) == []


def test_subagent_steps_are_sidechain_steps_of_their_parent_named_by_the_result_of_the_call_that_started_them(
    tmp_path: Path,
) -> None:
    records = _convert_fixture(tmp_path, "fg_subagent")

    root_id = find_fixture_id("fg_subagent", "R")
    child_id = find_fixture_id("fg_subagent", "C1")
    child_steps = [record for record in _steps(records) if record["extra"]["session_id"] == child_id]
    (spawn_call,) = [
        call for record in records for call in record.get("tool_calls", ()) if call["function_name"] == "Task"
    ]
    (spawn_result,) = [
        result
        for record in _observations(records)
        for result in record["results"]
        if result["extra"]["tool_name"] == "Task"
    ]
    assert [step["extra"] for step in child_steps] == [
        {"session_id": child_id, "parent_session_id": root_id, "is_sidechain": True},
        {"session_id": child_id, "parent_session_id": root_id, "is_sidechain": True, "finish_reason": "success"},
    ]
    assert "extra" not in spawn_call
    assert (spawn_result["source_call_id"], spawn_result["extra"]) == (
        spawn_call["tool_call_id"],
        {
            "session_id": root_id,
            "tool_name": "Task",
            "is_error": False,
            "duration_ms": 515,
            "subagent_session_id": child_id,
            "subagent_type": "general-purpose",
        },
    )
    assert child_steps[1]["metrics"]["extra"]["total_tokens"] == 4108


def _spawn_result(call_id: str, subagent_session_id: str) -> dict[str, Any]:
    """What grok 2.x reports for a `spawn_subagent` call, its path scrubbed."""
    success = {
        "agentId": subagent_session_id,
        "isBackground": True,
        "durationMs": "12816",
        "backgroundReason": "SUBAGENT_BACKGROUND_REASON_USER_REQUEST",
        "transcriptPath": f"/work/agent-transcripts/{_ROOT}/subagents/{subagent_session_id}.jsonl",
    }
    return _tool_result(call_id, {"success": success}, tool_name="spawn_subagent")


@pytest.mark.parametrize("is_call_first", [True, False])
def test_a_spawn_s_result_names_the_subagent_whether_it_or_the_call_arrives_first(is_call_first: bool) -> None:
    call_line = _line(
        0, _message("assistant", _tool_use("call-1", "Task", {"description": "review", "prompt": "review it"}))
    )
    start_event = _event("subagent_start", subagent_id=_CHILD, subagent_type="general-purpose")
    spawn_result = _spawn_result("call-1", _CHILD)

    step, observation = _convert(
        [start_event, *([call_line, spawn_result] if is_call_first else [spawn_result, call_line])]
    )

    assert "extra" not in step["tool_calls"][0]
    assert observation["results"][0]["extra"] == {
        "session_id": _ROOT,
        "tool_name": "Task",
        "is_error": False,
        "subagent_session_id": _CHILD,
        "subagent_type": "general-purpose",
    }
    assert validate_common_transcript_record(observation) is None


def test_a_spawn_s_result_that_arrives_before_its_subagent_s_start_names_the_subagent_but_not_its_type() -> None:
    entries = [
        _line(
            0, _message("assistant", _tool_use("call-1", "Task", {"description": "review", "run_in_background": True}))
        ),
        _spawn_result("call-1", _CHILD),
        _event("subagent_start", subagent_id=_CHILD, subagent_type="general-purpose"),
    ]

    _, observation = _convert(entries)

    assert observation["results"][0]["extra"]["subagent_session_id"] == _CHILD
    assert "subagent_type" not in observation["results"][0]["extra"]


def test_two_subagents_started_by_one_message_are_each_named_by_the_result_of_their_call() -> None:
    other_child = "0199aaaa-0000-7000-8000-00000000000d"
    entries = [
        _event("subagent_start", subagent_id=other_child, subagent_type=""),
        _event("subagent_start", subagent_id=_CHILD, subagent_type=""),
        _spawn_result("call-2", other_child),
        _spawn_result("call-1", _CHILD),
        _line(
            0,
            _message(
                "assistant",
                _tool_use("call-1", "Task", {"description": "same job"}),
                _tool_use("call-2", "Task", {"description": "same job"}),
            ),
        ),
    ]

    records = _convert(entries)

    assert [
        (result["source_call_id"], result["extra"]["subagent_session_id"])
        for record in _observations(records)
        for result in record["results"]
    ] == [("call-1", _CHILD), ("call-2", other_child)]


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param(
            _event("subagent_start", subagent_id=_CHILD, subagent_type="general-purpose"),
            id="a_subagent_s_start_alone",
        ),
        pytest.param(_tool_result("call-1", {"success": {"agentId": _CHILD}}), id="another_tool_s_result"),
        pytest.param(
            _tool_result("call-1", "Error: no agent", tool_name="spawn_subagent"), id="a_spawn_result_naming_no_agent"
        ),
    ],
)
def test_only_a_spawn_s_result_naming_its_session_names_a_subagent(entry: dict[str, Any]) -> None:
    entries = [_line(0, _message("assistant", _tool_use("call-1", "Task", {"description": "review"}))), entry]

    records = _convert(entries)

    assert [
        "subagent_session_id" in result["extra"] for record in _observations(records) for result in record["results"]
    ] == ([] if entry["event"]["type"] == "subagent_start" else [False])


def test_a_call_made_through_call_dynamic_tool_is_the_call_of_the_tool_it_names() -> None:
    task_arguments = {
        "description": "Sleep then finish",
        "subagent_type": "generalPurpose",
        "run_in_background": False,
        "prompt": "Run a command, then reply FINISHED.",
    }
    entries = [
        _event("subagent_start", subagent_id=_CHILD, subagent_type="general-purpose"),
        _spawn_result(_CALL_ID, _CHILD),
        _line(
            0,
            _message(
                "assistant",
                _text("I'll start one subagent."),
                _tool_use(
                    _CALL_ID,
                    "CallDynamicTool",
                    {"namespace": "cursor", "toolName": "Task", "arguments": task_arguments},
                ),
                _tool_use("call-2", "CallDynamicTool", {"namespace": "cursor", "arguments": {"shell_id": "678932"}}),
            ),
        ),
    ]

    step, observation = _convert(entries)

    assert step["tool_calls"] == [
        {
            "tool_call_id": _CALL_ID,
            "function_name": "Task",
            "arguments": task_arguments,
            "extra": {"called_through": {"function_name": "CallDynamicTool", "namespace": "cursor"}},
        },
        {
            "tool_call_id": "call-2",
            "function_name": "CallDynamicTool",
            "arguments": {"namespace": "cursor", "arguments": {"shell_id": "678932"}},
        },
    ]
    assert {name: observation["results"][0]["extra"][name] for name in ("tool_name", "subagent_session_id")} == {
        "tool_name": "Task",
        "subagent_session_id": _CHILD,
    }
    assert validate_common_transcript_record(step) is None


def test_a_submitted_prompt_is_a_user_step_before_its_line_arrives_and_its_line_is_no_step() -> None:
    entries = [
        _submission("typed by the user"),
        _line(0, _message("user", _text("<user_query>\ntyped by the user\n</user_query>"))),
        _line(1, _message("user", _text("<user_query>\nwritten by grok\n</user_query>"))),
    ]

    submitted = convert_module.build_common_records(entries[:1], is_emitting_open_steps=False, agent_id=_AGENT_ID)
    records = _convert(entries)

    assert submitted == records[:1]
    assert [(record["source"], record["message"], record["extra"]) for record in records] == [
        ("user", "typed by the user", {"session_id": _ROOT, "prompt_id": _PROMPT}),
        ("system", "written by grok", {"session_id": _ROOT}),
    ]
    assert [record["event_id"] for record in records] == [
        f"grok-{_AGENT_ID}-{_ROOT}-{_PROMPT}-user",
        f"grok-{_AGENT_ID}-{_ROOT}-line-1-system",
    ]


def test_the_lines_of_prompts_submitted_before_them_are_no_steps_in_order() -> None:
    other_prompt = "0199aaaa-0000-7000-8000-000000000002"
    entries = [
        _submission("first"),
        _submission("second", prompt_id=other_prompt),
        _line(0, _message("user", _text("first"))),
        _line(1, _message("user", _text("second"))),
        _line(2, _message("user", _text("written by grok"))),
    ]

    records = _convert(entries)

    assert [(record["source"], record["message"], record["extra"].get("prompt_id")) for record in records] == [
        ("user", "first", _PROMPT),
        ("user", "second", other_prompt),
        ("system", "written by grok", None),
    ]


@pytest.mark.parametrize(
    "closing_entry",
    [
        pytest.param(_turn_end(_PROMPT, "user_interrupt", []), id="its_turn_s_end"),
        pytest.param(_event("session_end"), id="the_session_s_end"),
        pytest.param(_event("session_start", source="load"), id="the_session_s_next_start"),
    ],
)
def test_a_prompt_whose_line_never_arrived_does_not_take_a_later_line_as_its_own(
    closing_entry: dict[str, Any],
) -> None:
    entries = [
        _submission("a prompt grok never wrote"),
        closing_entry,
        _line(0, _message("user", _text("written by grok"))),
    ]

    records = _convert(entries)

    assert (records[-1]["source"], records[-1]["extra"]) == ("system", {"session_id": _ROOT})


def test_a_turn_end_recorded_after_the_next_prompt_s_submission_closes_its_turn_with_a_step_of_its_own() -> None:
    queued_prompt = "0199aaaa-0000-7000-8000-000000000002"
    entries = [
        _submission("a turn that is cancelled"),
        _line(0, _message("user", _text("a turn that is cancelled"))),
        _line(1, _message("assistant", _text("a partial reply"))),
        _submission("the message queued behind it", prompt_id=queued_prompt),
        _turn_end(_PROMPT, "user_interrupt", []),
        _line(2, _message("user", _text("the message queued behind it"))),
        _line(3, _message("assistant", _text("its reply"))),
        _turn_end(queued_prompt, "end_turn", []),
    ]

    records = _convert(entries)

    assert [
        (record["source"], record["message"], record["extra"].get("prompt_id"), record["extra"].get("finish_reason"))
        for record in records
    ] == [
        ("user", "a turn that is cancelled", _PROMPT, None),
        ("agent", "a partial reply", None, None),
        ("user", "the message queued behind it", queued_prompt, None),
        ("agent", "", _PROMPT, "user_interrupt"),
        ("agent", "its reply", queued_prompt, "end_turn"),
    ]


def test_a_turn_end_recorded_after_a_queued_compaction_s_start_closes_its_own_turn_s_last_step() -> None:
    compaction_prompt = "0199aaaa-0000-7000-8000-000000000002"
    entries = [
        _submission("a turn that is cancelled"),
        _line(0, _message("user", _text("a turn that is cancelled"))),
        _line(1, _message("assistant", _text("a partial reply"))),
        _event("compaction", phase="pre", source="manual", prompt_id=compaction_prompt),
        _turn_end(_PROMPT, "user_interrupt", []),
        _event("compaction", phase="post", source="manual", prompt_id=compaction_prompt),
    ]

    records = _convert(entries)

    assert [
        (record["source"], record["message"], record["extra"].get("prompt_id"), record["extra"].get("finish_reason"))
        for record in records
    ] == [
        ("user", "a turn that is cancelled", _PROMPT, None),
        ("agent", "a partial reply", _PROMPT, "user_interrupt"),
        ("system", "Context compaction performed", compaction_prompt, None),
    ]


def test_a_turn_end_whose_own_user_line_has_not_arrived_does_not_close_the_step_of_the_turn_before_it() -> None:
    entries = [
        _submission("a prompt that fails"),
        _line(0, _message("assistant", _text("a reply of the turn before it"))),
        _turn_end(_PROMPT, "invalid_request", []),
    ]

    _, cut_step, closing_step = _convert(entries)

    assert (cut_step["message"], cut_step["extra"]) == ("a reply of the turn before it", {"session_id": _ROOT})
    assert (closing_step["message"], closing_step["extra"]) == (
        "",
        {"session_id": _ROOT, "prompt_id": _PROMPT, "finish_reason": "invalid_request"},
    )


def test_a_user_line_of_a_subagent_session_is_a_user_step() -> None:
    entries = [_line(0, _message("user", _text("<user_query>\nreview it\n</user_query>")), _CHILD, _ROOT)]

    (step,) = _convert(entries)

    assert (step["source"], step["message"]) == ("user", "review it")
    assert step["extra"] == {"session_id": _CHILD, "parent_session_id": _ROOT, "is_sidechain": True}


def test_a_subagent_s_ending_line_with_no_step_to_close_is_no_step() -> None:
    entries = [_line(0, {"type": "turn_ended", "status": "aborted"}, _CHILD, _ROOT)]

    assert _convert(entries) == []


def test_a_held_step_is_emitted_by_the_next_record_of_its_lane_or_when_emitting_open_steps() -> None:
    reply_line = _line(0, _message("assistant", _text("a reply")))
    other_lane_line = _line(0, _message("user", _text("review it")), _CHILD, _ROOT)

    held = convert_module.build_common_records(
        [reply_line, other_lane_line], is_emitting_open_steps=False, agent_id=_AGENT_ID
    )
    released_by_a_submission = convert_module.build_common_records(
        [reply_line, other_lane_line, _submission("the next prompt")], is_emitting_open_steps=False, agent_id=_AGENT_ID
    )
    emitted_open = convert_module.build_common_records(
        [reply_line, other_lane_line], is_emitting_open_steps=True, agent_id=_AGENT_ID
    )
    released = convert_module.build_common_records(
        [reply_line, other_lane_line, _event("session_end")], is_emitting_open_steps=False, agent_id=_AGENT_ID
    )

    assert [record["message"] for record in held] == ["review it"]
    assert [record["message"] for record in released_by_a_submission] == ["review it", "a reply", "the next prompt"]
    assert [record["message"] for record in emitted_open] == ["review it", "a reply"]
    assert [(record["message"], record["extra"]) for record in released] == [
        ("review it", {"session_id": _CHILD, "parent_session_id": _ROOT, "is_sidechain": True}),
        ("a reply", {"session_id": _ROOT}),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<user_query>\nwhat next?\n</user_query>", "what next?"),
        ("<user_query>no line breaks</user_query>", "no line breaks"),
        ("<user_query>\nline one\nline two\n</user_query>", "line one\nline two"),
        (
            "[Image]\n<image_files>\n1. /tmp/image-1.png\n</image_files>\n<user_query>\n[Image #1] what is this\n"
            "</user_query>",
            "[Image #1] what is this",
        ),
        ("an ordinary message", "an ordinary message"),
    ],
)
def test_a_user_line_s_message_is_what_its_user_query_block_holds(text: str, expected: str) -> None:
    assert convert_module.unwrap_user_text(text) == expected


def test_an_assistant_line_s_text_parts_are_joined_and_its_tool_uses_become_calls() -> None:
    entries = [
        _line(
            0,
            _message(
                "assistant",
                _text("running two commands"),
                _tool_use("call-1", "Shell", {"command": "ls"}),
                _text("in parallel"),
                _tool_use("call-2", "Shell", "ls -la"),
                {"type": "tool_use", "name": "Shell", "input": {}},
            ),
        )
    ]

    (step,) = _convert(entries)

    assert step["message"] == "running two commands\nin parallel"
    assert step["tool_calls"] == [
        {"tool_call_id": "call-1", "function_name": "Shell", "arguments": {"command": "ls"}},
        {"tool_call_id": "call-2", "function_name": "Shell", "arguments": {"_raw": "ls -la"}},
    ]
    assert step["timestamp"] == _READ_AT


# What grok 2.x reports for a foreground `Shell` call, its paths scrubbed.
_SHELL_RESULT: Final[dict[str, Any]] = {
    "type": "Bash",
    "output": [100, 111, 110, 101, 10],
    "output_for_prompt": '{"output":"done\\n","exitCode":0}',
    "exit_code": 0,
    "command": "echo done",
    "truncated": False,
    "signal": None,
    "timed_out": False,
    "description": "say done",
    "current_dir": "/work",
    "output_file": "",
    "total_bytes": 5,
}
_CALL_ID: Final[str] = "call-7d9acd47-0000-4000-8000-000000000000-0\nfc_b6392b42-0000-4000-8000-000000000000_0"


@pytest.mark.parametrize(
    "result_position",
    [pytest.param(1, id="before_its_call_s_line"), pytest.param(2, id="after_its_call_s_line")],
)
def test_a_tool_s_result_is_emitted_right_after_the_step_that_made_the_call(result_position: int) -> None:
    lines = [
        _submission("run it"),
        _line(0, _message("user", _text("run it"))),
        _line(1, _message("assistant", _text("running it"), _tool_use(_CALL_ID, "Shell", {"command": "echo done"}))),
        _line(2, _message("assistant", _text("it said done"))),
    ]
    entries = [
        *lines[: result_position + 1],
        _tool_result(_CALL_ID, _SHELL_RESULT, is_truncated=False, duration_ms=58),
        *lines[result_position + 1 :],
        _turn_end(_PROMPT, "end_turn", []),
    ]

    records = _convert(entries)

    assert [(record["type"], record.get("message")) for record in records] == [
        ("step", "run it"),
        ("step", "running it"),
        ("observation", None),
        ("step", "it said done"),
    ]
    assert records[2]["results"] == [
        {
            "source_call_id": _CALL_ID,
            "content": '{"output":"done\\n","exitCode":0}',
            "extra": {"session_id": _ROOT, "tool_name": "Shell", "is_error": False, "duration_ms": 58, "exit_code": 0},
        }
    ]
    assert records[2]["timestamp"] == _HOOK_TIMESTAMP
    assert records[2]["event_id"] == f"grok-{_AGENT_ID}-{_ROOT}-result-{convert_module._digest(_CALL_ID)}"
    assert records[3]["extra"]["finish_reason"] == "end_turn"
    for record in records:
        assert validate_common_transcript_record(record) is None, record


def test_a_result_whose_hook_ran_before_its_call_s_line_was_read_is_timed_at_that_step() -> None:
    late_read = "2026-12-04T10:15:35.000000000Z"
    call_line = _line(0, _message("assistant", _tool_use(_CALL_ID, "Shell", {"command": "echo done"})))

    step, observation = _convert([{**call_line, "read_at": late_read}, _tool_result(_CALL_ID, _SHELL_RESULT)])

    assert (step["timestamp"], observation["timestamp"]) == (late_read, late_read)


def test_a_failed_or_truncated_result_says_so() -> None:
    entries = [
        _line(0, _message("assistant", _tool_use("call-1", "Read", {"path": "missing.txt"}))),
        _tool_result("call-1", "File not found: missing.txt", is_error=True),
        _line(1, _message("assistant", _tool_use("call-2", "Read", {"path": "big.txt"}))),
        _tool_result("call-2", "the first part of big.txt", is_truncated=True),
    ]

    records = _convert(entries)

    assert [
        (result["content"], result["extra"]) for record in _observations(records) for result in record["results"]
    ] == [
        ("File not found: missing.txt", {"session_id": _ROOT, "tool_name": "Read", "is_error": True}),
        (
            "the first part of big.txt",
            {"session_id": _ROOT, "tool_name": "Read", "is_error": False, "is_truncated": True},
        ),
    ]


def test_a_call_grok_s_permission_rules_denied_gets_a_result_saying_so() -> None:
    entries = [
        _line(0, _message("assistant", _tool_use("call-1", "Read", {"path": "secret.txt"}))),
        _tool_result("call-1", None, tool_name="read_file", is_error=True, is_permission_denied=True),
    ]

    (observation,) = _observations(_convert(entries))

    assert observation["results"] == [
        {
            "source_call_id": "call-1",
            "content": None,
            "extra": {"session_id": _ROOT, "tool_name": "Read", "is_error": True, "is_permission_denied": True},
        }
    ]
    assert validate_common_transcript_record(observation) is None


def test_a_step_with_a_call_is_emitted_when_its_line_is_read() -> None:
    call_line = _line(0, _message("assistant", _tool_use("call-1", "Shell", {"command": "sleep 40"})))

    records = convert_module.build_common_records([call_line], is_emitting_open_steps=False, agent_id=_AGENT_ID)

    assert [[call["tool_call_id"] for call in record["tool_calls"]] for record in records] == [["call-1"]]


def test_a_message_s_text_grok_writes_after_its_calls_is_a_step_naming_them() -> None:
    late_read = "2026-12-04T10:16:13.000000000Z"
    call = _tool_use("call-1", "Shell", {"command": "sleep 40"})
    entries = [
        _line(0, _message("assistant", call)),
        {**_line(1, _message("assistant", _text("waiting for the build"), call)), "read_at": late_read},
        _tool_result("call-1", _SHELL_RESULT),
    ]

    call_step, text_step, observation = convert_module.build_common_records(
        entries, is_emitting_open_steps=False, agent_id=_AGENT_ID
    )

    assert (call_step["message"], [call["tool_call_id"] for call in call_step["tool_calls"]]) == ("", ["call-1"])
    assert (text_step["message"], text_step["timestamp"], text_step["extra"]) == (
        "waiting for the build",
        late_read,
        {"session_id": _ROOT, "tool_call_ids": ["call-1"]},
    )
    assert "tool_calls" not in text_step
    assert observation["results"][0]["source_call_id"] == "call-1"
    assert validate_common_transcript_record(text_step) is None


def test_a_message_written_again_gives_only_the_calls_and_text_it_adds() -> None:
    first_call = _tool_use("call-1", "Shell", {"command": "ls"})
    second_call = _tool_use("call-2", "Shell", {"command": "pwd"})
    entries = [
        _line(0, _message("assistant", first_call)),
        _line(1, _message("assistant", first_call)),
        _line(2, _message("assistant", _text("two commands"), first_call, second_call)),
    ]

    records = _convert(entries)

    assert [
        (record["message"], [call["tool_call_id"] for call in record.get("tool_calls", ())]) for record in records
    ] == [("", ["call-1"]), ("two commands", ["call-2"])]
    assert "tool_call_ids" not in records[1]["extra"]


def test_a_call_with_no_result_when_its_turn_s_next_message_arrives_gets_a_result_saying_grok_reported_none() -> None:
    late_read = "2026-12-04T10:15:36.000000000Z"
    entries = [
        _submission("run it"),
        _line(0, _message("user", _text("run it"))),
        _line(1, _message("assistant", _text("running it"), _tool_use(_CALL_ID, "Shell", {"command": "rm -rf /"}))),
        {**_line(2, _message("assistant", _text("a guard refused it"))), "read_at": late_read},
        _turn_end(_PROMPT, "end_turn", []),
    ]

    records = _convert(entries)

    assert [(record["type"], record.get("message")) for record in records] == [
        ("step", "run it"),
        ("step", "running it"),
        ("observation", None),
        ("step", "a guard refused it"),
    ]
    assert records[2]["results"] == [
        {
            "source_call_id": _CALL_ID,
            "content": None,
            "extra": {"session_id": _ROOT, "tool_name": "Shell", "is_error": True, "is_result_missing": True},
        }
    ]
    assert records[2]["timestamp"] == late_read
    assert records[2]["event_id"] == f"grok-{_AGENT_ID}-{_ROOT}-result-{convert_module._digest(_CALL_ID)}"
    assert validate_common_transcript_record(records[2]) is None


@pytest.mark.parametrize(
    "closing_entries",
    [
        pytest.param([_line(1, _message("user", _text("a prompt sent now")))], id="the_next_prompt_s_line"),
        pytest.param([_turn_end(_PROMPT, "user_interrupt", [])], id="its_turn_s_end"),
        pytest.param([_event("session_end")], id="its_session_s_end"),
    ],
)
def test_a_call_with_no_result_gets_none_from_what_ends_its_turn(closing_entries: list[dict[str, Any]]) -> None:
    entries = [
        _line(0, _message("assistant", _tool_use("call-1", "Shell", {"command": "sleep 40"}))),
        *closing_entries,
        _line(2, _message("assistant", _text("a reply of the next turn"))),
    ]

    assert _observations(_convert(entries)) == []


def test_a_call_s_result_that_arrives_after_its_turn_ended_is_still_emitted() -> None:
    entries = [
        _line(0, _message("assistant", _tool_use("call-1", "Shell", {"command": "sleep 40"}))),
        _turn_end(_PROMPT, "user_interrupt", []),
        _tool_result("call-1", "ok"),
    ]

    (observation,) = _observations(_convert(entries))

    assert observation["results"][0]["content"] == "ok"


def test_a_step_with_a_task_call_is_emitted_when_its_line_is_read_and_its_later_text_is_a_step_naming_it() -> None:
    task_call = _tool_use("call-1", "Task", {"description": "review", "prompt": "review it"})
    entries = [
        _line(0, _message("assistant", task_call)),
        _event("subagent_start", subagent_id=_CHILD, subagent_type="general-purpose"),
        _line(1, _message("assistant", _text("delegating"), task_call)),
        _spawn_result("call-1", _CHILD),
    ]

    while_the_subagent_runs = convert_module.build_common_records(
        entries[:2], is_emitting_open_steps=False, agent_id=_AGENT_ID
    )
    call_step, text_step, observation = convert_module.build_common_records(
        entries, is_emitting_open_steps=False, agent_id=_AGENT_ID
    )

    assert while_the_subagent_runs == [call_step]
    assert [call["tool_call_id"] for call in call_step["tool_calls"]] == ["call-1"]
    assert (text_step["message"], text_step["extra"]["tool_call_ids"]) == ("delegating", ["call-1"])
    assert observation["results"][0]["extra"]["subagent_session_id"] == _CHILD


def _spawn_start(call_id: str, tool_input: Any, tool_name: str = "spawn_subagent") -> dict[str, Any]:
    return _event("tool_start", tool_use_id=call_id, tool_name=tool_name, tool_input=tool_input)


def test_a_spawn_whose_line_grok_took_out_before_it_was_read_is_a_task_call_from_its_start() -> None:
    spawn_input = {"description": "review", "prompt": "review it"}
    task_call = _tool_use("call-1", "Task", {**spawn_input, "subagent_type": "generalPurpose"})
    entries = [
        _submission("delegate"),
        _line(0, _message("user", _text("delegate"))),
        _spawn_start("call-1", spawn_input),
        _event("subagent_start", subagent_id=_CHILD, subagent_type="general-purpose"),
        _line(1, _message("assistant", task_call)),
        _spawn_result("call-1", _CHILD),
    ]

    while_the_subagent_runs = convert_module.build_common_records(
        entries[:4], is_emitting_open_steps=False, agent_id=_AGENT_ID
    )
    records = _convert(entries)

    user_step, call_step, observation = records
    assert while_the_subagent_runs == [user_step, call_step]
    assert call_step["event_id"] == f"grok-{_AGENT_ID}-{_ROOT}-start-{convert_module._digest('call-1')}"
    assert (call_step["message"], call_step["tool_calls"]) == (
        "",
        [{"tool_call_id": "call-1", "function_name": "Task", "arguments": spawn_input}],
    )
    assert observation["results"][0]["extra"]["subagent_session_id"] == _CHILD
    assert validate_common_transcript_record(call_step) is None


@pytest.mark.parametrize(
    "start",
    [
        pytest.param(_spawn_start("call-1", {"description": "review"}), id="of_a_call_a_line_gave"),
        pytest.param(
            _spawn_start("call-2", {"command": "ls"}, tool_name="run_terminal_command"), id="of_another_tool"
        ),
    ],
)
def test_a_tool_s_start_is_no_step_for_a_call_a_line_gave_or_a_tool_that_starts_no_subagent(
    start: dict[str, Any],
) -> None:
    call_line = _line(0, _message("assistant", _tool_use("call-1", "Task", {"description": "review"})))

    records = _convert([call_line, start])

    assert [[call["tool_call_id"] for call in record["tool_calls"]] for record in records] == [["call-1"]]


@pytest.mark.parametrize("is_task_line_read", [True, False])
def test_a_call_with_no_result_gets_one_before_the_turn_s_task_call_whether_its_line_or_its_start_gave_it(
    is_task_line_read: bool,
) -> None:
    spawn_input = {"description": "review", "prompt": "review it"}
    task_line = _line(2, _message("assistant", _tool_use("call-1", "Task", spawn_input)))
    entries = [
        _submission("run it, then delegate"),
        _line(0, _message("user", _text("run it, then delegate"))),
        _line(1, _message("assistant", _tool_use(_CALL_ID, "Shell", {"command": "rm -rf /"}))),
        *([task_line] if is_task_line_read else []),
        _spawn_start("call-1", spawn_input),
    ]

    _, refused_call_step, missing_result, task_call_step = _convert(entries)

    assert [call["tool_call_id"] for call in refused_call_step["tool_calls"]] == [_CALL_ID]
    assert missing_result["results"][0]["source_call_id"] == _CALL_ID
    assert missing_result["results"][0]["extra"]["is_result_missing"] is True
    assert [call["tool_call_id"] for call in task_call_step["tool_calls"]] == ["call-1"]


def test_spawns_of_one_message_that_all_start_before_a_result_each_get_their_own_result() -> None:
    other_child = "0199aaaa-0000-7000-8000-00000000000d"
    entries = [
        _submission("delegate twice"),
        _line(0, _message("user", _text("delegate twice"))),
        _spawn_start("call-1", {"description": "review", "prompt": "review it"}),
        _spawn_start("call-2", {"description": "test", "prompt": "test it"}),
        _spawn_result("call-2", other_child),
        _spawn_result("call-1", _CHILD),
    ]

    records = _convert(entries)

    assert [
        (result["source_call_id"], result["extra"].get("subagent_session_id"), result["extra"]["is_error"])
        for record in _observations(records)
        for result in record["results"]
    ] == [("call-2", other_child, False), ("call-1", _CHILD, False)]


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        pytest.param("plain text", "plain text", id="text"),
        pytest.param(_SHELL_RESULT, '{"output":"done\\n","exitCode":0}', id="shell"),
        pytest.param({"success": {"content": "caf\u00e9"}}, "caf\u00e9", id="success_text_field"),
        pytest.param({"content": "c", "output_for_prompt": "p"}, "p", id="first_text_field_in_order"),
        pytest.param(
            {"success": {"agentId": "a1", "summary": "caf\u00e9"}},
            '{"success":{"agentId":"a1","summary":"caf\u00e9"}}',
            id="object_without_a_text_field",
        ),
        pytest.param([1, 2], "[1,2]", id="list"),
        pytest.param(None, None, id="none"),
    ],
)
def test_a_result_s_content_is_its_text_or_its_json(result: Any, expected: str | None) -> None:
    assert convert_module.build_result_content(result) == expected


def test_a_subagent_s_result_goes_to_the_subagent_s_lane() -> None:
    entries = [
        _line(0, _message("user", _text("review it")), _CHILD, _ROOT),
        _tool_result("call-1", "ok", subagent_session_id=_CHILD),
        _line(1, _message("assistant", _tool_use("call-1", "Shell", {"command": "ls"})), _CHILD, _ROOT),
        _line(2, {"type": "turn_ended", "status": "success"}, _CHILD, _ROOT),
    ]

    records = _convert(entries)

    (observation,) = _observations(records)
    assert records.index(observation) == 2
    assert observation["event_id"].startswith(f"grok-{_AGENT_ID}-{_CHILD}-result-")
    assert observation["results"][0]["extra"] == {
        "session_id": _CHILD,
        "parent_session_id": _ROOT,
        "is_sidechain": True,
        "tool_name": "Shell",
        "is_error": False,
    }


def test_a_result_whose_call_never_arrives_is_never_emitted() -> None:
    entries = [_line(0, _message("assistant", _text("a reply"))), _tool_result("call-never-written", "ok")]

    records = _convert(entries)

    assert [record["type"] for record in records] == ["step"]


def test_a_user_step_is_timed_when_its_prompt_was_submitted() -> None:
    late_read = "2026-12-04T10:15:39.000000000Z"
    entries = [
        _submission("a prompt"),
        {**_line(0, _message("user", _text("a prompt"))), "read_at": late_read},
        {**_line(1, _message("user", _text("written by grok"))), "read_at": late_read},
    ]

    records = _convert(entries)

    assert [(record["source"], record["message"], record["timestamp"]) for record in records] == [
        ("user", "a prompt", _HOOK_TIMESTAMP),
        ("system", "written by grok", late_read),
    ]


def test_unknown_events_and_malformed_entries_are_ignored() -> None:
    entries = [
        {"session_id": None, "line_index": 1, "read_at": _READ_AT, "record": {}},
        {"session_id": _ROOT, "line_index": 2, "read_at": _READ_AT, "unparsed": "{broken"},
        {"session_id": _ROOT, "line_index": 3, "read_at": _READ_AT, "record": ["not", "a", "mapping"]},
        {"session_id": _ROOT, "line_index": 4, "read_at": _READ_AT, "record": {"role": "tool", "message": {}}},
        {"session_id": _ROOT, "read_at": _READ_AT, "record": _message("user", _text("no line index"))},
        {"session_id": _ROOT, "line_index": 5, "record": _message("user", _text("no read time"))},
        _event("a_hook_this_converter_does_not_know"),
    ]

    assert _convert(entries) == []


def test_convert_appends_only_records_not_already_in_the_output(tmp_path: Path) -> None:
    input_path = tmp_path / "raw.jsonl"
    output_path = tmp_path / "out" / "events.jsonl"
    state_dir = tmp_path / "agent-state"
    replay_session_fixture(state_dir, "tool", 1)
    entries = read_raw_transcript_entries(state_dir)
    input_path.write_text(render_jsonl(entries[:5]) + "{torn\n")

    first_count = convert_module.convert(str(input_path), str(output_path), False, "agent-1")
    input_path.write_text(render_jsonl(entries))
    second_count = convert_module.convert(str(input_path), str(output_path), False, "agent-1")
    third_count = convert_module.convert(str(input_path), str(output_path), True, "agent-1")

    records = [json.loads(line) for line in output_path.read_text().splitlines()]
    assert (first_count, second_count, third_count) == (4, 1, 0)
    assert records[0] == convert_module.build_header_record("agent-1")
    assert [(record["type"], record.get("source")) for record in records] == [
        ("header", None),
        ("step", "user"),
        ("step", "agent"),
        ("observation", None),
        ("step", "agent"),
    ]
    assert len({record["event_id"] for record in records}) == len(records)


def test_convert_of_a_missing_input_appends_nothing(tmp_path: Path) -> None:
    assert convert_module.convert(str(tmp_path / "missing.jsonl"), str(tmp_path / "out.jsonl"), True, "a") == 0
    assert not (tmp_path / "out.jsonl").exists()


def test_two_agents_resuming_one_session_give_its_steps_distinct_event_ids() -> None:
    entries = [
        _submission("a prompt"),
        _line(0, _message("user", _text("a prompt"))),
        _line(1, _message("assistant", _text("a reply"))),
        _turn_end(_PROMPT, "end_turn", []),
        _event("compaction", phase="post", source="manual", prompt_id=_PROMPT),
    ]

    source_records = convert_module.build_common_records(entries, is_emitting_open_steps=True, agent_id="agent-a")
    clone_records = convert_module.build_common_records(entries, is_emitting_open_steps=True, agent_id="agent-b")

    assert [record["source"] for record in clone_records] == ["user", "agent", "system"]
    assert {record["event_id"] for record in source_records}.isdisjoint(record["event_id"] for record in clone_records)


def test_header_id_is_distinct_per_agent() -> None:
    first = convert_module.build_header_record("agent-a")
    second = convert_module.build_header_record("agent-b")

    assert first["event_id"] != second["event_id"]
    assert validate_common_transcript_record(first) is None


def test_usage_sums_skip_missing_and_boolean_counts() -> None:
    usage_entries = [
        {"inputTokens": True, "outputTokens": 3, "cachedReadTokens": "many"},
        {"outputTokens": 4, "totalTokens": 9},
        "not an entry",
    ]

    assert convert_module.sum_usage_entries(usage_entries) == {"outputTokens": 7, "totalTokens": 9}


def test_metrics_name_grok_s_counts_and_flag_incomplete_usage() -> None:
    usage = {"outputTokens": 7, "totalTokens": 9}

    assert convert_module.build_metrics(usage, is_usage_incomplete=True) == {
        "completion_tokens": 7,
        "extra": {"total_tokens": 9, "usage_is_incomplete": True},
    }
    assert convert_module.build_metrics({}, is_usage_incomplete=False) == {}


def test_a_turn_end_whose_usage_grok_marks_incomplete_says_so() -> None:
    entries = [
        _line(0, _message("assistant", _text("a reply"))),
        _turn_end(_PROMPT, "end_turn", [{"turnId": _PROMPT, "totalTokens": 5, "usageIsIncomplete": True}]),
    ]

    (step,) = _convert(entries)

    assert step["metrics"] == {"extra": {"total_tokens": 5, "usage_is_incomplete": True}}
    assert "model_name" not in step


@pytest.mark.parametrize(
    ("raw_input", "expected"),
    [({"a": 1}, {"a": 1}), (None, {}), ("ls -la", {"_raw": "ls -la"}), ([1, 2], {"_raw": "[1,2]"})],
)
def test_tool_arguments_always_form_an_object(raw_input: object, expected: dict[str, Any]) -> None:
    assert convert_module.build_tool_arguments(raw_input) == expected


def test_blank_lines_and_torn_output_lines_are_skipped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    input_path = tmp_path / "raw.jsonl"
    output_path = tmp_path / "out" / "events.jsonl"
    entries = [_line(0, _message("user", _text("review it")), _CHILD, _ROOT)]
    input_path.write_text("".join(json.dumps(entry) + "\n\n" for entry in entries) + "   \n")
    first_count = convert_module.convert(str(input_path), str(output_path), True, "agent-1")
    with output_path.open("a") as output_file:
        output_file.write('\n{"event_id": "torn\n')

    with caplog.at_level(logging.WARNING, logger="grok_common_transcript_convert"):
        second_count = convert_module.convert(str(input_path), str(output_path), True, "agent-1")

    assert (first_count, second_count) == (2, 0)
    assert [record.getMessage().split(":")[0] for record in caplog.records] == [
        "Ignored unparseable common transcript line 4"
    ]


def test_records_appended_after_a_torn_last_output_line_start_on_their_own_line(tmp_path: Path) -> None:
    input_path = tmp_path / "raw.jsonl"
    output_path = tmp_path / "out" / "events.jsonl"
    input_path.write_text(render_jsonl([_line(0, _message("user", _text("review it")), _CHILD, _ROOT)]))
    output_path.parent.mkdir()
    output_path.write_text('{"event_id": "torn-by-a-kill')

    appended_count = convert_module.convert(str(input_path), str(output_path), True, "agent-1")

    torn_line, *appended_lines = output_path.read_text().splitlines()
    assert torn_line == '{"event_id": "torn-by-a-kill'
    assert [json.loads(line)["type"] for line in appended_lines] == ["header", "step"]
    assert appended_count == len(appended_lines)


@pytest.mark.parametrize(
    ("state_dir_suffix", "emit_open_steps", "expected_agent_id", "expected_sources"),
    [
        pytest.param("agents/agent-0a1b/", "1", "agent-0a1b", [None, "user", "agent"], id="emitting_open_steps"),
        pytest.param("agents/agent-0a1b", "", "agent-0a1b", [None, "user"], id="holding_open_steps"),
        pytest.param(None, "1", "", [None, "user", "agent"], id="no_state_dir"),
    ],
)
def test_convert_from_environment_reads_the_files_flag_and_agent_id(
    tmp_path: Path,
    state_dir_suffix: str | None,
    emit_open_steps: str,
    expected_agent_id: str,
    expected_sources: list[str | None],
) -> None:
    input_path = tmp_path / "raw.jsonl"
    output_path = tmp_path / "out" / "events.jsonl"
    entries = [
        _submission("a prompt"),
        _line(0, _message("user", _text("a prompt"))),
        _line(1, _message("assistant", _text("a reply"))),
    ]
    input_path.write_text(render_jsonl(entries))
    environ = {
        "_INPUT_FILE": str(input_path),
        "_OUTPUT_FILE": str(output_path),
        "_MNGR_EMIT_OPEN_STEPS": emit_open_steps,
    }
    if state_dir_suffix is not None:
        environ["MNGR_AGENT_STATE_DIR"] = str(tmp_path) + "/" + state_dir_suffix

    count = convert_module.convert_from_environment(environ)

    records = [json.loads(line) for line in output_path.read_text().splitlines()]
    assert count == len(expected_sources)
    assert records[0] == convert_module.build_header_record(expected_agent_id)
    assert [record.get("source") for record in records] == expected_sources
