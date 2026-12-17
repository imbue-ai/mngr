"""Unit tests for the agy SQLite conversation decoder.

Builds synthetic ``gemini_coder.Step`` protobuf blobs (the inverse of the decoder's
wire-walk) and a minimal ``steps`` table, then exercises decoding, terminal-status gating,
per-conversation offset persistence, and conversation-id scoping.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from imbue.mngr_antigravity.resources import decode_agy_transcript as dat
from imbue.mngr_antigravity.resources.testing import STATUS_CANCELED
from imbue.mngr_antigravity.resources.testing import STATUS_ERROR
from imbue.mngr_antigravity.resources.testing import assistant_step as _assistant_step
from imbue.mngr_antigravity.resources.testing import error_step as _error_step
from imbue.mngr_antigravity.resources.testing import generator_metadata_blob as _gen_meta
from imbue.mngr_antigravity.resources.testing import generic_tool_step as _generic_tool_step
from imbue.mngr_antigravity.resources.testing import make_agent_conversation as _setup
from imbue.mngr_antigravity.resources.testing import make_conversation_db as _make_db
from imbue.mngr_antigravity.resources.testing import step_blob as _step
from imbue.mngr_antigravity.resources.testing import tool_call_step as _tool_call_step
from imbue.mngr_antigravity.resources.testing import trajectory_metadata_blob as _traj_meta
from imbue.mngr_antigravity.resources.testing import user_step as _user_step


def _read_events(state_dir: Path) -> list[dict[str, object]]:
    output = state_dir / "logs" / "antigravity_transcript" / "events.jsonl"
    if not output.is_file():
        return []
    return [json.loads(line) for line in output.read_text().splitlines() if line.strip()]


_CONV = "abcdef01-2345-6789-abcd-ef0123456789"


def test_decode_user_input_extracts_clean_query() -> None:
    record = dat.decode_step(_CONV, 0, 14, 3, _user_step("hello there", seconds=1780000000))
    assert record["type"] == "USER_INPUT"
    assert record["source"] == "USER_EXPLICIT"
    assert record["status"] == "DONE"
    assert record["content"] == "hello there"
    assert record["created_at"] == "2026-05-28T20:26:40.000000Z"
    assert record["_mngr_conv_id"] == _CONV


def test_decode_planner_response_includes_thinking() -> None:
    record = dat.decode_step(_CONV, 2, 15, 3, _assistant_step("the answer", thinking="hmm"))
    assert record["type"] == "PLANNER_RESPONSE"
    assert record["source"] == "MODEL"
    assert record["content"] == "the answer"
    assert record["thinking"] == "hmm"


def test_decode_planner_response_extracts_tool_calls() -> None:
    blob = _assistant_step(
        "running it",
        tool_calls=(("run_command", '{"CommandLine":"uv --version"}'), ("call_2", "read_file", '{"path":"x"}')),
    )
    record = dat.decode_step(_CONV, 3, 15, 3, blob)
    assert record["tool_calls"] == [
        {"name": "run_command", "args": '{"CommandLine":"uv --version"}'},
        {"id": "call_2", "name": "read_file", "args": '{"path":"x"}'},
    ]


def test_decode_planner_response_extracts_model_usage_and_fallback_model_info() -> None:
    blob = _assistant_step(
        "counted",
        usage={
            "input_tokens": 1200,
            "output_tokens": 350,
            "cache_read_tokens": 4000,
            "cache_write_tokens": 500,
            "thinking_output_tokens": 200,
            "message_id": "msg-99",
        },
        model_info_name="gemini-4-carbon",
    )
    record = dat.decode_step(_CONV, 1, 15, 3, blob)
    assert record["model_name"] == "gemini-4-carbon"
    assert record["usage"] == {
        "input_tokens": 1200,
        "output_tokens": 350,
        "cache_read_tokens": 4000,
        "cache_write_tokens": 500,
        "thinking_output_tokens": 200,
        "message_id": "msg-99",
    }


def test_decode_model_usage_handles_empty_and_split_output_counters() -> None:
    # An empty ModelUsageStats sub-message must not fabricate zero token metrics.
    empty_usage_step = _assistant_step("no counters", usage={})
    assert "usage" not in dat.decode_step(_CONV, 1, 15, 3, empty_usage_step)

    # When output_tokens (f3) is omitted, thinking + response output counters sum to output_tokens.
    split_output_step = _assistant_step(
        "split counters",
        usage={"thinking_output_tokens": 90, "response_output_tokens": 60},
    )
    assert dat.decode_step(_CONV, 1, 15, 3, split_output_step)["usage"] == {
        "input_tokens": 0,
        "output_tokens": 150,
        "cache_read_tokens": 0,
        "thinking_output_tokens": 90,
    }


def test_decode_generic_tool_step_extracts_result_call_id_and_exit_code() -> None:
    blob = _generic_tool_step(
        "Command exited with code 127.\n\nCommand output:\nzsh: command not found: missing",
        call_id="call_abc",
        tool_name="run_command",
        tool_args='{"CommandLine":"missing"}',
        run_command_exit_code=127,
    )
    record = dat.decode_step(_CONV, 4, 132, 3, blob)
    assert record["type"] == "GENERIC"
    assert record["status"] == "DONE"
    assert record["tool_call"] == {"id": "call_abc", "name": "run_command", "args": '{"CommandLine":"missing"}'}
    assert record["content"] == "Command exited with code 127.\n\nCommand output:\nzsh: command not found: missing"
    assert record["exit_code"] == 127


def test_decode_generic_tool_step_handles_signed_exit_code_timeout_and_unknown_exit() -> None:
    canceled = _generic_tool_step(
        "Command was terminated.",
        call_id="call_sig",
        status=STATUS_CANCELED,
        run_command_exit_code=-1,
        run_command_timed_out=True,
    )
    record = dat.decode_step(_CONV, 5, 132, STATUS_CANCELED, canceled)
    assert record["status"] == "CANCELED"
    assert record["exit_code"] == -1
    assert record["timed_out"] is True

    backgrounded = _generic_tool_step(
        "Backgrounded.",
        call_id="call_bg",
        run_command_exit_code_unknown=True,
    )
    bg_record = dat.decode_step(_CONV, 6, 132, 3, backgrounded)
    assert "exit_code" not in bg_record


def test_decode_generic_tool_step_falls_back_to_step_error_and_preserves_empty_output() -> None:
    failed = _generic_tool_step(
        "",
        call_id="call_read",
        tool_name="read_file",
        tool_args='{"Path":"/missing"}',
        status=STATUS_ERROR,
        error_short="file does not exist",
        error_full="open /missing: no such file or directory",
    )
    record = dat.decode_step(_CONV, 7, 132, STATUS_ERROR, failed)
    assert record["status"] == "ERROR"
    assert record["content"] == "file does not exist"

    silent = _generic_tool_step("", call_id="call_silent", tool_name="update_steps")
    silent_record = dat.decode_step(_CONV, 8, 132, 3, silent)
    assert silent_record["content"] == ""


def test_decode_non_generic_step_surfaces_tool_call_and_step_error_only_when_present() -> None:
    failed = _tool_call_step(5, call_id="call_edit", tool_name="edit_file", status=STATUS_ERROR, error_short="denied")
    failed_record = dat.decode_step(_CONV, 9, 5, STATUS_ERROR, failed)
    assert failed_record["tool_call"] == {"id": "call_edit", "name": "edit_file", "args": "{}"}
    assert failed_record["content"] == "denied"

    succeeded = dat.decode_step(_CONV, 10, 5, 3, _tool_call_step(5, call_id="call_ok", tool_name="edit_file"))
    assert succeeded["tool_call"] == {"id": "call_ok", "name": "edit_file", "args": "{}"}
    assert "content" not in succeeded

    unattributed = dat.decode_step(_CONV, 11, 5, 3, _tool_call_step(5, error_short="ignored"))
    assert "tool_call" not in unattributed
    assert "content" not in unattributed


def test_stream_conversation_resolves_model_and_effort_from_gen_metadata(tmp_path: Path) -> None:
    state_dir, app_data_dir = _setup(
        tmp_path,
        _CONV,
        [
            (0, 14, 3, _user_step("run check")),
            # idx 1 resolves via packed step_indices on gen_metadata idx 0.
            (1, 15, 3, _assistant_step("first", usage={"input_tokens": 100, "output_tokens": 20})),
            # idx 2 resolves via metadata.source_trajectory_step_info.metadata_index == 1.
            (2, 15, 3, _assistant_step("second", metadata_index=1)),
            # idx 3 resolves via matching ModelUsageStats.message_id on gen_metadata idx 2.
            (3, 15, 3, _assistant_step("third", usage={"input_tokens": 50, "message_id": "resp-3"})),
        ],
        gen_metadata_rows=[
            (
                0,
                _gen_meta(
                    response_model="gemini-4-carbon",
                    model_display_name="Gemini 4 Carbon (High)",
                    step_indices=(1,),
                    packed_step_indices=True,
                ),
            ),
            (
                1,
                _gen_meta(
                    model_display_name="Gemini 4 Carbon (Medium)",
                    thinking_level=4,
                ),
            ),
            (
                2,
                _gen_meta(
                    response_model="gemini-4-neon",
                    model_display_name="Custom Preview (Beta)",
                    step_indices=(99,),
                    packed_step_indices=False,
                    message_id="resp-3",
                ),
            ),
            # A truncated gen_metadata blob must be skipped without aborting step streaming.
            (3, b"\x0a\x99truncated"),
        ],
    )
    assert dat.run_once(state_dir, app_data_dir) == 4
    events = _read_events(state_dir)
    assert events[1]["model_name"] == "gemini-4-carbon"
    assert events[1]["reasoning_effort"] == "high"
    assert events[2]["model_name"] == "Gemini 4 Carbon"
    assert events[2]["reasoning_effort"] == "medium"
    assert events[3]["model_name"] == "gemini-4-neon"
    assert "reasoning_effort" not in events[3]


_SETTLE_DELAYS = (0.01, 0.02, 0.03)


def test_stream_conversation_waits_for_gen_metadata_committed_by_a_concurrent_wal_writer(tmp_path: Path) -> None:
    db_path = tmp_path / f"{_CONV}.db"
    _make_db(db_path, [(0, 14, 3, _user_step("go")), (1, 15, 3, _assistant_step("done"))], gen_metadata_rows=[])
    writer = sqlite3.connect(db_path)
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        sleeps: list[float] = []

        def commit_gen_metadata_on_second_sleep(delay: float) -> None:
            sleeps.append(delay)
            if len(sleeps) == 2:
                blob = _gen_meta(response_model="gemini-4-carbon", thinking_level=2, step_indices=(1,))
                writer.execute("INSERT INTO gen_metadata (idx, data, size) VALUES (0, ?, ?)", (blob, len(blob)))
                writer.commit()

        lines, new_offset = dat.stream_conversation(
            db_path, _CONV, -1, metadata_settle_delays=_SETTLE_DELAYS, sleep=commit_gen_metadata_on_second_sleep
        )
    finally:
        writer.close()
    assert sleeps == [0.01, 0.02]
    assert new_offset == 1
    planner = json.loads(lines[1])
    assert planner["model_name"] == "gemini-4-carbon"
    assert planner["reasoning_effort"] == "high"


def test_stream_conversation_emits_steps_without_model_once_the_shared_settle_budget_runs_out(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / f"{_CONV}.db"
    _make_db(
        db_path,
        [(0, 15, 3, _assistant_step("first")), (1, 15, 3, _assistant_step("second"))],
        gen_metadata_rows=[],
    )
    sleeps: list[float] = []
    lines, new_offset = dat.stream_conversation(
        db_path, _CONV, -1, metadata_settle_delays=_SETTLE_DELAYS, sleep=sleeps.append
    )
    # Both unresolved steps share one schedule rather than each waiting it out.
    assert sleeps == list(_SETTLE_DELAYS)
    assert new_offset == 1
    records = [json.loads(line) for line in lines]
    assert [record["content"] for record in records] == ["first", "second"]
    assert all("model_name" not in record for record in records)


def test_stream_conversation_does_not_wait_without_gen_metadata_table_or_when_already_resolved(
    tmp_path: Path,
) -> None:
    sleeps: list[float] = []
    legacy_db = tmp_path / "legacy.db"
    _make_db(legacy_db, [(0, 15, 3, _assistant_step("legacy"))])
    legacy_lines, _ = dat.stream_conversation(
        legacy_db, _CONV, -1, metadata_settle_delays=_SETTLE_DELAYS, sleep=sleeps.append
    )
    assert "model_name" not in json.loads(legacy_lines[0])

    resolved_db = tmp_path / "resolved.db"
    _make_db(
        resolved_db,
        [(0, 15, 3, _assistant_step("resolved"))],
        gen_metadata_rows=[(0, _gen_meta(response_model="gemini-4-carbon", step_indices=(0,)))],
    )
    resolved_lines, _ = dat.stream_conversation(
        resolved_db, _CONV, -1, metadata_settle_delays=_SETTLE_DELAYS, sleep=sleeps.append
    )
    assert json.loads(resolved_lines[0])["model_name"] == "gemini-4-carbon"
    assert sleeps == []


def test_decode_planner_response_without_tool_calls_omits_the_key() -> None:
    record = dat.decode_step(_CONV, 2, 15, 3, _assistant_step("just text"))
    assert "tool_calls" not in record


def test_decode_unknown_type_falls_back_to_numeric_name() -> None:
    record = dat.decode_step(_CONV, 1, 21, 3, _step(21, 3, source=2))
    assert record["type"] == "STEP_TYPE_21"
    assert "content" not in record


def test_run_once_emits_user_and_assistant_turn(tmp_path: Path) -> None:
    state_dir, app_data_dir = _setup(
        tmp_path,
        _CONV,
        # idx 1 is CONVERSATION_HISTORY (type 98): emitted to raw, dropped by common_transcript.
        [
            (0, 14, 3, _user_step("remember SECRET-42")),
            (1, 98, 3, _step(98, 3, source=5)),
            (2, 15, 3, _assistant_step("ok SECRET-42 noted")),
        ],
    )
    emitted = dat.run_once(state_dir, app_data_dir)
    assert emitted == 3
    events = _read_events(state_dir)
    assert [e["type"] for e in events] == ["USER_INPUT", "CONVERSATION_HISTORY", "PLANNER_RESPONSE"]
    assert events[0]["content"] == "remember SECRET-42"
    assert events[2]["content"] == "ok SECRET-42 noted"


def test_run_once_stops_at_non_terminal_step_then_resumes(tmp_path: Path) -> None:
    state_dir, app_data_dir = _setup(
        tmp_path,
        _CONV,
        # idx 1 is still GENERATING (status 8): not terminal, so it is not emitted yet.
        [
            (0, 14, 3, _user_step("question")),
            (1, 15, 8, _assistant_step("partial...", status=8)),
        ],
    )
    # Only the terminal user step is emitted on the first pass.
    assert dat.run_once(state_dir, app_data_dir) == 1
    assert [e["type"] for e in _read_events(state_dir)] == ["USER_INPUT"]

    # The assistant step settles to DONE: rewrite the row, and a second pass picks it up once.
    db_path = app_data_dir / "conversations" / f"{_CONV}.db"
    db_path.unlink()
    _make_db(db_path, [(0, 14, 3, _user_step("question")), (1, 15, 3, _assistant_step("complete answer"))])
    assert dat.run_once(state_dir, app_data_dir) == 1
    assert [e["type"] for e in _read_events(state_dir)] == ["USER_INPUT", "PLANNER_RESPONSE"]
    assert _read_events(state_dir)[1]["content"] == "complete answer"


def test_offset_persists_so_second_pass_emits_nothing(tmp_path: Path) -> None:
    state_dir, app_data_dir = _setup(tmp_path, _CONV, [(0, 14, 3, _user_step("hi"))])
    assert dat.run_once(state_dir, app_data_dir) == 1
    assert dat.run_once(state_dir, app_data_dir) == 0
    assert len(_read_events(state_dir)) == 1


def test_only_conversations_in_ids_file_are_read(tmp_path: Path) -> None:
    state_dir, app_data_dir = _setup(tmp_path, _CONV, [(0, 14, 3, _user_step("tracked"))])
    other = "ffffffff-1111-2222-3333-444444444444"
    _make_db(app_data_dir / "conversations" / f"{other}.db", [(0, 14, 3, _user_step("foreign"))])
    dat.run_once(state_dir, app_data_dir)
    assert [e["content"] for e in _read_events(state_dir)] == ["tracked"]


def test_malformed_and_duplicate_ids_lines_are_ignored(tmp_path: Path) -> None:
    state_dir, app_data_dir = _setup(tmp_path, _CONV, [(0, 14, 3, _user_step("hi"))])
    (state_dir / "antigravity_conversation_ids").write_text(f"not-a-uuid\n{_CONV}\n{_CONV}\n")
    assert dat.run_once(state_dir, app_data_dir) == 1


def test_missing_db_is_skipped(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    app_data_dir = tmp_path / "appdata"
    (app_data_dir / "conversations").mkdir(parents=True)
    state_dir.mkdir(parents=True)
    (state_dir / "antigravity_conversation_ids").write_text(_CONV + "\n")
    assert dat.run_once(state_dir, app_data_dir) == 0


def test_truncated_payload_is_skipped(tmp_path: Path) -> None:
    full = _user_step("complete")
    # idx 1's blob is truncated mid-field (still being written).
    state_dir, app_data_dir = _setup(tmp_path, _CONV, [(0, 14, 3, full), (1, 14, 3, full[:-3])])
    # Step 0 emits; step 1 is truncated so the pass stops there without advancing past it.
    assert dat.run_once(state_dir, app_data_dir) == 1
    assert [e["content"] for e in _read_events(state_dir)] == ["complete"]


# Error/edge branches and CLI entrypoint coverage.


def test_decode_error_message_extracts_text() -> None:
    record = dat.decode_step(_CONV, 3, 17, 3, _error_step("server is busy"))
    assert record["type"] == "ERROR_MESSAGE"
    assert record["content"] == "server is busy"


def test_decode_error_message_prefers_short_error_over_generic_user_error_message() -> None:
    blob = _error_step(
        "Agent execution terminated due to error.",
        short_error="RESOURCE_EXHAUSTED (code 429): spend cap reached",
        full_error="HTTP 429 full trace",
    )
    record = dat.decode_step(_CONV, 3, 17, 7, blob)
    assert record["content"] == "RESOURCE_EXHAUSTED (code 429): spend cap reached"

    full_only = _error_step("", full_error="HTTP 500 internal error")
    assert dat.decode_step(_CONV, 4, 17, 7, full_only)["content"] == "HTTP 500 internal error"


def test_run_once_marks_subagents_from_trajectory_metadata_blob_before_statusline_and_across_new_roots(
    tmp_path: Path,
) -> None:
    root_a = "11111111-1111-1111-1111-111111111111"
    root_b = "22222222-2222-2222-2222-222222222222"
    subagent = "33333333-3333-3333-3333-333333333333"
    nested_subagent = "44444444-4444-4444-4444-444444444444"

    state_dir, app_data_dir = _setup(
        tmp_path,
        root_a,
        [(0, 14, 3, _user_step("first root"))],
        trajectory_metadata=_traj_meta(root_conversation_id=root_a),
    )
    _make_db(
        app_data_dir / "conversations" / f"{subagent}.db",
        [(0, 15, 3, _assistant_step("generated image"))],
        trajectory_metadata=_traj_meta(
            parent_conversation_id=root_a,
            root_conversation_id=root_a,
            subagent_type="image-generator",
            subagent_role="Image Generator",
            nesting_depth=1,
        ),
    )
    _make_db(
        app_data_dir / "conversations" / f"{nested_subagent}.db",
        [(0, 15, 3, _assistant_step("nested reply"))],
        trajectory_metadata=_traj_meta(
            parent_conversation_id=subagent,
            root_conversation_id=root_a,
            nesting_depth=2,
        ),
    )
    # Even when root_conversation has moved on to a newer root (e.g. after /new), root_a's
    # trajectory_metadata_blob identifies it as a root conversation rather than a sidechain.
    (state_dir / "root_conversation").write_text(root_b)
    (state_dir / "antigravity_conversation_ids").write_text(f"{root_a}\n{subagent}\n{nested_subagent}\n")

    assert dat.run_once(state_dir, app_data_dir) == 3
    events_by_conv = {event["_mngr_conv_id"]: event for event in _read_events(state_dir)}

    assert "_mngr_is_sidechain" not in events_by_conv[root_a]
    assert "_mngr_parent_conv_id" not in events_by_conv[root_a]

    assert events_by_conv[subagent]["_mngr_is_sidechain"] is True
    assert events_by_conv[subagent]["_mngr_parent_conv_id"] == root_a

    assert events_by_conv[nested_subagent]["_mngr_is_sidechain"] is True
    assert events_by_conv[nested_subagent]["_mngr_parent_conv_id"] == subagent


def test_run_once_falls_back_to_hook_lineage_without_guessing_from_root_conversation(
    tmp_path: Path,
) -> None:
    root = "11111111-1111-1111-1111-111111111111"
    hook_sub = "22222222-2222-2222-2222-222222222222"
    hook_root_only_sub = "33333333-3333-3333-3333-333333333333"
    other_main = "44444444-4444-4444-4444-444444444444"

    state_dir, app_data_dir = _setup(tmp_path, root, [(0, 14, 3, _user_step("main"))])
    _make_db(app_data_dir / "conversations" / f"{hook_sub}.db", [(0, 15, 3, _assistant_step("via hook parent"))])
    _make_db(
        app_data_dir / "conversations" / f"{hook_root_only_sub}.db",
        [(0, 15, 3, _assistant_step("via hook root only"))],
    )
    _make_db(app_data_dir / "conversations" / f"{other_main}.db", [(0, 14, 3, _user_step("after /clear"))])
    (state_dir / "antigravity_conversation_ids").write_text(
        f"{root}\n{hook_sub}\n{hook_root_only_sub}\n{other_main}\n"
    )
    (state_dir / "antigravity_conversation_parents").write_text(
        f"{hook_sub} {root}\n{hook_root_only_sub}\nmalformed line here\n"
    )
    (state_dir / "root_conversation").write_text(root)

    assert dat.run_once(state_dir, app_data_dir) == 4
    events_by_conv = {event["_mngr_conv_id"]: event for event in _read_events(state_dir)}

    assert "_mngr_is_sidechain" not in events_by_conv[root]
    assert events_by_conv[hook_sub]["_mngr_is_sidechain"] is True
    assert events_by_conv[hook_sub]["_mngr_parent_conv_id"] == root
    assert events_by_conv[hook_root_only_sub]["_mngr_is_sidechain"] is True
    assert "_mngr_parent_conv_id" not in events_by_conv[hook_root_only_sub]
    # A conversation with no db metadata and no hook lineage stays on the main lane even when
    # root_conversation names a different id (e.g. before statusline updates after /clear).
    assert "_mngr_is_sidechain" not in events_by_conv[other_main]
    assert "_mngr_parent_conv_id" not in events_by_conv[other_main]


def test_stream_conversation_does_not_emit_root_id_as_parent_when_only_root_is_known(tmp_path: Path) -> None:
    root_id = "11111111-0000-0000-0000-000000000000"
    db_path = tmp_path / f"{_LINEAGE_SUB_ID}.db"
    _make_db(
        db_path,
        [(0, 15, 3, _assistant_step("nested without f5"))],
        trajectory_metadata=_traj_meta(root_conversation_id=root_id),
    )
    lines, _ = dat.stream_conversation(db_path, _LINEAGE_SUB_ID, -1)
    record = json.loads(lines[0])
    assert record["_mngr_is_sidechain"] is True
    assert "_mngr_parent_conv_id" not in record


_LINEAGE_SUB_ID = "aaaaaaaa-0000-0000-0000-000000000001"
_LINEAGE_PARENT_ID = "bbbbbbbb-0000-0000-0000-000000000002"


@pytest.mark.parametrize(
    "trajectory_metadata",
    [_traj_meta(subagent_type="research"), _traj_meta(nesting_depth=1)],
    ids=["subagent_spec_only", "nesting_depth_only"],
)
def test_stream_conversation_marks_subagent_with_only_subagent_spec_or_nesting_depth(
    tmp_path: Path, trajectory_metadata: bytes
) -> None:
    db_path = tmp_path / f"{_LINEAGE_SUB_ID}.db"
    _make_db(db_path, [(0, 15, 3, _assistant_step("subagent reply"))], trajectory_metadata=trajectory_metadata)
    lines, _ = dat.stream_conversation(db_path, _LINEAGE_SUB_ID, -1, parent_conv_id_fallback=_LINEAGE_PARENT_ID)
    record = json.loads(lines[0])
    assert record["_mngr_is_sidechain"] is True
    assert record["_mngr_parent_conv_id"] == _LINEAGE_PARENT_ID


def test_stream_conversation_falls_back_to_caller_lineage_on_a_truncated_metadata_blob(tmp_path: Path) -> None:
    corrupt_db = tmp_path / "corrupt_meta.db"
    _make_db(corrupt_db, [(0, 15, 3, _assistant_step("fallback"))], trajectory_metadata=b"\x0a\x99truncated")
    lines, _ = dat.stream_conversation(
        corrupt_db, _LINEAGE_SUB_ID, -1, is_sidechain_fallback=True, parent_conv_id_fallback=_LINEAGE_PARENT_ID
    )
    record = json.loads(lines[0])
    assert record["_mngr_is_sidechain"] is True
    assert record["_mngr_parent_conv_id"] == _LINEAGE_PARENT_ID


def test_iso_timestamp_handles_missing_and_partial_metadata() -> None:
    # No metadata at all.
    assert dat._iso_timestamp(None, field_number=dat._METADATA_CREATED_AT) == ""
    # Metadata present but no created_at (only source f3 = 0x18 0x05).
    assert dat._iso_timestamp(b"\x18\x05", field_number=dat._METADATA_CREATED_AT) == ""
    # created_at present (f1) but empty, so no seconds (f1.f1).
    assert dat._iso_timestamp(b"\x0a\x00", field_number=dat._METADATA_CREATED_AT) == ""


def test_iso_timestamp_tolerates_out_of_range_seconds() -> None:
    """A seconds value outside the platform time_t range degrades to "" instead of raising.

    ``time.gmtime`` raises OverflowError (or OSError on some libc) for an out-of-range value;
    created_at is informational, so an out-of-range value -- from a corrupt or truncated payload
    -- must not propagate out and abort the whole pass (see
    test_decode_step_with_garbage_timestamp_does_not_raise / the run_once resilience test).
    """
    # Pull the metadata sub-message (with created_at.seconds = 2**63, past time_t) back out of a
    # built step, then render it directly -- the same value decode_step would hand _iso_timestamp.
    metadata = dat._first_message(_user_step("x", seconds=2**63), dat._STEP_METADATA)
    assert metadata is not None
    assert dat._iso_timestamp(metadata, field_number=dat._METADATA_CREATED_AT) == ""


def test_decode_step_with_garbage_timestamp_does_not_raise() -> None:
    """decode_step keeps the step's content and emits an empty created_at for a bad timestamp."""
    record = dat.decode_step(_CONV, 0, 14, 3, _user_step("survives", seconds=2**63))
    assert record["content"] == "survives"
    assert record["created_at"] == ""


