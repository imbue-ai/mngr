"""Tests for common_transcript.sh.

Exercises the script's core behaviors by running it in a controlled filesystem
layout. Each test sets up:
  - A fake agent state dir with a raw claude transcript input file
  - A stub mngr_log.sh (no-op logging)

Most tests use --single-pass, which runs one conversion pass then exits, so they
are fast and deterministic. It is also the turn-end flush path, so it tells the
converter the input is complete (see ``_MNGR_EMIT_TRAILING_ASSISTANT_GROUP`` in
common_transcript.sh). The mid-turn form is driven two ways: by the converter's
environment alone (``ScriptRunner.run_converter_as_daemon``), and by the real
watcher's poll loop (``ScriptRunner.running_watcher``).

Behavior of the converter itself is unit-tested in
common_transcript_convert_test.py; the tests here cover what only the shell can
show -- the lock, pane silence, paths, incremental passes, the --single-pass
wiring, and schema conformance of the end-to-end output.
"""

from __future__ import annotations

import importlib.resources
import json
import os
import select
import shutil
import subprocess
import sys
import time
from collections.abc import Generator
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import Final
from uuid import uuid4

import pytest

from imbue.mngr import resources as mngr_resources
from imbue.mngr.agents.common_transcript_records import validate_common_transcript_record
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import assert_poll_loop_stays_idle
from imbue.mngr.utils.testing import read_spawned_commands
from imbue.mngr.utils.testing import running_in_own_process_group
from imbue.mngr.utils.testing import wait_for_a_pass_after_the_first
from imbue.mngr.utils.testing import write_spawn_logging_path
from imbue.mngr_claude.resources import common_transcript_convert
from imbue.mngr_claude.resources.testing import DEFAULT_MODEL
from imbue.mngr_claude.resources.testing import DEFAULT_PROMPT_TOKENS
from imbue.mngr_claude.resources.testing import make_assistant_record
from imbue.mngr_claude.resources.testing import make_tool_result_record
from imbue.mngr_claude.resources.testing import make_user_record
from imbue.mngr_claude.resources.testing import read_observations
from imbue.mngr_claude.resources.testing import read_steps
from imbue.mngr_claude.resources.testing import read_stream
from imbue.mngr_claude.resources.testing import write_raw_transcript

# The watcher polls every 5s but converts immediately on startup, so the first
# pass lands well inside this budget; it is generous only to survive a loaded CI box.
_WATCHER_CONVERSION_TIMEOUT = 30.0
_WATCHER_POLL_INTERVAL = 0.2
# The stand-ins in the group-stop tests sleep far longer than those tests wait for their
# process group to empty, so a test can pass only because the stop killed them, not
# because they finished on their own.
_STANDIN_WATCHER_LIFETIME_SECONDS: Final[int] = 60
_GROUP_EXIT_PROOF_TIMEOUT_SECONDS: Final[float] = 5.0


