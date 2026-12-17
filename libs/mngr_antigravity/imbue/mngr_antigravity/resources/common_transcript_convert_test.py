"""Unit tests for the antigravity common-transcript converter (common_transcript_convert.py).

Exercises ``convert`` and its helpers directly against synthetic raw-transcript
streams on disk, without the surrounding shell script. The shell integration
(common_transcript.sh invoking this module) is covered by common_transcript_test.py.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from imbue.mngr.agents.common_transcript_records import PINNED_ATIF_SCHEMA_VERSION
from imbue.mngr.agents.common_transcript_records import validate_common_transcript_record
from imbue.mngr.agents.trajectory_build import TrajectoryEnrichment
from imbue.mngr.agents.trajectory_build import build_trajectory_from_records
from imbue.mngr.agents.trajectory_build import parse_stream_content
from imbue.mngr_antigravity.resources import common_transcript_convert
from imbue.mngr_antigravity.resources import decode_agy_transcript
from imbue.mngr_antigravity.resources.testing import STATUS_ERROR
from imbue.mngr_antigravity.resources.testing import assistant_step as _assistant_step
from imbue.mngr_antigravity.resources.testing import code_action_event as _code_action
from imbue.mngr_antigravity.resources.testing import conversation_history_event as _conversation_history
from imbue.mngr_antigravity.resources.testing import generator_metadata_blob as _gen_meta
from imbue.mngr_antigravity.resources.testing import generic_tool_event as _generic_tool
from imbue.mngr_antigravity.resources.testing import generic_tool_step as _generic_tool_step
from imbue.mngr_antigravity.resources.testing import make_agent_conversation as _setup
from imbue.mngr_antigravity.resources.testing import make_conversation_db as _make_db
from imbue.mngr_antigravity.resources.testing import planner_response_event as _planner_response
from imbue.mngr_antigravity.resources.testing import trajectory_metadata_blob as _traj_meta
from imbue.mngr_antigravity.resources.testing import transcript_event as _make_event
from imbue.mngr_antigravity.resources.testing import user_input_event as _user_input
from imbue.mngr_antigravity.resources.testing import user_step as _user_step


def _write(input_file: Path, lines: list[Any]) -> None:
    input_file.write_text("\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines) + "\n")


def _records(output_file: Path) -> list[dict[str, Any]]:
    if not output_file.exists():
        return []
    return [json.loads(line) for line in output_file.read_text().splitlines() if line.strip()]


def _steps(output_file: Path) -> list[dict[str, Any]]:
    return [r for r in _records(output_file) if r["type"] == "step"]


def _observations(output_file: Path) -> list[dict[str, Any]]:
    return [r for r in _records(output_file) if r["type"] == "observation"]


def _assert_all_conform(records: list[dict[str, Any]]) -> None:
    for record in records:
        assert validate_common_transcript_record(record) is None, record


def test_stream_opens_with_a_header_record(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, [_user_input("c1", 0, "hi")])
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 2
    assert _records(out_f)[0] == {
        "type": "header",
        "event_id": common_transcript_convert._header_event_id(""),
        "emitter": "antigravity/common_transcript",
        "schema_version": "ATIF-v1.7",
    }


def test_header_ids_differ_between_agents() -> None:
    # Analytics dedupes the fleet by event id, so two agents' headers must not collide.
    assert common_transcript_convert._header_event_id("agent-a") != common_transcript_convert._header_event_id(
        "agent-b"
    )


def test_pinned_schema_version_matches_the_canonical_one() -> None:
    # The converter is stdlib-only and cannot import the canonical schema, so the
    # revision it stamps on the header is a hand-copied constant; this pins it.
    assert common_transcript_convert._SCHEMA_VERSION == PINNED_ATIF_SCHEMA_VERSION


def test_header_is_written_exactly_once_across_two_passes(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    first = _user_input("c1", 0, "hi")
    _write(in_f, [first])
    common_transcript_convert.convert(str(in_f), str(out_f))
    _write(in_f, [first, _planner_response("c1", 1, text="ok")])
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 1

    assert [r["type"] for r in _records(out_f)] == ["header", "step", "step"]


def test_user_input_becomes_a_user_step(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, [_user_input("c1", 0, "  hi  ")])
    common_transcript_convert.convert(str(in_f), str(out_f))
    assert _steps(out_f)[0] == {
        "type": "step",
        "event_id": "c1-0-user",
        "emitter": "antigravity/common_transcript",
        "timestamp": "2026-05-21T07:00:00Z",
        "source": "user",
        "message": "hi",
        # agy's own annotations are ATIF step extras, not top-level record fields.
        "extra": {"conversation_id": "c1", "step_index": 0},
    }
    _assert_all_conform(_records(out_f))


def test_non_string_user_content_is_dropped(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, [_user_input("c1", 0, {"x": 1})])
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 0


def test_planner_response_with_tool_call_and_code_action_pair(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(
        in_f,
        [
            _planner_response(
                "c1",
                1,
                text="running a tool",
                tool_calls=[{"name": "run_command", "args": '{"cmd":"ls"}'}],
            ),
            _code_action("c1", 2, "output text"),
        ],
    )
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 3

    step = _steps(out_f)[0]
    assert step["source"] == "agent"
    assert step["message"] == "running a tool"
    # agy's args arrive as a JSON string; the full decoded object is recorded.
    assert step["tool_calls"] == [
        {"tool_call_id": "c1-1-tc0", "function_name": "run_command", "arguments": {"cmd": "ls"}}
    ]
    # The CODE_ACTION pairs with the preceding tool call's synthetic id.
    assert _observations(out_f)[0]["results"] == [
        {
            "source_call_id": "c1-1-tc0",
            "content": "output text",
            "extra": {
                "is_error": False,
                "tool_name": "run_command",
                "conversation_id": "c1",
                "step_index": 2,
            },
        }
    ]
    _assert_all_conform(_records(out_f))


def test_call_and_code_action_converted_in_separate_passes_still_pair(tmp_path: Path) -> None:
    # Live conversion is incremental: the PLANNER_RESPONSE is usually converted one
    # pass before its CODE_ACTION arrives. On that second pass the planner line is
    # re-read and its step skipped as a duplicate, so the pending call must be
    # recorded BEFORE the dedup skip -- otherwise the result would be dropped for
    # having nothing to attach to.
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    planner = _planner_response("c1", 1, tool_calls=[{"name": "run_command", "args": "{}"}])
    _write(in_f, [planner])
    common_transcript_convert.convert(str(in_f), str(out_f))
    assert _observations(out_f) == []

    _write(in_f, [planner, _code_action("c1", 2, "output text")])
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 1

    result = _observations(out_f)[0]["results"][0]
    assert result["source_call_id"] == "c1-1-tc0"
    assert result["extra"]["tool_name"] == "run_command"
    _assert_all_conform(_records(out_f))


def test_degraded_timestamp_does_not_reorder_a_step_before_its_observation(tmp_path: Path) -> None:
    # The decoder degrades a corrupt created_at to "", and the converter then stamps
    # conversion time (always later than any recorded event). Emission must follow
    # input order regardless: the doc-builder reads append order as authoritative, so
    # an observation appended ahead of its own call's step would lose its pairing.
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(
        in_f,
        [
            _planner_response("c1", 1, tool_calls=[{"name": "run_command", "args": "{}"}], timestamp=""),
            _code_action("c1", 2, "output text"),
        ],
    )
    common_transcript_convert.convert(str(in_f), str(out_f))

    assert [r["type"] for r in _records(out_f)] == ["header", "step", "observation"]
    assert _observations(out_f)[0]["results"][0]["source_call_id"] == "c1-1-tc0"
    _assert_all_conform(_records(out_f))


def test_planner_thinking_becomes_reasoning_content(tmp_path: Path) -> None:
    # decode_agy_transcript.py hangs CortexStepPlannerResponse's thinking on the same
    # PLANNER_RESPONSE record, so it lands on that step with nothing to merge.
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(
        in_f,
        [
            _planner_response(
                "c1",
                1,
                text="here goes",
                thinking="the user wants the file listed",
                tool_calls=[{"name": "run_command", "args": "{}"}],
            )
        ],
    )
    common_transcript_convert.convert(str(in_f), str(out_f))
    step = _steps(out_f)[0]
    assert step["reasoning_content"] == "the user wants the file listed"
    assert step["message"] == "here goes"
    _assert_all_conform(_records(out_f))


def test_planner_response_without_thinking_omits_reasoning_content(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, [_planner_response("c1", 1, text="plain")])
    common_transcript_convert.convert(str(in_f), str(out_f))
    step = _steps(out_f)[0]
    assert "reasoning_content" not in step
    assert "tool_calls" not in step


def test_thinking_only_planner_response_is_still_recorded(tmp_path: Path) -> None:
    # A planner turn that produced only thinking still carries its reasoning.
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, [_planner_response("c1", 1, thinking="just pondering")])
    common_transcript_convert.convert(str(in_f), str(out_f))
    step = _steps(out_f)[0]
    assert step["message"] == ""
    assert step["reasoning_content"] == "just pondering"
    _assert_all_conform(_records(out_f))


def test_large_tool_input_and_output_survive_untruncated(tmp_path: Path) -> None:
    # The ATIF stream is full fidelity: no preview caps on arguments, no output cap.
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    long_command = "echo " + "a" * 500
    long_output = "x" * 5000
    _write(
        in_f,
        [
            _planner_response(
                "c1", 1, tool_calls=[{"name": "run_command", "args": json.dumps({"cmd": long_command})}]
            ),
            _code_action("c1", 2, long_output),
        ],
    )
    common_transcript_convert.convert(str(in_f), str(out_f))
    assert _steps(out_f)[0]["tool_calls"][0]["arguments"] == {"cmd": long_command}
    assert _observations(out_f)[0]["results"][0]["content"] == long_output
    _assert_all_conform(_records(out_f))


def test_code_action_error_status_sets_is_error(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(
        in_f,
        [
            _planner_response("c1", 1, tool_calls=[{"name": "run_command", "args": "{}"}]),
            _code_action("c1", 2, "boom", status="ERROR"),
        ],
    )
    common_transcript_convert.convert(str(in_f), str(out_f))
    assert _observations(out_f)[0]["results"][0]["extra"]["is_error"] is True


def test_code_action_with_non_string_content_is_dropped(tmp_path: Path) -> None:
    # A CODE_ACTION whose content is JSON null (key present, value null) carries no
    # usable output text, so it is dropped rather than emitted as an empty result.
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    code_action_with_null_content = _code_action("c1", 2, "placeholder")
    code_action_with_null_content["content"] = None
    _write(
        in_f,
        [
            _planner_response("c1", 1, tool_calls=[{"name": "run_command", "args": "{}"}]),
            code_action_with_null_content,
        ],
    )
    common_transcript_convert.convert(str(in_f), str(out_f))
    assert _observations(out_f) == []


def test_code_action_without_preceding_tool_call_is_dropped(tmp_path: Path) -> None:
    # ATIF requires source_call_id, and agy's CODE_ACTION carries no id of its own.
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, [_code_action("c1", 2, "orphan")])
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 0


def test_code_action_after_a_native_id_result_does_not_reanswer_the_same_call(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(
        in_f,
        [
            _planner_response("c1", 1, tool_calls=[{"id": "call_1", "name": "run_command", "args": "{}"}]),
            _generic_tool("c1", 2, "done", call_id="call_1"),
            _code_action("c1", 3, "stray"),
        ],
    )
    common_transcript_convert.convert(str(in_f), str(out_f))
    observations = _observations(out_f)
    assert [o["results"][0]["source_call_id"] for o in observations] == ["call_1"]
    assert observations[0]["results"][0]["content"] == "done"


def test_non_generic_record_carrying_a_tool_call_id_pairs_as_a_tool_result(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(
        in_f,
        [
            _planner_response("c1", 1, tool_calls=[{"id": "call_edit", "name": "edit_file", "args": "{}"}]),
            _make_event(
                conv_id="c1",
                step_index=2,
                source="MODEL",
                type_="STEP_TYPE_999",
                content="denied",
                tool_call={"id": "call_edit"},
                status="ERROR",
            ),
        ],
    )
    common_transcript_convert.convert(str(in_f), str(out_f))
    (observation,) = _observations(out_f)
    (result,) = observation["results"]
    assert result["source_call_id"] == "call_edit"
    assert result["content"] == "denied"
    assert result["extra"]["tool_name"] == "edit_file"
    assert result["extra"]["is_error"] is True


def test_unknown_source_type_is_dropped(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, [_conversation_history("c1", 0)])
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 0


def test_events_without_conv_id_or_step_index_are_dropped(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(
        in_f,
        [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "no conv id"},
            {"_mngr_conv_id": "c1", "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "no step index"},
        ],
    )
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 0


def test_dedup_against_existing_output(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, [_user_input("c1", 0, "hi")])
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 2
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 0
    assert len(_records(out_f)) == 2


def test_malformed_line_is_skipped(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, ["{ not valid json", _user_input("c1", 0, "ok")])
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 2


def test_corrupt_existing_output_line_is_skipped(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    out_f.write_text("{corrupt existing line\n")
    _write(in_f, [_user_input("c1", 0, "hi")])
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 2


def test_missing_input_file_returns_zero(tmp_path: Path) -> None:
    out_f = tmp_path / "out.jsonl"
    assert common_transcript_convert.convert(str(tmp_path / "missing.jsonl"), str(out_f)) == 0
    # Not even a header: an agent with no transcript yet has no stream.
    assert not out_f.exists()


def test_parse_arguments_covers_every_native_shape() -> None:
    parse = common_transcript_convert._parse_arguments
    assert parse('{"cmd":"ls"}') == {"cmd": "ls"}
    # An absent/empty native payload means "no arguments", not a raw empty string.
    assert parse("") == {}
    # A string that parses to a non-object, and one that does not parse at all,
    # are both preserved whole rather than dropped.
    assert parse("[1, 2]") == {"_raw": "[1, 2]"}
    assert parse("not json at all") == {"_raw": "not json at all"}
    # An already-decoded object is used verbatim; any other JSON value is dumped.
    assert parse({"cmd": "ls"}) == {"cmd": "ls"}
    assert parse([1, 2]) == {"_raw": "[1,2]"}


def test_non_dict_tool_call_and_non_string_name_are_handled(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, [_planner_response("c1", 1, tool_calls=["not-a-dict", {"name": 7, "args": "{}"}])])
    common_transcript_convert.convert(str(in_f), str(out_f))
    assert _steps(out_f)[0]["tool_calls"] == [{"tool_call_id": "c1-1-tc1", "function_name": "", "arguments": {}}]


def test_non_string_planner_content_becomes_an_empty_message(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, [_planner_response("c1", 1, text={"x": 1})])
    common_transcript_convert.convert(str(in_f), str(out_f))
    assert _steps(out_f)[0]["message"] == ""


def test_missing_timestamp_falls_back_to_conversion_time(tmp_path: Path) -> None:
    # The decoder degrades a corrupt created_at to ""; ATIF still requires a timestamp.
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(in_f, [_user_input("c1", 0, "hi", timestamp="")])
    common_transcript_convert.convert(str(in_f), str(out_f))
    assert _steps(out_f)[0]["timestamp"].endswith("Z")
    _assert_all_conform(_records(out_f))


def test_non_utf8_byte_in_input_does_not_abort(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    # Raw transcript streams can carry arbitrary bytes; a single undecodable byte
    # must not abort the (append-only) conversion pass.
    valid_line = json.dumps(_user_input("c1", 0, "real")).encode()
    in_f.write_bytes(b"\xff\xfe garbage byte line\n" + valid_line + b"\n")
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 2
    assert _steps(out_f)[0]["message"] == "real"


def test_generic_tool_steps_pair_multiple_parallel_calls_by_native_id_across_passes(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    planner = _planner_response(
        "c1",
        1,
        text="checking two files",
        tool_calls=[
            {"id": "call_a", "name": "read_file", "args": '{"Path":"a.txt"}'},
            {"id": "call_b", "name": "run_command", "args": '{"CommandLine":"echo ok"}'},
        ],
    )
    _write(in_f, [planner])
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 2
    step = _steps(out_f)[0]
    assert [tc["tool_call_id"] for tc in step["tool_calls"]] == ["call_a", "call_b"]

    # Results arrive in reverse call order on a subsequent incremental pass, and call_b's
    # GENERIC event omits tool_call.name so the converter recovers it from call_b's registration.
    _write(
        in_f,
        [
            planner,
            _generic_tool("c1", 2, "ok\n", call_id="call_b", tool_name="", exit_code=0),
            _generic_tool("c1", 3, "contents of a", call_id="call_a", tool_name="read_file"),
        ],
    )
    assert common_transcript_convert.convert(str(in_f), str(out_f)) == 2

    obs = _observations(out_f)
    assert len(obs) == 2
    assert obs[0]["results"] == [
        {
            "source_call_id": "call_b",
            "content": "ok\n",
            "extra": {
                "is_error": False,
                "tool_name": "run_command",
                "conversation_id": "c1",
                "step_index": 2,
                "exit_code": 0,
            },
        }
    ]
    assert obs[1]["results"] == [
        {
            "source_call_id": "call_a",
            "content": "contents of a",
            "extra": {
                "is_error": False,
                "tool_name": "read_file",
                "conversation_id": "c1",
                "step_index": 3,
            },
        }
    ]
    _assert_all_conform(_records(out_f))


def test_generic_tool_step_marks_nonzero_exit_code_and_timeout_as_errors(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(
        in_f,
        [
            _planner_response(
                "c1",
                1,
                tool_calls=[
                    {"id": "call_fail", "name": "run_command", "args": '{"CommandLine":"diag-missing"}'},
                    {"id": "call_timeout", "name": "run_command", "args": '{"CommandLine":"sleep 99"}'},
                    {"name": "read_file", "args": '{"Path":"legacy"}'},
                ],
            ),
            # agy marks a completed shell invocation with a non-zero exit code as status DONE;
            # RunCommand.exit_code surfaces the command failure as is_error=True.
            _generic_tool("c1", 2, "Command exited with code 127.", call_id="call_fail", exit_code=127),
            _generic_tool("c1", 3, "Timed out.", call_id="call_timeout", timed_out=True),
            # A GENERIC event whose tool_call lacks a native id falls back to the pending turn call.
            _generic_tool("c1", 4, "legacy body", call_id="", tool_name=""),
        ],
    )
    common_transcript_convert.convert(str(in_f), str(out_f))
    obs = _observations(out_f)
    assert len(obs) == 3
    assert obs[0]["results"][0]["extra"]["is_error"] is True
    assert obs[0]["results"][0]["extra"]["exit_code"] == 127
    assert obs[1]["results"][0]["extra"]["is_error"] is True
    assert obs[2]["results"][0]["source_call_id"] == "c1-1-tc2"
    assert obs[2]["results"][0]["extra"]["tool_name"] == "read_file"
    _assert_all_conform(_records(out_f))


def test_planner_response_stamps_model_name_effort_message_id_and_cache_inclusive_metrics(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(
        in_f,
        [
            _planner_response(
                "c1",
                1,
                text="measured reply",
                model_name="gemini-4-carbon",
                reasoning_effort="high",
                usage={
                    "input_tokens": 1000,
                    "output_tokens": 250,
                    "cache_read_tokens": 3000,
                    "cache_write_tokens": 400,
                    "thinking_output_tokens": 150,
                    "message_id": "msg-abc",
                },
            ),
            # Empty or malformed usage objects must omit metrics rather than fabricate zeros.
            _planner_response("c1", 2, text="unmeasured reply", usage={"message_id": "only-id"}),
        ],
    )
    common_transcript_convert.convert(str(in_f), str(out_f))
    measured, unmeasured = _steps(out_f)
    assert measured["model_name"] == "gemini-4-carbon"
    assert measured["reasoning_effort"] == "high"
    assert measured["extra"]["message_id"] == "msg-abc"
    assert measured["metrics"] == {
        "prompt_tokens": 4400,
        "completion_tokens": 250,
        "cached_tokens": 3000,
        "extra": {
            "cache_creation_input_tokens": 400,
            "reasoning_output_tokens": 150,
        },
    }
    assert "metrics" not in unmeasured
    assert unmeasured["extra"]["message_id"] == "only-id"
    _assert_all_conform(_records(out_f))


def test_sqlite_decode_through_atif_trajectory_build_round_trips_tools_model_and_metrics(tmp_path: Path) -> None:
    conv_id = "11111111-2222-3333-4444-555555555555"
    state_dir, app_data_dir = _setup(
        tmp_path,
        conv_id,
        rows=[
            (0, 14, 3, _user_step("run two checks", seconds=1780000000)),
            (
                1,
                15,
                3,
                _assistant_step(
                    "running both",
                    thinking="check version and missing file",
                    tool_calls=(
                        ("call_1", "run_command", '{"CommandLine":"echo NONCE-7"}'),
                        ("call_2", "read_file", '{"Path":"/missing"}'),
                    ),
                    usage={
                        "input_tokens": 500,
                        "output_tokens": 120,
                        "cache_read_tokens": 1500,
                        "thinking_output_tokens": 80,
                        "message_id": "resp-1",
                    },
                    seconds=1780000005,
                ),
            ),
            (
                2,
                132,
                3,
                _generic_tool_step(
                    "Command exited with code 0.\n\nCommand output:\nNONCE-7\n",
                    call_id="call_1",
                    tool_name="run_command",
                    tool_args='{"CommandLine":"echo NONCE-7"}',
                    run_command_exit_code=0,
                    seconds=1780000006,
                ),
            ),
            (
                3,
                132,
                STATUS_ERROR,
                _generic_tool_step(
                    "",
                    call_id="call_2",
                    tool_name="read_file",
                    tool_args='{"Path":"/missing"}',
                    status=STATUS_ERROR,
                    error_short="file does not exist",
                    seconds=1780000007,
                ),
            ),
        ],
        gen_metadata_rows=[
            (
                0,
                _gen_meta(
                    response_model="gemini-4-carbon",
                    model_display_name="Gemini 4 Carbon (High)",
                    step_indices=(1,),
                ),
            )
        ],
    )

    assert decode_agy_transcript.run_once(state_dir, app_data_dir) == 4
    raw_file = state_dir / "logs" / "antigravity_transcript" / "events.jsonl"
    common_file = tmp_path / "common.jsonl"
    assert common_transcript_convert.convert(str(raw_file), str(common_file), agent_id="agent-roundtrip") == 5

    parsed = parse_stream_content(common_file.read_text(), "common.jsonl")
    built = build_trajectory_from_records(
        parsed,
        enrichment=TrajectoryEnrichment(
            agent_name="antigravity",
            agent_version="1.5.24",
            session_id="agent-roundtrip",
            trajectory_id="traj-roundtrip",
        ),
        subagent_by_call_id={},
    )
    assert built.warnings == ()
    assert len(built.trajectory.steps) == 2
    agent_step = built.trajectory.steps[1]
    assert agent_step.model_name == "gemini-4-carbon"
    assert agent_step.reasoning_effort == "high"
    assert agent_step.metrics is not None
    assert agent_step.metrics.prompt_tokens == 2000
    assert agent_step.metrics.completion_tokens == 120
    assert agent_step.metrics.cached_tokens == 1500
    assert agent_step.observation is not None
    assert [
        (r.source_call_id, (r.extra or {}).get("is_error"), r.content) for r in agent_step.observation.results
    ] == [
        ("call_1", False, "Command exited with code 0.\n\nCommand output:\nNONCE-7\n"),
        ("call_2", True, "file does not exist"),
    ]


def test_sidechain_steps_and_observations_carry_is_sidechain_without_corrupting_root_pairing(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    root = "11111111-1111-1111-1111-111111111111"
    sub = "22222222-2222-2222-2222-222222222222"
    _write(
        in_f,
        [
            _user_input(root, 0, "make a recipe logo"),
            _planner_response(
                root,
                1,
                text="calling image generator",
                tool_calls=[{"name": "invoke_subagent", "args": '{"TypeName":"image-generator"}'}],
                model_name="gemini-4-neon",
                reasoning_effort="high",
            ),
            # Subagent interleaves a user step, tool call, observation, and final reply before root's result arrives.
            _user_input(sub, 0, "draw logo", is_sidechain=True, parent_conv_id=root),
            _planner_response(
                sub,
                1,
                text="drawing",
                tool_calls=[{"id": "sub_call_1", "name": "generate_image", "args": '{"prompt":"logo"}'}],
                model_name="gemini-3.8-flash",
                is_sidechain=True,
                parent_conv_id=root,
            ),
            _generic_tool(
                sub,
                2,
                "saved /tmp/logo.png",
                call_id="sub_call_1",
                tool_name="generate_image",
                is_sidechain=True,
                parent_conv_id=root,
            ),
            _planner_response(
                sub,
                3,
                text="I have generated the image and notified the caller agent.",
                model_name="gemini-3.8-flash",
                is_sidechain=True,
                parent_conv_id=root,
            ),
            # Root's call-id-less CODE_ACTION must still pair with root's pending invoke_subagent call.
            _code_action(root, 2, "subagent finished"),
        ],
    )
    common_transcript_convert.convert(str(in_f), str(out_f))
    _assert_all_conform(_records(out_f))

    steps = _steps(out_f)
    assert len(steps) == 5
    root_user, root_agent, sub_user, sub_call_step, sub_reply_step = steps
    assert "is_sidechain" not in root_user["extra"]
    assert "is_sidechain" not in root_agent["extra"]
    for step in (sub_user, sub_call_step, sub_reply_step):
        assert step["extra"]["is_sidechain"] is True
        assert step["extra"]["parent_conversation_id"] == root

    sub_obs, root_obs = _observations(out_f)
    assert sub_obs["results"][0]["source_call_id"] == "sub_call_1"
    assert sub_obs["results"][0]["extra"]["is_sidechain"] is True
    assert sub_obs["results"][0]["extra"]["parent_conversation_id"] == root

    assert root_obs["results"][0]["source_call_id"] == f"{root}-1-tc0"
    assert root_obs["results"][0]["extra"]["tool_name"] == "invoke_subagent"
    assert "is_sidechain" not in root_obs["results"][0]["extra"]


def test_sqlite_decode_through_atif_trajectory_marks_subagent_sidechain_and_keeps_root_clean(tmp_path: Path) -> None:
    root_id = "11111111-2222-3333-4444-555555555555"
    sub_id = "66666666-7777-8888-9999-aaaaaaaaaaaa"
    state_dir, app_data_dir = _setup(
        tmp_path,
        root_id,
        rows=[
            (0, 14, 3, _user_step("draw a logo", seconds=1780000000)),
            (
                1,
                15,
                3,
                _assistant_step(
                    "Invoking image-generator.",
                    tool_calls=(("call_invoke", "invoke_subagent", '{"TypeName":"image-generator"}'),),
                    seconds=1780000001,
                ),
            ),
            (
                2,
                132,
                3,
                _generic_tool_step(
                    "Subagent completed",
                    call_id="call_invoke",
                    tool_name="invoke_subagent",
                    seconds=1780000005,
                ),
            ),
        ],
        gen_metadata_rows=[
            (
                0,
                _gen_meta(
                    response_model="gemini-4-neon", model_display_name="Gemini 4 Neon (High)", step_indices=(1,)
                ),
            )
        ],
        trajectory_metadata=_traj_meta(root_conversation_id=root_id),
    )
    _make_db(
        app_data_dir / "conversations" / f"{sub_id}.db",
        rows=[
            (
                0,
                15,
                3,
                _assistant_step(
                    "I have generated the image and notified the caller agent.",
                    seconds=1780000003,
                ),
            )
        ],
        gen_metadata_rows=[
            (
                0,
                _gen_meta(
                    response_model="gemini-3.8-flash",
                    model_display_name="Gemini 3.8 Flash (Medium)",
                    step_indices=(0,),
                ),
            )
        ],
        trajectory_metadata=_traj_meta(
            parent_conversation_id=root_id,
            root_conversation_id=root_id,
            subagent_type="image-generator",
            subagent_role="Image Generator",
            nesting_depth=1,
        ),
    )
    (state_dir / "antigravity_conversation_ids").write_text(f"{root_id}\n{sub_id}\n")

    assert decode_agy_transcript.run_once(state_dir, app_data_dir) == 4
    raw_file = state_dir / "logs" / "antigravity_transcript" / "events.jsonl"
    common_file = tmp_path / "common.jsonl"
    common_transcript_convert.convert(str(raw_file), str(common_file), agent_id="agent-subagent-roundtrip")
    _assert_all_conform(_records(common_file))

    parsed = parse_stream_content(common_file.read_text(), "common.jsonl")
    built = build_trajectory_from_records(
        parsed,
        enrichment=TrajectoryEnrichment(
            agent_name="antigravity",
            agent_version="1.5.25",
            session_id="agent-subagent-roundtrip",
            trajectory_id="traj-subagent-roundtrip",
        ),
        subagent_by_call_id={},
    )
    assert built.warnings == ()
    agent_steps = [step for step in built.trajectory.steps if step.source == "agent"]
    assert len(agent_steps) == 2
    root_step, sub_step = agent_steps
    assert root_step.model_name == "gemini-4-neon"
    assert (root_step.extra or {}).get("is_sidechain") is None
    assert sub_step.model_name == "gemini-3.8-flash"
    assert (sub_step.extra or {}).get("is_sidechain") is True
    assert (sub_step.extra or {}).get("parent_conversation_id") == root_id


def test_agent_steps_and_observations_are_stamped_when_their_step_finished(tmp_path: Path) -> None:
    in_f, out_f = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    _write(
        in_f,
        [
            _user_input("c1", 0, "hi", timestamp="2026-12-15T02:10:39.968167Z"),
            _planner_response(
                "c1",
                1,
                tool_calls=[{"id": "call_1", "name": "run_command", "args": "{}"}],
                timestamp="2026-12-15T02:10:39.984103Z",
                completed_at="2026-12-15T02:10:44.724987Z",
            ),
            _generic_tool(
                "c1",
                2,
                "ok",
                call_id="call_1",
                timestamp="2026-12-15T02:10:44.616372Z",
                completed_at="2026-12-15T02:10:44.740311Z",
            ),
            _planner_response("c1", 3, text="done", timestamp="2026-12-15T02:10:44.744131Z"),
        ],
    )
    common_transcript_convert.convert(str(in_f), str(out_f))

    user_step, tool_step, answer_step = _steps(out_f)
    assert user_step["timestamp"] == "2026-12-15T02:10:39.968167Z"
    assert tool_step["timestamp"] == "2026-12-15T02:10:44.724987Z"
    assert _observations(out_f)[0]["timestamp"] == "2026-12-15T02:10:44.740311Z"
    # A step that carries no finish keeps its creation time.
    assert answer_step["timestamp"] == "2026-12-15T02:10:44.744131Z"
    _assert_all_conform(_records(out_f))