def test_run_once_garbage_timestamp_does_not_blackout_other_conversations(tmp_path: Path) -> None:
    """One step with an out-of-range timestamp must not abort the pass for every conversation.

    Before the _iso_timestamp guard, the OverflowError escaped run_once (which catches only
    sqlite3.Error), so a single corrupt timestamp emitted nothing and -- since the offset never
    advanced -- blacked out the whole agent's transcript on every cycle. The bad conversation
    sorts first here, so a regression would also starve the good one.
    """
    bad = "aaaaaaaa-0000-0000-0000-000000000000"
    good = "bbbbbbbb-0000-0000-0000-000000000000"
    state_dir, app_data_dir = _setup(tmp_path, bad, [(0, 14, 3, _user_step("from bad", seconds=2**63))])
    _make_db(app_data_dir / "conversations" / f"{good}.db", [(0, 14, 3, _user_step("from good"))])
    (state_dir / "antigravity_conversation_ids").write_text(f"{bad}\n{good}\n")
    assert dat.run_once(state_dir, app_data_dir) == 2
    events = _read_events(state_dir)
    assert {e["content"] for e in events} == {"from bad", "from good"}
    assert all(e["created_at"] == "" for e in events if e["content"] == "from bad")


def test_iter_fields_handles_fixed_width_and_rejects_invalid_wire() -> None:
    # field 1 as fixed64 (wire 1, tag 0x09) then fixed32 (wire 5, tag 0x0d).
    fields = list(dat._iter_fields(b"\x09" + b"\x00" * 8 + b"\x0d" + b"\x01" * 4))
    assert [(f, w) for f, w, _v in fields] == [(1, 1), (1, 5)]
    # An unsupported wire type (3) cannot appear in a well-formed blob, so it is treated as
    # truncation/corruption: raise _TruncatedError so the caller skips and retries the step
    # rather than silently dropping every field that follows.
    with pytest.raises(dat._TruncatedError):
        list(dat._iter_fields(b"\x0b"))