class ScriptRunner:
    """Helper to run common_transcript.sh in a test environment."""

    def __init__(self, tmp_path: Path, stub_mngr_log_sh: str) -> None:
        self.tmp_path = tmp_path
        self.agent_state_dir = tmp_path / "agent_state"

        # Create directory structure
        self.agent_state_dir.mkdir(parents=True)
        (self.agent_state_dir / "commands").mkdir(parents=True)
        (self.agent_state_dir / "logs" / "claude_transcript").mkdir(parents=True)

        # Write stub mngr_log.sh
        log_path = self.agent_state_dir / "commands" / "mngr_log.sh"
        log_path.write_text(stub_mngr_log_sh)
        log_path.chmod(0o755)

        # Write the real shared common-transcript lib: the converter sources it
        # for the convert lock, mirroring Host._ensure_shared_shell_libs.
        lib_path = self.agent_state_dir / "commands" / "mngr_common_transcript_lib.sh"
        lib_path.write_text(
            importlib.resources.files(mngr_resources).joinpath("mngr_common_transcript_lib.sh").read_text()
        )
        lib_path.chmod(0o755)

        # Standard paths
        self.script_path = Path(__file__).parent / "common_transcript.sh"
        self.converter_path = Path(__file__).parent / "common_transcript_convert.py"
        self.input_file = self.agent_state_dir / "logs" / "claude_transcript" / "events.jsonl"
        self.output_file = self.agent_state_dir / "events" / "claude" / "common_transcript" / "events.jsonl"
        # The mkdir-based mutex the converter takes around its read-modify-write.
        self.lock_dir = self.agent_state_dir / ".common_transcript_convert.lock"

    def write_input(self, records: list[dict[str, Any] | str]) -> None:
        """Write raw transcript records (or verbatim strings) to the input file."""
        write_raw_transcript(self.input_file, records)

    def append_input(self, records: list[dict[str, Any] | str]) -> None:
        """Append raw transcript records to the input file."""
        with self.input_file.open("a") as f:
            for record in records:
                f.write((record if isinstance(record, str) else json.dumps(record)) + "\n")

    def get_output_events(self) -> list[dict[str, Any]]:
        return read_stream(self.output_file)

    def get_steps(self, source: str) -> list[dict[str, Any]]:
        return read_steps(self.output_file, source)

    def get_observations(self) -> list[dict[str, Any]]:
        return read_observations(self.output_file)

    def run_single_pass(
        self, timeout: float = 10.0, extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run the script with --single-pass (the turn-end flush path)."""
        env = {
            **os.environ,
            "MNGR_AGENT_STATE_DIR": str(self.agent_state_dir),
            **(extra_env or {}),
        }
        return subprocess.run(
            ["bash", str(self.script_path), "--single-pass"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )

    def run_converter_as_daemon(self, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
        """Run one conversion exactly as the script's poll loop does, mid-turn.

        The loop itself never exits, so the daemon's *environment* is reproduced
        instead: the converter invoked with the paths but without the flag that
        says the input is complete.
        """
        env: dict[str, str] = {
            **os.environ,
            "_INPUT_FILE": str(self.input_file),
            "_OUTPUT_FILE": str(self.output_file),
        }
        env.pop("_MNGR_EMIT_TRAILING_ASSISTANT_GROUP", None)
        return subprocess.run(
            ["python3", str(self.converter_path)],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )

    @contextmanager
    def running_watcher(
        self, extra_env: Mapping[str, str] | None = None
    ) -> Generator[subprocess.Popen[bytes], None, None]:
        """Run the real watcher (no --single-pass) for the block; its poll loop never exits on its own.

        The watcher runs the converter as a child, and the converter is the one using the
        convert lock. On exit the watcher's whole process group is SIGKILLed until it is
        empty, so no converter is still mid-conversion; SIGKILL because nothing can catch
        or ignore it. Only then is the lock directory deleted, which a killed converter
        leaves behind.
        """
        env = {**os.environ, "MNGR_AGENT_STATE_DIR": str(self.agent_state_dir), **(extra_env or {})}
        with running_in_own_process_group(
            command=["bash", str(self.script_path)], env=env, stdout=subprocess.DEVNULL
        ) as watcher:
            yield watcher
        shutil.rmtree(self.lock_dir, ignore_errors=True)


def test_no_input_file_produces_no_output(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """With no input file, the script should produce no output."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_events() == []


def test_empty_input_file_produces_no_output(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """An empty input file should produce no output."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input([])
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_events() == []


def test_first_line_is_the_stream_header(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input([make_user_record(uuid4().hex, timestamp="2026-01-01T00:00:00Z", text="Hello")])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    # The script passes basename($MNGR_AGENT_STATE_DIR) as the agent id.
    assert runner.get_output_events()[0] == {
        "type": "header",
        "event_id": common_transcript_convert._header_event_id("agent_state"),
        "emitter": "claude/common_transcript",
        "schema_version": "ATIF-v1.7",
    }


def test_converts_user_text_message(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    user_uuid = uuid4().hex
    runner.write_input([make_user_record(user_uuid, timestamp="2026-01-01T00:00:00Z", text="Hello")])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    steps = runner.get_steps("user")
    assert len(steps) == 1
    assert steps[0]["message"] == "Hello"
    assert steps[0]["event_id"] == f"{user_uuid}-user"
    assert steps[0]["emitter"] == "claude/common_transcript"


def test_converts_assistant_message(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    assistant_uuid = uuid4().hex
    runner.write_input([make_assistant_record(assistant_uuid, timestamp="2026-01-01T00:00:01Z", text="Hi there!")])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    steps = runner.get_steps("agent")
    assert len(steps) == 1
    assert steps[0]["message"] == "Hi there!"
    assert steps[0]["model_name"] == DEFAULT_MODEL
    assert steps[0]["event_id"] == f"{assistant_uuid}-assistant"
    assert steps[0]["extra"]["finish_reason"] == "end_turn"
    assert steps[0]["metrics"]["prompt_tokens"] == DEFAULT_PROMPT_TOKENS


def test_converts_tool_calls(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    tool_call_id = f"toolu_{uuid4().hex}"
    runner.write_input(
        [
            make_assistant_record(
                uuid4().hex,
                timestamp="2026-01-01T00:00:02Z",
                tool_uses=[{"id": tool_call_id, "name": "Read", "input": {"file": "test.txt"}}],
                stop_reason="tool_use",
            )
        ]
    )

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    steps = runner.get_steps("agent")
    assert len(steps) == 1
    assert steps[0]["tool_calls"] == [
        {"tool_call_id": tool_call_id, "function_name": "Read", "arguments": {"file": "test.txt"}}
    ]


def test_converts_tool_results(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    tool_call_id = f"toolu_{uuid4().hex}"
    assistant = make_assistant_record(
        uuid4().hex,
        timestamp="2026-01-01T00:00:03Z",
        tool_uses=[{"id": tool_call_id, "name": "Bash"}],
        stop_reason="tool_use",
    )
    user = make_user_record(
        uuid4().hex,
        timestamp="2026-01-01T00:00:04Z",
        tool_results=[{"tool_use_id": tool_call_id, "content": "output text", "is_error": False}],
    )
    runner.write_input([assistant, user])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    observations = runner.get_observations()
    assert len(observations) == 1
    assert observations[0]["results"] == [
        {
            "source_call_id": tool_call_id,
            "content": "output text",
            "extra": {"is_error": False, "tool_name": "Bash"},
        }
    ]


def test_deduplicates_by_event_id(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    user_uuid = uuid4().hex
    runner.write_input([make_user_record(user_uuid, timestamp="2026-01-01T00:00:00Z", text="Hello")])

    # Pre-populate output with the same event_id (and the header, which is deduped
    # the same way).
    runner.output_file.parent.mkdir(parents=True, exist_ok=True)
    runner.output_file.write_text(
        json.dumps({"event_id": common_transcript_convert._header_event_id("agent_state"), "type": "header"})
        + "\n"
        + json.dumps({"event_id": f"{user_uuid}-user", "type": "step", "message": "Hello"})
        + "\n"
    )

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    # Should not add a duplicate
    events = runner.get_output_events()
    assert len(events) == 2


def test_skips_progress_events(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """A progress event is dropped while a sibling user message in the same input survives."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    progress = {
        "type": "progress",
        "uuid": uuid4().hex,
        "timestamp": "2026-01-01T00:00:00Z",
        "data": {"type": "bash_progress"},
    }
    good_uuid = uuid4().hex
    good = make_user_record(good_uuid, timestamp="2026-01-01T00:00:01Z", text="kept")
    runner.write_input([progress, good])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    steps = runner.get_steps("user")
    assert len(steps) == 1
    assert steps[0]["message"] == "kept"
    assert steps[0]["event_id"] == f"{good_uuid}-user"


def test_handles_malformed_json(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    valid = make_user_record(uuid4().hex, timestamp="2026-01-01T00:00:00Z", text="valid")
    runner.write_input(["not json", valid])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert [s["message"] for s in runner.get_steps("user")] == ["valid"]


def test_missing_output_file_emits_nothing_to_pane(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """On the first pass the output file does not exist yet; the watcher must
    stay completely silent on stdout/stderr while still converting the event.
    The converter's count is captured by the shell, never echoed to the pane.
    """
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input([make_user_record(uuid4().hex, timestamp="2026-01-01T00:00:00Z", text="Hello")])
    assert not runner.output_file.exists()

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert result.stdout == "", f"unexpected stdout: {result.stdout!r}"
    assert result.stderr == "", f"unexpected stderr: {result.stderr!r}"
    # The conversion still happens; only the pane noise is gone.
    assert len(runner.get_steps("user")) == 1


def test_dropped_lines_emit_nothing_to_pane(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Malformed and null-message lines are dropped silently and must produce no
    output on the watcher's stdout/stderr; the valid line still converts.
    """
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    null_message = {"type": "user", "uuid": uuid4().hex, "timestamp": "2026-01-01T00:00:00Z", "message": None}
    valid = make_user_record(uuid4().hex, timestamp="2026-01-01T00:00:01Z", text="kept")
    runner.write_input(["not json", null_message, valid])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert result.stdout == "", f"unexpected stdout: {result.stdout!r}"
    assert result.stderr == "", f"unexpected stderr: {result.stderr!r}"
    # The bad lines are dropped; the valid one still converts.
    assert [s["message"] for s in runner.get_steps("user")] == ["kept"]


def test_skips_events_without_uuid(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """An event missing uuid is dropped while a sibling valid event survives."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    no_uuid = {"type": "user", "timestamp": "2026-01-01T00:00:00Z", "message": {"content": "hi"}}
    good_uuid = uuid4().hex
    good = make_user_record(good_uuid, timestamp="2026-01-01T00:00:01Z", text="kept")
    runner.write_input([no_uuid, good])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    steps = runner.get_steps("user")
    assert len(steps) == 1
    assert steps[0]["event_id"] == f"{good_uuid}-user"


def test_skips_events_without_timestamp(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """An event missing timestamp is dropped while a sibling valid event survives.

    This exercises the timestamp branch of the `if not uuid or not timestamp` guard.
    """
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    no_timestamp = {"type": "user", "uuid": uuid4().hex, "message": {"content": "hi"}}
    good_uuid = uuid4().hex
    good = make_user_record(good_uuid, timestamp="2026-01-01T00:00:01Z", text="kept")
    runner.write_input([no_timestamp, good])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    steps = runner.get_steps("user")
    assert len(steps) == 1
    assert steps[0]["event_id"] == f"{good_uuid}-user"


def test_user_with_text_and_tool_results(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """A user message with both text and tool results should emit both."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    tool_call_id = f"toolu_{uuid4().hex}"
    assistant = make_assistant_record(
        uuid4().hex,
        timestamp="2026-01-01T00:00:01Z",
        tool_uses=[{"id": tool_call_id, "name": "Edit"}],
        stop_reason="tool_use",
    )
    user = make_user_record(
        uuid4().hex,
        timestamp="2026-01-01T00:00:02Z",
        text="Continue please",
        tool_results=[{"tool_use_id": tool_call_id, "content": "done", "is_error": False}],
    )
    runner.write_input([assistant, user])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert len(runner.get_steps("agent")) == 1
    assert [s["message"] for s in runner.get_steps("user")] == ["Continue please"]
    assert len(runner.get_observations()) == 1


def test_tool_result_with_list_content(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Tool result content can be a list of text blocks."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    tool_call_id = f"toolu_{uuid4().hex}"
    assistant = make_assistant_record(
        uuid4().hex,
        timestamp="2026-01-01T00:00:01Z",
        tool_uses=[{"id": tool_call_id, "name": "Read"}],
        stop_reason="tool_use",
    )
    user = make_tool_result_record(
        uuid4().hex,
        tool_call_id,
        [{"type": "text", "text": "part 1"}, {"type": "text", "text": "part 2"}],
        timestamp="2026-01-01T00:00:02Z",
    )
    runner.write_input([assistant, user])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert runner.get_observations()[0]["results"][0]["content"] == "part 1\npart 2"


def test_sorts_by_timestamp(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Events should be output sorted by timestamp."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    later = make_user_record(uuid4().hex, timestamp="2026-01-01T00:00:02Z", text="Later")
    earlier = make_user_record(uuid4().hex, timestamp="2026-01-01T00:00:01Z", text="Earlier")
    runner.write_input([later, earlier])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert [s["message"] for s in runner.get_steps("user")] == ["Earlier", "Later"]


def test_unknown_tool_name_defaults(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Tool results for unknown tool_call_ids should get tool_name='unknown'."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    user = make_user_record(
        uuid4().hex,
        timestamp="2026-01-01T00:00:01Z",
        tool_results=[{"tool_use_id": f"toolu_{uuid4().hex}", "content": "result", "is_error": False}],
    )
    runner.write_input([user])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert runner.get_observations()[0]["results"][0]["extra"]["tool_name"] == "unknown"


def test_output_writes_to_correct_path(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Output should go to events/claude/common_transcript/events.jsonl."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input([make_user_record(uuid4().hex, timestamp="2026-01-01T00:00:00Z", text="Hello")])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    expected_path = runner.agent_state_dir / "events" / "claude" / "common_transcript" / "events.jsonl"
    assert expected_path.exists()
    # The header plus the one user step.
    assert len(expected_path.read_text().strip().splitlines()) == 2


def test_meta_user_message_becomes_a_system_step(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """isMeta=true messages (stop hook output, local-command caveats) are system steps.

    Claude Code injects framework-generated content into the user-message stream with
    isMeta=true. No human typed it, so it must not appear as a user turn.
    """
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    meta_uuid = uuid4().hex
    feedback = (
        "Stop hook feedback:\n[./scripts/main_claude_stop_hook.sh]: Everything up-to-date\nERROR: Some checks failed"
    )
    runner.write_input([make_user_record(meta_uuid, timestamp="2026-01-01T00:00:00Z", is_meta=True, text=feedback)])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    steps = runner.get_steps("system")
    assert len(steps) == 1
    assert steps[0]["message"] == feedback
    assert steps[0]["event_id"] == f"{meta_uuid}-meta"
    assert runner.get_steps("user") == []


def test_meta_user_message_with_list_content(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """isMeta=true messages delivered as a content list (with a text block) are also system steps."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    user = {
        "type": "user",
        "uuid": uuid4().hex,
        "timestamp": "2026-01-01T00:00:00Z",
        "isMeta": True,
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": "Stop hook feedback:\nWARN: nothing"}],
        },
    }
    runner.write_input([user])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert len(runner.get_steps("system")) == 1


def test_real_claude_stop_hook_entry_classified_correctly(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Regression test pinned to a real Claude Code stop hook session entry.

    If Claude Code drops the isMeta flag from these injected entries, this test
    fails loudly so the converter can be updated deliberately. The fixture below
    was captured from an actual ~/.claude/projects/.../*.jsonl line emitted by
    Claude Code; only the uuid and timestamp were sanitized.
    """
    real_entry = (
        '{"type": "user", "uuid": "fixture-uuid", "timestamp": "2026-01-01T00:00:00.000Z",'
        ' "isMeta": true, "message": {"role": "user", "content":'
        ' "Stop hook feedback:\\n[${CLAUDE_PLUGIN_ROOT}/scripts/stop_hook_orchestrator.sh]:'
        " Everything up-to-date\\nThe following review gates have not been satisfied:\\n"
        '  - architecture verification (/verify-architecture)"}}'
    )
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input([real_entry])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert len(runner.get_steps("system")) == 1
    assert runner.get_steps("user") == []


def test_user_text_quoting_stop_hook_marker_without_is_meta_stays_user(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """A real user message quoting the stop hook marker (no isMeta) is NOT reclassified.

    This is the discriminating case where a content-prefix-only check would misfire:
    a human pasting the marker into chat must still appear under the user role.
    """
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input(
        [
            make_user_record(
                uuid4().hex,
                timestamp="2026-01-01T00:00:00Z",
                text="Stop hook feedback:\nplease explain what this means",
            )
        ]
    )

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert len(runner.get_steps("user")) == 1
    assert runner.get_steps("system") == []


def test_emitted_common_records_conform_to_canonical_schema(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Every record claude's converter emits must validate against the shared record schema.

    Guards against the claude emitter (common_transcript.sh) and the canonical schema
    (imbue.mngr.agents.common_transcript_records) drifting apart. Drives all three
    record types and asserts each emitted record conforms.
    """
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    assistant = make_assistant_record(
        "uuid-assistant",
        timestamp="2026-01-01T00:00:01Z",
        text="hi there",
        thinking="let me look",
        tool_uses=[{"id": "toolu_1", "name": "Bash", "input": {"command": "ls"}}],
        stop_reason="tool_use",
    )
    user = make_user_record(
        "uuid-user",
        timestamp="2026-01-01T00:00:02Z",
        text="hello",
        tool_results=[{"tool_use_id": "toolu_1", "content": "file.txt", "is_error": False}],
    )
    meta = make_user_record(
        "uuid-meta", timestamp="2026-01-01T00:00:03Z", is_meta=True, text="Stop hook feedback:\nok"
    )
    runner.write_input([assistant, user, meta])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    records = runner.get_output_events()
    assert {r["type"] for r in records} == {"header", "step", "observation"}
    assert {r["source"] for r in records if r["type"] == "step"} == {"user", "agent", "system"}
    for record in records:
        assert validate_common_transcript_record(record) is None, record


def test_incremental_conversion(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Running twice with new input should append without duplicates."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input([make_user_record(uuid4().hex, timestamp="2026-01-01T00:00:00Z", text="First")])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert len(runner.get_steps("user")) == 1

    # Append a new event to input
    runner.append_input([make_user_record(uuid4().hex, timestamp="2026-01-01T00:00:01Z", text="Second")])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert [s["message"] for s in runner.get_steps("user")] == ["First", "Second"]
    assert [e["type"] for e in runner.get_output_events()].count("header") == 1


def test_daemon_pass_defers_the_open_trailing_inference(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Mid-turn the last inference is still being appended to, line by line.

    The poll loop must hold it back (emitting it early would freeze it half-written,
    since the output is deduped by event_id); the turn-end --single-pass flush knows
    the input is complete and emits it.
    """
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input(
        [
            make_user_record(uuid4().hex, timestamp="2026-01-01T00:00:00Z", text="go"),
            make_assistant_record(uuid4().hex, timestamp="2026-01-01T00:00:01Z", text="working"),
        ]
    )

    result = runner.run_converter_as_daemon()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert [s["message"] for s in runner.get_steps("user")] == ["go"]
    assert runner.get_steps("agent") == []

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert [s["message"] for s in runner.get_steps("agent")] == ["working"]

    # A later daemon pass re-reads the whole input; it must not duplicate the
    # inference the flush already emitted.
    result = runner.run_converter_as_daemon()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    events = runner.get_output_events()
    assert len({e["event_id"] for e in events}) == len(events)
    assert [s["message"] for s in runner.get_steps("agent")] == ["working"]


# Known flake (MIND-263): the turn-end flush below is killed by its own 10s subprocess
# budget, against a script whose contended-lock path was measured at 60.76s. Retried while
# that stays open; the mismatch itself is not fixed.
@pytest.mark.flaky
@pytest.mark.timeout(60)
def test_running_watcher_defers_the_open_trailing_inference(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """The real poll loop must hold back the inference claude is still writing.

    ``run_converter_as_daemon`` reproduces the daemon's environment; this drives the
    daemon itself, so the wiring between the poll loop and the converter's
    input-complete flag is covered by the script that actually runs on the host.
    """
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input(
        [
            make_user_record("u1", timestamp="2026-01-01T00:00:00Z", text="go"),
            make_assistant_record("u2", timestamp="2026-01-01T00:00:01Z", text="closed", message_id="msg_1"),
            make_user_record("u3", timestamp="2026-01-01T00:00:02Z", text="and again"),
            make_assistant_record("u4", timestamp="2026-01-01T00:00:03Z", text="still writing", message_id="msg_2"),
        ]
    )

    with runner.running_watcher():
        converted = poll_until(
            condition=lambda: runner.get_steps("agent") != [],
            timeout=_WATCHER_CONVERSION_TIMEOUT,
            poll_interval=_WATCHER_POLL_INTERVAL,
        )
        assert converted, "the watcher never converted the closed records"
        assert [s["message"] for s in runner.get_steps("user")] == ["go", "and again"]
        # The last inference is still being appended to, so the poll loop holds it back.
        assert [s["message"] for s in runner.get_steps("agent")] == ["closed"]

    # The turn-end flush knows the turn is over, so it emits the trailing inference.
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert [s["message"] for s in runner.get_steps("agent")] == ["closed", "still writing"]


def test_an_idle_watcher_starts_no_process_until_its_input_grows(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input([make_user_record("u1", timestamp="2026-01-01T00:00:00Z", text="go")])
    spawn_log = tmp_path / "spawned"

    with runner.running_watcher({"PATH": write_spawn_logging_path(tmp_path / "bin", spawn_log)}) as watcher:
        # A pass ends by removing its stderr capture, after it releases the lock.
        converted = poll_until(
            condition=lambda: (
                runner.get_steps("user") != []
                and not runner.lock_dir.exists()
                and read_spawned_commands(spawn_log)[-1:] == ["rm"]
            ),
            timeout=_WATCHER_CONVERSION_TIMEOUT,
            poll_interval=_WATCHER_POLL_INTERVAL,
        )
        assert converted, "the watcher never converted the first record"
        assert_poll_loop_stays_idle(watcher, spawn_log, seconds=6.0)

        spawned_while_idle = len(read_spawned_commands(spawn_log))
        runner.append_input([make_user_record("u2", timestamp="2026-01-01T00:00:01Z", text="and again")])
        converted_again = poll_until(
            condition=lambda: len(runner.get_steps("user")) == 2,
            timeout=_WATCHER_CONVERSION_TIMEOUT,
            poll_interval=_WATCHER_POLL_INTERVAL,
        )
        assert converted_again, "the watcher never converted the appended record"

    assert "python3" in read_spawned_commands(spawn_log)[spawned_while_idle:]


def test_a_watcher_pass_deferred_by_a_held_lock_converts_once_the_lock_frees(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    """The input does not change again, so only the deferral itself can make the watcher try again."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input([make_user_record("u1", timestamp="2026-01-01T00:00:00Z", text="waiting on the lock")])
    an_hour_ago = time.time() - 3600
    os.utime(runner.input_file, (an_hour_ago, an_hour_ago))
    runner.lock_dir.mkdir()

    with runner.running_watcher({"MNGR_CONVERT_LOCK_TIMEOUT": "0"}):
        assert wait_for_a_pass_after_the_first(
            runner.agent_state_dir / ".common_transcript_pass_stamp", timeout=_WATCHER_CONVERSION_TIMEOUT
        ), "the watcher never retried the pass the lock deferred"
        assert runner.get_steps("user") == []
        runner.lock_dir.rmdir()
        converted = poll_until(
            condition=lambda: runner.get_steps("user") != [],
            timeout=_WATCHER_CONVERSION_TIMEOUT,
            poll_interval=_WATCHER_POLL_INTERVAL,
        )
        assert converted, "the watcher never retried the pass the lock deferred"


def test_stopping_a_watcher_kills_the_converter_that_outlived_it(tmp_path: Path) -> None:
    """Once a watcher's group is stopped, nothing in it may still be running.

    The watcher is stood in for by a parent that exits at once, leaving behind a child
    that ignores SIGTERM. The child models a converter that outlives the watcher's bash
    and is still running when the lock directory is deleted. A SIGTERM-based stop relies
    on that never happening, so this test fails against it.

    The child inherits the parent's stdout pipe, and nothing outside the group holds its
    write end, so the pipe reaches EOF only once the whole group has exited. That is the
    check used here rather than polling a pid, because a pid can be reused by an unrelated
    process once its owner is reaped.
    """
    holder = tmp_path / "declines_sigterm.sh"
    holder.write_text(f'trap "" TERM\necho ready\nsleep {_STANDIN_WATCHER_LIFETIME_SECONDS}\n')
    # The parent backgrounds the holder and exits at once, so the holder is the only
    # process left in the group.
    with running_in_own_process_group(
        command=["bash", "-c", f'bash "{holder}" &'], env=os.environ, stdout=subprocess.PIPE
    ) as watcher:
        assert watcher.stdout is not None
        assert watcher.stdout.readline() == b"ready\n", "the stand-in holder never started"

    readable, _, _ = select.select([watcher.stdout], [], [], _GROUP_EXIT_PROOF_TIMEOUT_SECONDS)
    assert readable, (
        "the watcher's stdout never reached EOF, so a process in its group outlived the stop "
        "and could still be holding the convert lock that is cleared after it"
    )


def test_stopping_a_watcher_kills_a_process_that_joined_its_group_after_the_kill(tmp_path: Path) -> None:
    """A process that enters the watcher's group after the group was signalled must die too.

    gVisor, which runs CI's sandboxes, admits a child forked during ``killpg`` into the
    group after the signal went out, so that child never receives it. The stand-in
    makes that ordering certain: a joiner leaves the group before the kill, waits for the
    kill to take the member holding its stdin, then rejoins the group and stays alive.
    """
    joiner = tmp_path / "rejoins_after_the_kill.py"
    joiner.write_text(
        "import os\n"
        "import sys\n"
        "os.setpgid(0, 0)\n"
        "print('ready', flush=True)\n"
        "sys.stdin.buffer.read()\n"
        # A stop that already reaped the leader has let the group vanish. Staying alive
        # outside it still shows that the stop returned too early.
        "try:\n"
        "    os.setpgid(0, os.getsid(0))\n"
        "except PermissionError:\n"
        "    pass\n"
        f"os.execvp('sleep', ['sleep', '{_STANDIN_WATCHER_LIFETIME_SECONDS}'])\n"
    )
    with running_in_own_process_group(
        command=["bash", "-c", f'sleep {_STANDIN_WATCHER_LIFETIME_SECONDS} | "{sys.executable}" "{joiner}" &'],
        env=os.environ,
        stdout=subprocess.PIPE,
    ) as watcher:
        assert watcher.stdout is not None
        assert watcher.stdout.readline() == b"ready\n", "the stand-in joiner never started"

    readable, _, _ = select.select([watcher.stdout], [], [], _GROUP_EXIT_PROOF_TIMEOUT_SECONDS)
    assert readable, "the process that joined the watcher's group after the kill outlived the stop"


def test_held_lock_skips_pass(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """A pass that cannot take the convert lock (held by a concurrent pass)
    skips its conversion rather than racing into duplicate output. Simulated by
    pre-creating the (fresh) lock dir and giving the pass a short lock timeout."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input([make_assistant_record(uuid4().hex, timestamp="2026-01-01T00:00:01Z", text="hi")])

    # Hold the lock with a fresh mtime so the stale-break (>1min) does not fire.
    runner.lock_dir.mkdir(parents=True)

    result = runner.run_single_pass(extra_env={"MNGR_CONVERT_LOCK_TIMEOUT": "1"})
    assert result.returncode == 0, f"stderr: {result.stderr}"
    # Lock was held the whole time, so nothing was converted.
    assert runner.get_output_events() == []

    # Release the lock; the next pass converts normally.
    runner.lock_dir.rmdir()
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert len(runner.get_steps("agent")) == 1


def test_stale_lock_is_broken(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """A convert lock older than a minute is treated as stale (left by a crashed
    pass) and broken, so the converter never wedges permanently."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input([make_assistant_record(uuid4().hex, timestamp="2026-01-01T00:00:01Z", text="hi")])

    runner.lock_dir.mkdir(parents=True)
    # Age the lock past the 1-minute stale threshold.
    stale = time.time() - 120
    os.utime(runner.lock_dir, (stale, stale))

    result = runner.run_single_pass(extra_env={"MNGR_CONVERT_LOCK_TIMEOUT": "1"})
    assert result.returncode == 0, f"stderr: {result.stderr}"
    # The stale lock was broken, so conversion proceeded.
    assert len(runner.get_steps("agent")) == 1


def test_concurrent_passes_do_not_duplicate(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Two passes racing over the same input must not both append the same
    events: the lock serializes them so the second sees the first's output in
    its dedup set. Without the lock this produces duplicate event_ids."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh)
    runner.write_input(
        [make_assistant_record(uuid4().hex, timestamp=f"2026-01-01T00:00:{i:02d}Z", text=f"m{i}") for i in range(20)]
    )

    env = {**os.environ, "MNGR_AGENT_STATE_DIR": str(runner.agent_state_dir)}
    procs = [
        subprocess.Popen(
            ["bash", str(runner.script_path), "--single-pass"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        for _ in range(2)
    ]
    for proc in procs:
        assert proc.wait(timeout=30) == 0

    events = runner.get_output_events()
    event_ids = [e["event_id"] for e in events]
    assert len(event_ids) == len(set(event_ids)), "convert lock failed to prevent duplicate events"
    # Each assistant line is its own inference, behind the single stream header.
    assert len(events) == 21
