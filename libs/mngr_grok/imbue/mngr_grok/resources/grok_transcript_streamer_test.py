import importlib.resources
import io
import json
import logging
import os
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr import resources as mngr_resources
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import write_executable_script
from imbue.mngr_grok.grok_sessions import GROK_PROJECTS_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import GROK_SESSIONS_RELATIVE_PATH
from imbue.mngr_grok.resources import grok_hook
from imbue.mngr_grok.resources import grok_transcript_streamer as streamer
from imbue.mngr_grok.resources.testing import BACKGROUND_SUBAGENT_FOLLOW_UP_TEXT
from imbue.mngr_grok.resources.testing import RAW_TRANSCRIPT_RELATIVE_PATH
from imbue.mngr_grok.resources.testing import SESSION_FIXTURES_AND_PASS_STRIDES
from imbue.mngr_grok.resources.testing import TRANSCRIPT_SCRIPT_NAMES
from imbue.mngr_grok.resources.testing import apply_session_fixture_step
from imbue.mngr_grok.resources.testing import find_fixture_id
from imbue.mngr_grok.resources.testing import install_transcript_scripts
from imbue.mngr_grok.resources.testing import read_common_transcript_records
from imbue.mngr_grok.resources.testing import read_complete_jsonl_records
from imbue.mngr_grok.resources.testing import read_raw_transcript_entries
from imbue.mngr_grok.resources.testing import read_session_fixture
from imbue.mngr_grok.resources.testing import replay_session_fixture
from imbue.mngr_grok.resources.testing import run_agent_command_script
from imbue.mngr_grok.resources.testing import write_file_as_grok

_SESSION_ID: Final[str] = "0199aaaa-0000-7000-8000-00000000000a"
_OTHER_SESSION_ID: Final[str] = "0199aaaa-0000-7000-8000-00000000000b"
_PROMPT_ID: Final[str] = "0199aaaa-0000-7000-8000-000000000001"
_OTHER_PROMPT_ID: Final[str] = "0199aaaa-0000-7000-8000-000000000002"
# The recorded hooks whose place among a session's lines depends on when a pass runs.
_UNBOUNDING_EVENT_TYPES: Final[tuple[str, ...]] = ("subagent_start", "compaction", "tool_start", "tool_result")

# Records argv and the prompt ids whose closing step is already in the common transcript.
_STAND_IN_HOOK: Final[str] = """#!/usr/bin/env python3
import json
import os
import sys

state_dir = os.environ["MNGR_AGENT_STATE_DIR"]
common_path = os.path.join(state_dir, "events", "grok", "common_transcript", "events.jsonl")
flushed_prompt_ids = []
if os.path.isfile(common_path):
    with open(common_path) as common_file:
        for line in common_file:
            extra = json.loads(line).get("extra") or {}
            if "finish_reason" in extra:
                flushed_prompt_ids.append(extra["prompt_id"])
with open(os.path.join(state_dir, "hook_calls.jsonl"), "a") as calls_file:
    calls_file.write(json.dumps({"argv": sys.argv[1:], "flushed_prompt_ids": flushed_prompt_ids}) + "\\n")
"""

# Stands in for `mngr destroy` removing the agent state directory at the first sync call.
_STATE_DIR_REMOVING_HOOK: Final[str] = """#!/usr/bin/env python3
import os

state_dir = os.environ["MNGR_AGENT_STATE_DIR"]
os.rename(state_dir, state_dir + "-destroyed")
"""


def _stage_agent(tmp_path: Path, stub_mngr_log_sh: str) -> Path:
    """Lay out an agent state dir holding the transcript scripts and a stand-in for the installed hook handler."""
    state_dir = tmp_path / "agent-state"
    install_transcript_scripts(state_dir, TRANSCRIPT_SCRIPT_NAMES, stub_mngr_log_sh)
    hook_path = state_dir / "plugin" / "grok" / "home" / "hooks" / "grok_hook.py"
    hook_path.parent.mkdir(parents=True)
    write_executable_script(hook_path, _STAND_IN_HOOK)
    return state_dir


def _environ(state_dir: Path) -> dict[str, str]:
    return {**os.environ, "MNGR_AGENT_STATE_DIR": str(state_dir)}


def _run_pass(state_dir: Path) -> None:
    streamer.run_stream_pass(state_dir, _environ(state_dir), {})


def _run_hook(state_dir: Path, event_name: str, session_id: str, fields: Mapping[str, Any]) -> None:
    """Run mngr's hook handler in-process on a payload of grok's for a top-level session."""
    payload = {"hookEventName": event_name, "sessionId": session_id, **fields}
    stdin = io.BytesIO(json.dumps(payload).encode())
    assert grok_hook.main(["grok_hook.py"], stdin, {"MNGR_AGENT_STATE_DIR": str(state_dir)}, ()) == 0


def _transcript_path(state_dir: Path, session_id: str) -> Path:
    return state_dir / GROK_PROJECTS_RELATIVE_PATH / "work" / "agent-transcripts" / session_id / f"{session_id}.jsonl"


def _write_transcript(state_dir: Path, session_id: str, lines: Sequence[str]) -> None:
    write_file_as_grok(_transcript_path(state_dir, session_id), "".join(lines))


def _message_line(role: str, text: str) -> str:
    return json.dumps({"role": role, "message": {"content": [{"type": "text", "text": text}]}}) + "\n"


def _write_run_marker(state_dir: Path, session_id: str, prompt_id: str) -> None:
    """Write a session's run marker as grok does, without a newline."""
    write_file_as_grok(state_dir / GROK_SESSIONS_RELATIVE_PATH / session_id / "grok-started-run", prompt_id)


def _write_recorded_turn(state_dir: Path, session_id: str, prompt_id: str) -> None:
    """Write the turn file the hook handler keeps for a session's turn in flight."""
    turn_path = state_dir / "plugin" / "grok" / "turns" / session_id
    turn_path.parent.mkdir(parents=True, exist_ok=True)
    turn_path.write_text(f"{prompt_id}\nsometail\n")