def test_read_varint_rejects_truncated_and_overlong_varints() -> None:
    # A single continuation byte with no following byte: the varint runs past the end.
    with pytest.raises(dat._TruncatedError):
        list(dat._iter_fields(b"\x80"))
    # Eleven continuation bytes: the varint never terminates within 10 bytes.
    with pytest.raises(dat._TruncatedError):
        list(dat._iter_fields(b"\x80" * 11))


def test_iter_fields_rejects_truncated_fixed_width_fields() -> None:
    """A blob ending mid fixed64/fixed32 must raise _TruncatedError, like a truncated length field.

    Without the bounds check a short ``blob[i : i + 8]`` slice is yielded silently and the index
    advances past the end, so a step truncated mid-write would be emitted with corrupt data and
    its offset advanced -- never retried. fixed64 has tag 0x09 (field 1, wire 1); fixed32 0x0d
    (field 1, wire 5).
    """
    # fixed64 claims 8 trailing bytes but only 7 are present.
    with pytest.raises(dat._TruncatedError):
        list(dat._iter_fields(b"\x09" + b"\x00" * 7))
    # fixed32 claims 4 trailing bytes but only 3 are present.
    with pytest.raises(dat._TruncatedError):
        list(dat._iter_fields(b"\x0d" + b"\x01" * 3))