def _write_roots(state_dir: Path, session_ids: Sequence[str]) -> None:
    roots_path = state_dir / "plugin" / "grok" / "roots"
    roots_path.parent.mkdir(parents=True, exist_ok=True)
    roots_path.write_text("".join(f"{session_id}\n" for session_id in session_ids))


def _hook_calls(state_dir: Path) -> list[dict[str, Any]]:
    return read_complete_jsonl_records(state_dir / "hook_calls.jsonl")


def _hook_argvs(state_dir: Path) -> list[list[str]]:
    return [call["argv"] for call in _hook_calls(state_dir)]


def _describe_usage(usage: Sequence[Mapping[str, Any]], label_by_id: Mapping[str, str]) -> str:
    """The `turnId` of each usage entry, its ids as labels and the counters grok appends cut: `usage:p1:…`."""
    turn_ids: list[str] = []
    for entry in usage:
        words = [label_by_id.get(word, word) for word in entry["turnId"].split(":")]
        owner_index = next(index for index, word in enumerate(words) if word in label_by_id.values())
        turn_ids.append(":".join(words[: owner_index + 1]) + (":…" if owner_index + 1 < len(words) else ""))
    return "usage=" + "+".join(turn_ids)


def _describe_native_record(record: Mapping[str, Any]) -> str:
    if "role" not in record:
        return " ".join(str(value) for value in record.values())
    parts = [
        repr(part["text"]) if part["type"] == "text" else f"{part['type']}:{part['name']}"
        for part in record["message"]["content"]
    ]
    return f"{record['role']} {' '.join(parts)}"


def _describe_raw_entry(entry: Mapping[str, Any], label_by_id: Mapping[str, str]) -> str:
    session = label_by_id.get(entry["session_id"], entry["session_id"])
    parent_session_id = entry["parent_session_id"]
    words = [session if parent_session_id is None else f"{session}<{label_by_id[parent_session_id]}"]
    if "event" in entry:
        event = entry["event"]
        detail_names = ("phase", "source", "prompt_id", "subagent_id", "tool_name", "kind", "native_type")
        words.append(event["type"])
        words.extend(label_by_id.get(event[name], event[name]) for name in detail_names if event.get(name))
        words.append(f"@{event['transcript_size']}")
    else:
        words.append(f"#{entry['line_index']}")
        words.append(_describe_native_record(entry["record"]) if "record" in entry else repr(entry["unparsed"]))
    if "usage" in entry:
        words.append(_describe_usage(entry["usage"], label_by_id))
    return " ".join(words)


def _replay(tmp_path: Path, scenario: str, pass_stride: int | None) -> list[str]:
    """Replay a captured scenario into a fresh agent state dir and describe the raw transcript it leaves."""
    state_dir = tmp_path / f"agent-state-{pass_stride}"
    replay_session_fixture(state_dir, scenario, pass_stride)
    label_by_id, _ = read_session_fixture(scenario)
    return [_describe_raw_entry(entry, label_by_id) for entry in read_raw_transcript_entries(state_dir)]


def _lines_and_bounding_hooks_by_session(descriptions: Sequence[str]) -> dict[str, list[str]]:
    """Each session's lines and turn-bounding hooks in order, less the usage, which depends on when a pass read it."""
    descriptions_by_session: dict[str, list[str]] = {}
    for description in descriptions:
        session, _, rest = description.partition(" ")
        if rest.split(" ")[0] not in _UNBOUNDING_EVENT_TYPES:
            descriptions_by_session.setdefault(session, []).append(rest.partition(" usage=")[0])
    return descriptions_by_session


def _replay_steps_through(state_dir: Path, scenario: str, is_last_step: Any) -> None:
    """Apply a captured scenario's steps up to and including the first one `is_last_step` accepts, with no pass."""
    _, steps = read_session_fixture(scenario)
    for step in steps:
        apply_session_fixture_step(state_dir, scenario, step)
        if is_last_step(step):
            return
    raise AssertionError(f"no step of {scenario} was the last one to replay")


def test_a_plain_session_is_streamed_as_its_hooks_and_the_lines_each_bounds(tmp_path: Path) -> None:
    assert _replay(tmp_path, "plain", 1) == [
        "R session_start new @0",
        "R user_prompt p1 @0",
        "R #0 user '<user_query>\\nhello plain turn\\n</user_query>'",
        "R #1 assistant 'STUB_REPLY k=2: OK'",
        "R turn_end p1 COMPLETED end_turn @200 usage=p1",
        "R user_prompt p2 @200",
        "R #2 user '<user_query>\\nhello second plain turn\\n</user_query>'",
        "R #3 assistant 'STUB_REPLY k=4: OK'",
        "R turn_end p2 COMPLETED end_turn @407 usage=p2",
        "R session_end @407",
    ]