def test_run_once_skips_a_corrupt_db_but_keeps_others(tmp_path: Path) -> None:
    state_dir, app_data_dir = _setup(tmp_path, _CONV, [(0, 14, 3, _user_step("ok"))])
    corrupt = "ffffffff-0000-0000-0000-000000000000"
    (app_data_dir / "conversations" / f"{corrupt}.db").write_bytes(b"this is not a sqlite database")
    (state_dir / "antigravity_conversation_ids").write_text(f"{_CONV}\n{corrupt}\n")
    # The corrupt db raises sqlite3.Error and is skipped; the good conversation still emits.
    assert dat.run_once(state_dir, app_data_dir) == 1
    assert [event["content"] for event in _read_events(state_dir)] == ["ok"]


def test_read_offset_resets_on_a_corrupt_offset_file(tmp_path: Path) -> None:
    """A malformed offset file resets to -1 rather than crashing the pass.

    The offset is normally ``str(int)``, but a corrupted file must not abort the cycle. "--5"
    is the trap: it passes a naive ``lstrip("-").isdigit()`` check yet ``int`` rejects it.
    """
    offset_dir = tmp_path / "offsets"
    offset_dir.mkdir()
    (offset_dir / _CONV).write_text("--5")
    assert dat._read_offset(offset_dir, _CONV) == -1
    # A normal signed offset still round-trips.
    (offset_dir / _CONV).write_text("7")
    assert dat._read_offset(offset_dir, _CONV) == 7