def test_native_lines_are_embedded_as_grok_wrote_them_and_stamped_with_the_time_of_the_pass(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    before = streamer.format_event_timestamp(time.time())

    replay_session_fixture(state_dir, "plain", 1)

    native_lines = _fixture_final_transcript("plain", "R").splitlines()
    raw_text = (state_dir / RAW_TRANSCRIPT_RELATIVE_PATH).read_text()
    line_entries = [entry for entry in read_raw_transcript_entries(state_dir) if "record" in entry]
    assert len(native_lines) == len(line_entries) == 4
    for native_line in native_lines:
        assert f'"record":{native_line}}}\n' in raw_text
    assert all(before <= entry["read_at"] <= streamer.format_event_timestamp(time.time()) for entry in line_entries)


def _fixture_final_transcript(scenario: str, session_label: str) -> str:
    session_id = find_fixture_id(scenario, session_label)
    _, steps = read_session_fixture(scenario)
    versions = [
        step["content"]
        for step in steps
        if step["kind"] == "transcript" and step["path"] == f"{session_id}/{session_id}.jsonl"
    ]
    return versions[-1]


def test_a_line_that_leaves_a_running_turn_s_file_and_returns_is_streamed_once(tmp_path: Path) -> None:
    _, steps = read_session_fixture("tool")
    transcript_sizes = [len(step["content"]) for step in steps if step["kind"] == "transcript"]

    descriptions = _replay(tmp_path, "tool", 1)

    assert transcript_sizes == [0, 322, 120, 422]
    assert descriptions == [
        "R session_start new @0",
        "R user_prompt p1 @0",
        "R #0 user '<user_query>\\nTOOLTEST write the marker\\n</user_query>'",
        "R #1 assistant tool_use:Shell",
        "R tool_result run_terminal_command @120",
        "R #2 assistant 'STUB_REPLY k=3: tool finished'",
        "R turn_end p1 COMPLETED end_turn @422 usage=p1",
        "R session_end @422",
    ]


def test_a_prompt_grok_takes_out_again_keeps_its_line_and_the_next_prompt_s_lines_are_new(tmp_path: Path) -> None:
    assert _replay(tmp_path, "cancel_before_reply", 1) == [
        "R session_start new @0",
        "R user_prompt p1 @0",
        "R #0 user '<user_query>\\nHOLDTEST nothing arrives before the cancel\\n</user_query>'",
        "R turn_end p1 INTERRUPTED user_interrupt @137 usage=p1",
        "R user_prompt p2 @0",
        "R #1 user '<user_query>\\nhello after the dropped prompt\\n</user_query>'",
        "R #2 assistant 'STUB_REPLY k=3: OK'",
        "R turn_end p2 COMPLETED end_turn @214 usage=p2",
        "R session_end @214",
    ]


def test_a_line_grok_took_out_before_any_pass_is_not_streamed(tmp_path: Path) -> None:
    assert _replay(tmp_path, "cancel_before_reply", None) == [
        "R session_start new @0",
        "R user_prompt p1 @0",
        "R turn_end p1 INTERRUPTED user_interrupt @137 usage=p1",
        "R user_prompt p2 @0",
        "R #0 user '<user_query>\\nhello after the dropped prompt\\n</user_query>'",
        "R #1 assistant 'STUB_REPLY k=3: OK'",
        "R turn_end p2 COMPLETED end_turn @214 usage=p2",
        "R session_end @214",
    ]


def test_a_copied_session_is_streamed_from_the_size_its_transcript_had_when_it_started(tmp_path: Path) -> None:
    assert _replay(tmp_path, "clone", 1) == [
        "R session_start load @1119",
        "R user_prompt p1 @1119",
        "R #0 user '<user_query>\\nWhat was the exact secret I asked you to remember earlier? Reply with just the"
        " secret.\\n</user_query>'",
        "R #1 assistant 'STUB_RECALL: SECRET-clone1'",
        "R turn_end p1 COMPLETED end_turn @1397 usage=p1",
        "R session_end @1397",
        "R session_start load @1397",
        "R user_prompt p2 @1397",
        "R #2 user '<user_query>\\nhello after the second resume\\n</user_query>'",
        "R #3 assistant 'STUB_REPLY k=3: OK'",
        "R turn_end p2 COMPLETED end_turn @1610 usage=p2",
        "R session_end @1610",
    ]


def test_a_killed_grok_s_unfinished_turn_is_streamed_and_its_resumed_session_continues_after_it(
    tmp_path: Path,
) -> None:
    assert _replay(tmp_path, "kill_resume", 1) == [
        "R session_start new @0",
        "R user_prompt p1 @0",
        "R #0 user '<user_query>\\nhello before the kill\\n</user_query>'",
        "R #1 assistant 'STUB_REPLY k=2: OK'",
        "R turn_end p1 COMPLETED end_turn @205 usage=p1",
        "R user_prompt p2 @205",
        "R #2 user '<user_query>\\nSLOWTEST killed mid reply\\n</user_query>'",
        "R #3 assistant 'STUB_SLOW_REPLY k=4: w1 w2'",
        "R session_end @422",
        "R session_start load @422",
        "R user_prompt p3 @422",
        "R #4 user '<user_query>\\nhello after the kill\\n</user_query>'",
        "R #5 assistant 'STUB_REPLY k=5: OK'",
        "R turn_end p3 COMPLETED end_turn @626 usage=p3",
        "R session_end @626",
    ]


def test_a_subagent_s_lines_carry_its_parent_and_its_ending_line_the_usage_grok_records_for_it(
    tmp_path: Path,
) -> None:
    descriptions = _replay(tmp_path, "bgsubagent", 1)

    assert [description for description in descriptions if description.startswith("C1<R ")] == [
        "C1<R #0 user '<user_query>\\nsay hi from the subagent\\n</user_query>'",
        "C1<R #1 assistant 'STUB_CHILD_REPLY k=3: w1 w2 w3 w4 w5 w6 w7 w8 w9'",
        "C1<R #2 turn_ended success usage=usage:C1:…",
    ]
    root_descriptions = [description for description in descriptions if description.startswith("R ")]
    assert root_descriptions[:3] + root_descriptions[4:] == [
        "R session_start new @0",
        "R user_prompt p1 @0",
        "R #0 user '<user_query>\\nSUBAGENTBG delegate in the background\\n</user_query>'",
        "R tool_start spawn_subagent @367",
        "R tool_result spawn_subagent @132",
        "R subagent_start C1 @132",
        "R #2 assistant 'STUB_REPLY k=4: tool finished'",
        "R turn_end p1 COMPLETED end_turn @467 usage=p1",
        "R #3 user " + repr(f"<user_query>{BACKGROUND_SUBAGENT_FOLLOW_UP_TEXT}</user_query>"),
        "R #4 assistant 'STUB_WAKE_REPLY k=6: acknowledged background completion'",
        "R turn_end wake1 COMPLETED end_turn @1351 usage=wake1",
        "R session_end @1351",
    ]
    assert root_descriptions[3] == "R #1 assistant tool_use:Task"


def test_compaction_hooks_are_streamed_between_the_turns_they_ran_between(tmp_path: Path) -> None:
    descriptions = _replay(tmp_path, "compact_resume", 1)

    compaction_index = descriptions.index("R compaction pre manual compact1 @643")
    assert descriptions[compaction_index - 1 : compaction_index + 4] == [
        "R turn_end p2 COMPLETED end_turn @643 usage=p2",
        "R compaction pre manual compact1 @643",
        "R compaction post manual compact1 @643",
        "R #5 user '<user_query>\\nTOOLTEST tool before the compaction\\n</user_query>'",
        "R user_prompt p3 @773",
    ]


@pytest.mark.parametrize(
    ("scenario", "expected_turn_ends"),
    [
        pytest.param(
            "stop_block",
            [
                "R turn_end p1 COMPLETED end_turn @200 usage=p1",
                "R turn_end p1 COMPLETED end_turn @448 usage=usage:p1:…+p1",
                "R turn_end p2 COMPLETED end_turn @880 usage=p2",
                "R turn_end p2 COMPLETED end_turn @1128 usage=usage:p2:…+p2",
                "R turn_end wake1 COMPLETED end_turn @1255 usage=wake1",
                "R turn_end wake1 COMPLETED end_turn @1504 usage=usage:wake1:…+wake1",
            ],
            id="a_continued_turn",
        ),
        pytest.param(
            "stop_gate_cancel",
            [
                "R turn_end p1 COMPLETED end_turn @217 usage=p1",
                "R turn_end p1 INTERRUPTED user_interrupt @217 usage=p1+usage:p1",
                "R turn_end p2 COMPLETED end_turn @436 usage=p2",
            ],
            id="a_turn_cancelled_in_its_stop_hook",
        ),
        pytest.param(
            "failed_turn",
            [
                "R turn_end p1 FAILED invalid_request @134 usage=failed:p1",
                "R turn_end p2 COMPLETED end_turn @341 usage=p2",
            ],
            id="a_failed_turn",
        ),
    ],
)
def test_a_turn_end_carries_every_usage_entry_grok_keeps_under_its_prompt_id(
    tmp_path: Path, scenario: str, expected_turn_ends: list[str]
) -> None:
    descriptions = _replay(tmp_path, scenario, 1)

    assert [description for description in descriptions if " turn_end " in description] == expected_turn_ends


@pytest.mark.parametrize(("scenario", "pass_stride"), SESSION_FIXTURES_AND_PASS_STRIDES)
def test_each_session_s_lines_and_bounding_hooks_are_the_same_however_often_a_pass_runs(
    tmp_path: Path, scenario: str, pass_stride: int | None
) -> None:
    descriptions = _replay(tmp_path, scenario, pass_stride)

    assert _lines_and_bounding_hooks_by_session(descriptions) == _lines_and_bounding_hooks_by_session(
        _replay(tmp_path, scenario, 1)
    )


def test_lines_that_replace_streamed_ones_in_a_running_turn_are_streamed_as_new_lines(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    user_line = _message_line("user", "a prompt")
    _run_hook(state_dir, "session_start", _SESSION_ID, {"source": "new"})
    _run_hook(state_dir, "user_prompt_submit", _SESSION_ID, {"promptId": _PROMPT_ID, "prompt": "a prompt"})
    streamer.stream_new_records_locked(state_dir)

    _write_transcript(state_dir, _SESSION_ID, [user_line, _message_line("assistant", "first attempt")])
    streamer.stream_new_records_locked(state_dir)
    _write_transcript(
        state_dir,
        _SESSION_ID,
        [user_line, _message_line("assistant", "second attempt"), _message_line("assistant", "third")],
    )
    streamer.stream_new_records_locked(state_dir)

    label_by_id = {_SESSION_ID: "R", _PROMPT_ID: "p1"}
    line_entries = [entry for entry in read_raw_transcript_entries(state_dir) if "line_index" in entry]
    assert [_describe_raw_entry(entry, label_by_id) for entry in line_entries] == [
        "R #0 user 'a prompt'",
        "R #1 assistant 'first attempt'",
        "R #2 assistant 'second attempt'",
        "R #3 assistant 'third'",
    ]


def test_a_hook_of_a_session_with_no_transcript_file_is_streamed_alone(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    _run_hook(state_dir, "session_start", _SESSION_ID, {"source": "new"})

    streamer.stream_new_records_locked(state_dir)

    (entry,) = read_raw_transcript_entries(state_dir)
    assert _describe_raw_entry(entry, {_SESSION_ID: "R"}) == "R session_start new @0"
    assert not streamer.has_unread_records(
        state_dir, streamer.load_streamer_state(streamer.streamer_state_path(state_dir))
    )


def test_a_torn_last_line_waits_for_its_newline(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    reply_line = _message_line("assistant", "a reply")
    _run_hook(state_dir, "session_start", _SESSION_ID, {"source": "new"})
    streamer.stream_new_records_locked(state_dir)

    _write_transcript(state_dir, _SESSION_ID, [_message_line("user", "a prompt"), reply_line[:20]])
    streamer.stream_new_records_locked(state_dir)
    line_count_while_torn = len(read_raw_transcript_entries(state_dir)) - 1
    _write_transcript(state_dir, _SESSION_ID, [_message_line("user", "a prompt"), reply_line])
    streamer.stream_new_records_locked(state_dir)

    line_entries = read_raw_transcript_entries(state_dir)[1:]
    assert line_count_while_torn == 1
    assert [_describe_raw_entry(entry, {_SESSION_ID: "R"}) for entry in line_entries] == [
        "R #0 user 'a prompt'",
        "R #1 assistant 'a reply'",
    ]


def test_a_line_that_is_not_json_is_carried_unparsed(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    _run_hook(state_dir, "session_start", _SESSION_ID, {"source": "new"})
    streamer.stream_new_records_locked(state_dir)

    _write_transcript(state_dir, _SESSION_ID, ['{"role": "user", "message": tor\n'])
    streamer.stream_new_records_locked(state_dir)

    unparsed_entry = read_raw_transcript_entries(state_dir)[-1]
    assert {name: value for name, value in unparsed_entry.items() if name != "read_at"} == {
        "session_id": _SESSION_ID,
        "parent_session_id": None,
        "line_index": 0,
        "unparsed": '{"role": "user", "message": tor\n',
    }


def test_raw_output_torn_by_a_crash_gets_its_own_line_before_new_records(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    raw_path = state_dir / RAW_TRANSCRIPT_RELATIVE_PATH
    raw_path.parent.mkdir(parents=True)
    raw_path.write_bytes(b'{"session_id":"torn-by-a-kil')
    _run_hook(state_dir, "session_start", _SESSION_ID, {"source": "new"})

    streamer.stream_new_records_locked(state_dir)

    raw_text_lines = raw_path.read_bytes().splitlines()
    assert raw_text_lines[0] == b'{"session_id":"torn-by-a-kil'
    assert [json.loads(line)["event"]["type"] for line in raw_text_lines[1:]] == ["session_start"]


def test_a_subagent_file_beside_a_directory_of_its_name_is_tracked_once(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    replay_session_fixture(state_dir, "fg_subagent", 1)

    state = streamer.load_streamer_state(streamer.streamer_state_path(state_dir))

    root_id = find_fixture_id("fg_subagent", "R")
    child_id = find_fixture_id("fg_subagent", "C1")
    subagents_dir = _fixture_subagents_dir(state_dir, "fg_subagent", root_id)
    assert sorted(path.name for path in subagents_dir.iterdir()) == [child_id, f"{child_id}.jsonl"]
    assert {session_id: entry["parent_session_id"] for session_id, entry in state["sessions"].items()} == {
        root_id: None,
        child_id: root_id,
    }
    assert not streamer.has_unread_records(state_dir, state)


def _fixture_subagents_dir(state_dir: Path, scenario: str, root_id: str) -> Path:
    (transcripts_dir,) = (state_dir / GROK_PROJECTS_RELATIVE_PATH).glob("*/agent-transcripts")
    return transcripts_dir / root_id / "subagents"


def test_a_recorded_hooks_file_that_shrank_is_read_from_its_new_end(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state_dir = tmp_path / "agent-state"
    _run_hook(state_dir, "session_start", _SESSION_ID, {"source": "new"})
    _run_hook(state_dir, "session_end", _SESSION_ID, {})
    streamer.stream_new_records_locked(state_dir)
    events_path = streamer.transcript_events_path(state_dir)
    events_path.write_text(events_path.read_text().splitlines(keepends=True)[0])

    with caplog.at_level(logging.WARNING, logger="grok_transcript_streamer"):
        streamer.stream_new_records_locked(state_dir)
    _run_hook(state_dir, "session_start", _OTHER_SESSION_ID, {"source": "new"})
    streamer.stream_new_records_locked(state_dir)

    assert [record.getMessage().split(":")[0] for record in caplog.records] == [f"Skipped to the end of {events_path}"]
    assert [(entry["session_id"], entry["event"]["type"]) for entry in read_raw_transcript_entries(state_dir)] == [
        (_SESSION_ID, "session_start"),
        (_SESSION_ID, "session_end"),
        (_OTHER_SESSION_ID, "session_start"),
    ]


def test_an_unparseable_recorded_hook_is_skipped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    state_dir = tmp_path / "agent-state"
    events_path = streamer.transcript_events_path(state_dir)
    events_path.parent.mkdir(parents=True)
    events_path.write_text('{"type": tor\n["a list"]\n{"type":"session_end","session_id":"../escape"}\n')
    _run_hook(state_dir, "session_start", _SESSION_ID, {"source": "new"})

    with caplog.at_level(logging.WARNING, logger="grok_transcript_streamer"):
        streamer.stream_new_records_locked(state_dir)

    assert [entry["event"]["type"] for entry in read_raw_transcript_entries(state_dir)] == ["session_start"]
    assert len(caplog.records) == 1 and "Skipped an unparseable line" in caplog.records[0].getMessage()


def test_the_streamer_and_the_hook_handler_agree_on_the_names_they_share() -> None:
    assert streamer.SYNC_RUN_FLAG == grok_hook.SYNC_RUN_FLAG
    assert streamer.RUN_MARKER_PATH_FORMAT == grok_hook.RUN_MARKER_PATH_FORMAT
    assert streamer.TRANSCRIPT_EVENTS_FILENAME == grok_hook.TRANSCRIPT_EVENTS_FILENAME
    assert streamer.TRANSCRIPT_GLOB_FORMAT == grok_hook.TRANSCRIPT_GLOB_FORMAT


def test_a_turn_whose_run_marker_went_is_synced_after_the_common_transcript_holds_its_closing_step(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    root_id = find_fixture_id("plain", "R")
    _replay_steps_through(state_dir, "plain", lambda step: step["kind"] == "run_marker" and step["promptId"] is None)

    _run_pass(state_dir)

    (call,) = _hook_calls(state_dir)
    assert call == {"argv": [grok_hook.SYNC_RUN_FLAG, root_id], "flushed_prompt_ids": [find_fixture_id("plain", "p1")]}


def test_a_turn_end_streamed_while_no_turn_is_ending_reaches_the_common_transcript_in_the_same_pass(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    _replay_steps_through(
        state_dir,
        "interrupt",
        lambda step: step["kind"] == "hook" and step["payload"]["hookEventName"] == "stop_cancelled",
    )

    _run_pass(state_dir)

    closing_steps = [
        record for record in read_common_transcript_records(state_dir) if "finish_reason" in record.get("extra", {})
    ]
    assert _hook_argvs(state_dir) == []
    assert [(step["message"], step["extra"]["finish_reason"]) for step in closing_steps] == [
        ("STUB_SLOW_REPLY k=2: w1", "user_interrupt")
    ]


def test_a_tool_call_reaches_the_common_transcript_in_the_pass_that_streams_its_line(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    _, steps = read_session_fixture("narrated_tools")
    hook_event_names = [step["payload"]["hookEventName"] if step["kind"] == "hook" else None for step in steps]
    prompt_submit_index = hook_event_names.index("user_prompt_submit")
    tool_start_index = hook_event_names.index("pre_tool_use")
    for step in steps[: prompt_submit_index + 1]:
        apply_session_fixture_step(state_dir, "narrated_tools", step)
    _run_pass(state_dir)
    for step in steps[prompt_submit_index + 1 : tool_start_index + 1]:
        apply_session_fixture_step(state_dir, "narrated_tools", step)

    _run_pass(state_dir)

    records = read_common_transcript_records(state_dir)[1:]
    assert _hook_argvs(state_dir) == []
    assert [record["type"] for record in records] == ["step", "step"]
    assert [call["tool_call_id"] for call in records[1]["tool_calls"]] == [
        steps[tool_start_index]["payload"]["toolUseId"]
    ]


def test_a_run_marker_with_no_recorded_turn_is_synced_without_flushing_the_common_transcript(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    replay_session_fixture(state_dir, "plain", None)
    root_id = find_fixture_id("plain", "R")
    _write_run_marker(state_dir, root_id, _PROMPT_ID)

    _run_pass(state_dir)

    assert _hook_argvs(state_dir) == [[grok_hook.SYNC_RUN_FLAG, root_id]]
    assert read_common_transcript_records(state_dir) == []


def test_a_session_whose_run_marker_and_recorded_turn_agree_is_not_synced(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    _write_roots(state_dir, [_SESSION_ID])
    _write_run_marker(state_dir, _SESSION_ID, f"{_PROMPT_ID}\n")
    _write_recorded_turn(state_dir, _SESSION_ID, _PROMPT_ID)

    _run_pass(state_dir)

    assert _hook_argvs(state_dir) == []


def test_each_differing_pair_of_run_marker_and_recorded_turn_is_synced_once(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    _write_roots(state_dir, [_SESSION_ID, _OTHER_SESSION_ID])
    synced_run_state_by_session_id: dict[str, tuple[str, str]] = {}
    _write_run_marker(state_dir, _SESSION_ID, _PROMPT_ID)
    _write_recorded_turn(state_dir, _OTHER_SESSION_ID, _OTHER_PROMPT_ID)

    for _ in range(2):
        streamer.run_stream_pass(state_dir, _environ(state_dir), synced_run_state_by_session_id)
    argvs_while_the_pairs_stay = _hook_argvs(state_dir)
    _write_run_marker(state_dir, _SESSION_ID, "0199aaaa-0000-7000-8000-000000000003")
    streamer.run_stream_pass(state_dir, _environ(state_dir), synced_run_state_by_session_id)

    assert argvs_while_the_pairs_stay == [
        [grok_hook.SYNC_RUN_FLAG, _SESSION_ID],
        [grok_hook.SYNC_RUN_FLAG, _OTHER_SESSION_ID],
    ]
    assert _hook_argvs(state_dir)[2:] == [[grok_hook.SYNC_RUN_FLAG, _SESSION_ID]]


def test_a_pair_that_differs_again_after_agreeing_is_synced_again(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    _write_roots(state_dir, [_SESSION_ID])
    synced_run_state_by_session_id: dict[str, tuple[str, str]] = {}
    turn_path = state_dir / "plugin" / "grok" / "turns" / _SESSION_ID
    _write_run_marker(state_dir, _SESSION_ID, _PROMPT_ID)

    streamer.run_stream_pass(state_dir, _environ(state_dir), synced_run_state_by_session_id)
    _write_recorded_turn(state_dir, _SESSION_ID, _PROMPT_ID)
    streamer.run_stream_pass(state_dir, _environ(state_dir), synced_run_state_by_session_id)
    turn_path.unlink()
    streamer.run_stream_pass(state_dir, _environ(state_dir), synced_run_state_by_session_id)

    assert _hook_argvs(state_dir) == [[grok_hook.SYNC_RUN_FLAG, _SESSION_ID]] * 2


def test_single_pass_script_defers_while_the_convert_lock_is_held(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    _run_hook(state_dir, "session_start", _SESSION_ID, {"source": "new"})
    lock_dir = streamer.convert_lock_path(state_dir)
    lock_dir.mkdir()

    run_agent_command_script(
        state_dir, "stream_transcript.sh", "--single-pass", extra_env={"MNGR_CONVERT_LOCK_TIMEOUT": "0"}
    )
    assert read_raw_transcript_entries(state_dir) == []
    assert lock_dir.is_dir()

    lock_dir.rmdir()
    run_agent_command_script(state_dir, "stream_transcript.sh", "--single-pass")

    assert [entry["event"]["type"] for entry in read_raw_transcript_entries(state_dir)] == ["session_start"]
    assert not lock_dir.exists()


def test_a_stale_convert_lock_is_broken(tmp_path: Path) -> None:
    lock_dir = streamer.convert_lock_path(tmp_path)
    lock_dir.mkdir()
    stale_time = lock_dir.stat().st_mtime - 120
    os.utime(lock_dir, (stale_time, stale_time))

    assert streamer.acquire_convert_lock(lock_dir, timeout_seconds=0)
    assert lock_dir.stat().st_mtime > stale_time + 60


def test_a_held_lock_blocks_the_shell_library_until_released(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    state_dir.mkdir()
    lock_path = streamer.convert_lock_path(state_dir)
    library = importlib.resources.files(mngr_resources).joinpath("mngr_common_transcript_lib.sh")
    acquire_once = 'source "$1" && MNGR_CONVERT_LOCK_TIMEOUT=0 mngr_common_transcript_acquire_lock'
    with importlib.resources.as_file(library) as library_path:
        assert streamer.acquire_convert_lock(lock_path, timeout_seconds=0)
        held = subprocess.run(
            ["bash", "-c", acquire_once, "_", str(library_path)], env=_environ(state_dir), check=False, timeout=10
        )
        streamer.release_convert_lock(lock_path)
        released = subprocess.run(
            ["bash", "-c", acquire_once, "_", str(library_path)], env=_environ(state_dir), check=False, timeout=10
        )
    assert held.returncode == 1
    assert released.returncode == 0
    assert not streamer.acquire_convert_lock(lock_path, timeout_seconds=0)


def test_daemon_and_single_passes_stream_each_record_exactly_once(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    label_by_id, steps = read_session_fixture("stop_block")
    expected_descriptions = _replay(tmp_path, "stop_block", 1)
    daemon = subprocess.Popen(
        ["bash", str(state_dir / "commands" / "stream_transcript.sh")],
        env=_environ(state_dir),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for step_index, step in enumerate(steps):
            apply_session_fixture_step(state_dir, "stop_block", step)
            if step_index % 10 == 9:
                run_agent_command_script(state_dir, "stream_transcript.sh", "--single-pass")
        assert poll_until(
            lambda: len(read_raw_transcript_entries(state_dir)) >= len(expected_descriptions), timeout=8.0
        )
        assert daemon.poll() is None
    finally:
        daemon.send_signal(signal.SIGTERM)
        daemon.wait(timeout=10)

    descriptions = [_describe_raw_entry(entry, label_by_id) for entry in read_raw_transcript_entries(state_dir)]
    assert _lines_and_bounding_hooks_by_session(descriptions) == _lines_and_bounding_hooks_by_session(
        expected_descriptions
    )
    # A common-transcript flush the daemon started just before the stop holds the lock until it finishes.
    assert poll_until(lambda: not streamer.convert_lock_path(state_dir).exists(), timeout=5.0)


def test_daemon_exits_once_the_agent_state_dir_is_removed(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    _write_roots(state_dir, [_SESSION_ID])
    _write_run_marker(state_dir, _SESSION_ID, _PROMPT_ID)
    daemon = subprocess.Popen(
        ["bash", str(state_dir / "commands" / "stream_transcript.sh")],
        env=_environ(state_dir),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert poll_until(lambda: len(_hook_argvs(state_dir)) == 1, timeout=5.0)
        # The daemon may still be writing into the state dir, so it leaves its path in one step.
        state_dir.rename(tmp_path / "destroyed-agent-state")
        assert daemon.wait(timeout=3) == 0
    finally:
        if daemon.poll() is None:
            daemon.kill()
            daemon.wait(timeout=10)


def test_single_pass_streamer_runs_one_pass(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    _write_roots(state_dir, [_SESSION_ID])
    _run_hook(state_dir, "session_end", _SESSION_ID, {})
    _write_run_marker(state_dir, _SESSION_ID, _PROMPT_ID)

    streamer.run_streamer(state_dir, True, _environ(state_dir))

    assert [entry["event"]["type"] for entry in read_raw_transcript_entries(state_dir)] == ["session_end"]
    assert _hook_argvs(state_dir) == [[grok_hook.SYNC_RUN_FLAG, _SESSION_ID]]


def test_daemon_streamer_streams_until_the_agent_state_dir_is_removed(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    _write_roots(state_dir, [_SESSION_ID])
    _run_hook(state_dir, "session_end", _SESSION_ID, {})
    (state_dir / "plugin" / "grok" / "home" / "hooks" / "grok_hook.py").write_text(_STATE_DIR_REMOVING_HOOK)
    _write_run_marker(state_dir, _SESSION_ID, _PROMPT_ID)

    streamer.run_streamer(state_dir, False, _environ(state_dir))

    destroyed_state_dir = tmp_path / "agent-state-destroyed"
    assert not state_dir.exists()
    assert [entry["event"]["type"] for entry in read_raw_transcript_entries(destroyed_state_dir)] == ["session_end"]


def test_an_agent_with_no_recorded_hook_streams_nothing(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    _write_roots(state_dir, [_SESSION_ID])
    _write_transcript(state_dir, _SESSION_ID, [_message_line("user", "a prompt")])

    _run_pass(state_dir)

    assert sorted(path.name for path in (state_dir / "plugin" / "grok").iterdir()) == ["home", "roots"]
    assert read_raw_transcript_entries(state_dir) == []


def test_a_transcript_removed_after_streaming_leaves_nothing_unread(tmp_path: Path) -> None:
    state_dir = tmp_path / "agent-state"
    replay_session_fixture(state_dir, "plain", 1)
    entries_before = read_raw_transcript_entries(state_dir)
    root_id = find_fixture_id("plain", "R")
    (transcript_path,) = (state_dir / GROK_PROJECTS_RELATIVE_PATH).glob(f"*/agent-transcripts/{root_id}/*.jsonl")

    transcript_path.unlink()
    streamer.stream_new_records_locked(state_dir)

    state = streamer.load_streamer_state(streamer.streamer_state_path(state_dir))
    assert not streamer.has_unread_records(state_dir, state)
    assert read_raw_transcript_entries(state_dir) == entries_before


def test_a_pass_that_cannot_take_the_convert_lock_is_deferred_and_logged(
    tmp_path: Path, stub_mngr_log_sh: str, caplog: pytest.LogCaptureFixture
) -> None:
    state_dir = _stage_agent(tmp_path, stub_mngr_log_sh)
    _run_hook(state_dir, "session_start", _SESSION_ID, {"source": "new"})
    lock_dir = streamer.convert_lock_path(state_dir)
    lock_dir.mkdir()

    with caplog.at_level(logging.WARNING, logger="grok_transcript_streamer"):
        streamer.run_stream_pass(state_dir, {**_environ(state_dir), "MNGR_CONVERT_LOCK_TIMEOUT": "0"}, {})

    assert [record.getMessage() for record in caplog.records] == [
        "Deferred a pass: the convert lock at {} stayed held".format(lock_dir)
    ]
    assert read_raw_transcript_entries(state_dir) == []
    assert _hook_argvs(state_dir) == []
    assert lock_dir.is_dir()


def test_a_held_convert_lock_is_waited_on_until_the_timeout(tmp_path: Path) -> None:
    lock_dir = streamer.convert_lock_path(tmp_path)
    lock_dir.mkdir()

    started_at = time.monotonic()
    is_acquired = streamer.acquire_convert_lock(lock_dir, timeout_seconds=0.25)
    waited_seconds = time.monotonic() - started_at

    assert is_acquired is False
    assert 0.25 <= waited_seconds < 5
    assert lock_dir.is_dir()


def test_releasing_a_lock_that_was_already_broken_leaves_it_free(tmp_path: Path) -> None:
    lock_dir = streamer.convert_lock_path(tmp_path)
    assert streamer.acquire_convert_lock(lock_dir, timeout_seconds=0)
    lock_dir.rmdir()

    streamer.release_convert_lock(lock_dir)

    assert not lock_dir.exists()
    assert streamer.acquire_convert_lock(lock_dir, timeout_seconds=0)


def _ignore_signal(signal_number: int, frame: object) -> None:
    return None


def test_a_pending_stop_signal_ends_the_wait_for_a_held_lock_at_once(tmp_path: Path) -> None:
    lock_dir = streamer.convert_lock_path(tmp_path)
    lock_dir.mkdir()
    previous_handler = signal.signal(signal.SIGTERM, _ignore_signal)
    try:
        with streamer.termination_signals_deferred():
            is_pending_before = streamer.is_termination_pending()
            signal.pthread_kill(threading.get_ident(), signal.SIGTERM)
            is_pending_after = streamer.is_termination_pending()
            started_at = time.monotonic()
            is_acquired = streamer.acquire_convert_lock(lock_dir, timeout_seconds=30.0)
            waited_seconds = time.monotonic() - started_at
    finally:
        signal.signal(signal.SIGTERM, previous_handler)

    assert (is_pending_before, is_pending_after, is_acquired) == (False, True, False)
    assert waited_seconds < 5


_STATE_SESSION_ENTRY: Final[dict[str, Any]] = {
    "parent_session_id": None,
    "stable_offset": 7,
    "tail": [[19, "0123456789abcdef"]],
    "line_count": 2,
    "signature": [19, 1796380098725000000, 4242],
}


@pytest.mark.parametrize(
    ("state_bytes", "expected_state"),
    [
        pytest.param(b"{not json", streamer.new_streamer_state(), id="not_json"),
        pytest.param(b'{"sessions": {"\xff": 1}}', streamer.new_streamer_state(), id="not_utf8"),
        pytest.param(b"[]", streamer.new_streamer_state(), id="not_an_object"),
        pytest.param(
            b'{"events_offset": 0, "sessions": []}', streamer.new_streamer_state(), id="sessions_not_an_object"
        ),
        pytest.param(b'{"sessions": {}}', streamer.new_streamer_state(), id="no_events_offset"),
        pytest.param(b'{"files": {}}', streamer.new_streamer_state(), id="written_for_grok_1"),
        pytest.param(
            json.dumps(
                {
                    "events_offset": 31,
                    "sessions": {
                        "a": {"stable_offset": 7},
                        "b": {**_STATE_SESSION_ENTRY, "stable_offset": -1},
                        "c": {**_STATE_SESSION_ENTRY, "parent_session_id": "../p"},
                        "d": {**_STATE_SESSION_ENTRY, "tail": [[19]]},
                        "../e": _STATE_SESSION_ENTRY,
                        "f": _STATE_SESSION_ENTRY,
                    },
                }
            ).encode(),
            {"events_offset": 31, "sessions": {"f": _STATE_SESSION_ENTRY}},
            id="malformed_entries",
        ),
    ],
)
def test_streamer_state_of_an_unexpected_shape_is_reset_or_repaired(
    tmp_path: Path, state_bytes: bytes, expected_state: dict[str, Any]
) -> None:
    state_path = tmp_path / "streamer_state.json"
    state_path.write_bytes(state_bytes)

    assert streamer.load_streamer_state(state_path) == expected_state


def test_configured_logging_appends_mngr_log_lines_under_the_agent_state(tmp_path: Path) -> None:
    logger = logging.getLogger("grok_transcript_streamer")
    saved_handlers = list(logger.handlers)
    saved_level = logger.level
    saved_propagate = logger.propagate
    try:
        streamer.configure_logging(tmp_path)
        streamer.read_lock_timeout_seconds({"MNGR_CONVERT_LOCK_TIMEOUT": "soon"})
    finally:
        for handler in [handler for handler in logger.handlers if handler not in saved_handlers]:
            handler.close()
            logger.removeHandler(handler)
        logger.setLevel(saved_level)
        logger.propagate = saved_propagate

    log_path = tmp_path / "events" / "logs" / "stream_transcript" / "events.jsonl"
    lines = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert [(line["source"], line["level"], line["message"]) for line in lines] == [
        ("logs/stream_transcript", "WARNING", "Ignored non-numeric MNGR_CONVERT_LOCK_TIMEOUT='soon'")
    ]


@pytest.mark.parametrize(
    ("roots_text", "expected_ids"),
    [
        ("", []),
        ("a1\n\n a1 \nb2\n", ["a1", "b2"]),
        ("../escape\n.hidden\nok-1.2_x\n", ["ok-1.2_x"]),
    ],
)
def test_root_session_ids_are_deduplicated_and_validated(
    tmp_path: Path, roots_text: str, expected_ids: list[str]
) -> None:
    roots_path = tmp_path / "roots"
    roots_path.write_text(roots_text)

    assert streamer.read_root_session_ids(roots_path) == expected_ids


def test_missing_roots_file_means_no_sessions(tmp_path: Path) -> None:
    assert streamer.read_root_session_ids(tmp_path / "roots") == []


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, streamer.DEFAULT_LOCK_TIMEOUT_SECONDS),
        ({"MNGR_CONVERT_LOCK_TIMEOUT": "2"}, 2.0),
        ({"MNGR_CONVERT_LOCK_TIMEOUT": "x"}, streamer.DEFAULT_LOCK_TIMEOUT_SECONDS),
    ],
)
def test_lock_timeout_comes_from_the_environment(environ: dict[str, str], expected: float) -> None:
    assert streamer.read_lock_timeout_seconds(environ) == expected


def test_event_timestamps_have_nanosecond_width() -> None:
    assert streamer.format_event_timestamp(1792458294.289) == "2026-10-20T01:04:54.289000000Z"


def test_a_failing_follow_up_command_is_logged_and_does_not_raise(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="grok_transcript_streamer"):
        streamer.run_follow_up_command(["bash", "-c", "echo broken >&2; exit 3"], dict(os.environ))
        streamer.run_follow_up_command([str(tmp_path / "missing_hook.py"), grok_hook.SYNC_RUN_FLAG, "s"], {})

    messages = [record.getMessage() for record in caplog.records]
    assert any("exited 3: broken" in message for message in messages)
    assert any(message.startswith("Failed to run") and "missing_hook.py" in message for message in messages)


def test_log_lines_use_the_mngr_log_shape() -> None:
    record = logging.LogRecord(
        "grok_transcript_streamer", logging.WARNING, __file__, 1, "Deferred %s", ("a pass",), None
    )

    line = json.loads(streamer._JsonlLogFormatter().format(record))

    assert {key: line[key] for key in ("type", "source", "level", "message")} == {
        "type": "stream_transcript",
        "source": "logs/stream_transcript",
        "level": "WARNING",
        "message": "Deferred a pass",
    }
    assert line["event_id"].startswith("evt-") and line["timestamp"].endswith("Z")