def test_run_once_with_no_conversation_ids_file_emits_nothing(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    app_data_dir = tmp_path / "appdata"
    (app_data_dir / "conversations").mkdir(parents=True)
    state_dir.mkdir(parents=True)
    assert dat.run_once(state_dir, app_data_dir) == 0


def test_main_runs_one_pass(tmp_path: Path) -> None:
    state_dir, app_data_dir = _setup(tmp_path, _CONV, [(0, 14, 3, _user_step("via main"))])
    dat.main(["--state-dir", str(state_dir), "--app-data-dir", str(app_data_dir)])
    assert [event["content"] for event in _read_events(state_dir)] == ["via main"]


def test_decode_keeps_microseconds_and_the_step_finish() -> None:
    # A planner step opened at the model request and finished 4.7 s later, as agy records it.
    record = dat.decode_step(
        _CONV,
        4,
        15,
        3,
        _assistant_step("reply", seconds=1797300639, completed_at=(1797300644, 724987000)),
    )
    assert record["created_at"] == "2026-12-15T02:10:39.000000Z"
    assert record["completed_at"] == "2026-12-15T02:10:44.724987Z"


def test_decode_omits_completed_at_on_a_step_without_one() -> None:
    record = dat.decode_step(_CONV, 0, 14, 3, _user_step("hi", seconds=1797300639, nanos=968167000))
    assert record["created_at"] == "2026-12-15T02:10:39.968167Z"
    assert "completed_at" not in record


def test_iso_timestamp_rejects_out_of_range_nanos() -> None:
    metadata = dat._first_message(_user_step("x", seconds=1797300639, nanos=10**9), dat._STEP_METADATA)
    assert metadata is not None
    assert dat._iso_timestamp(metadata, field_number=dat._METADATA_CREATED_AT) == ""
