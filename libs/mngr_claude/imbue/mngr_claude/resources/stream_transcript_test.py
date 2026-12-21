"""Tests for stream_transcript.sh.

Exercises the script's core behaviors by running it with --single-pass in a
controlled filesystem layout. Each test sets up:
  - A fake agent state dir with session history, session JSONL files, and a stub mngr_log.sh
  - A fake ~/.claude/projects/ directory (via HOME override)

The --single-pass flag makes the script run initialization + one poll cycle
then exit, so tests are fast and deterministic.
"""

from __future__ import annotations

import importlib.resources
import json
import os
import shlex
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from collections.abc import Mapping
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from imbue.mngr import resources as mngr_resources
from imbue.mngr.hosts.background_tasks import SESSION_TITLE_RELATIVE_PATH
from imbue.mngr.primitives import TurnEndKind
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import assert_poll_loop_stays_idle
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import read_session_title_in
from imbue.mngr.utils.testing import read_spawned_commands
from imbue.mngr.utils.testing import read_turn_end_in
from imbue.mngr.utils.testing import wait_for_a_pass_after_the_first
from imbue.mngr.utils.testing import write_spawn_logging_path
from imbue.mngr_claude.claude_config import encode_claude_project_dir_name
from imbue.mngr_claude.resources.testing import make_user_record

# Helpers


def _make_jsonl_line(uuid: str | None = None) -> str:
    """Create a minimal Claude session JSONL line with a uuid field."""
    line_uuid = uuid if uuid is not None else uuid4().hex
    return json.dumps({"uuid": line_uuid, "type": "assistant", "timestamp": "2026-01-01T00:00:00Z"})


def _append_lines(path: Path, lines: list[str]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write("".join(line + "\n" for line in lines))


def _iso_z_timestamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _make_user_record_line(content: Any, timestamp_epoch: float | None) -> str:
    """Create a raw session line for a `user` record with the given message content."""
    record: dict[str, Any] = {
        "uuid": uuid4().hex,
        "type": "user",
        "message": {"role": "user", "content": content},
    }
    if timestamp_epoch is not None:
        record["timestamp"] = _iso_z_timestamp(timestamp_epoch)
    return json.dumps(record)


def _make_interrupt_sentinel_line(
    timestamp_epoch: float | None, sentinel_text: str = "[Request interrupted by user]"
) -> str:
    """Create a raw session line for the `user` record claude appends when a turn is interrupted."""
    return _make_user_record_line([{"type": "text", "text": sentinel_text}], timestamp_epoch)


def _make_stop_hook_block_feedback_line(timestamp_epoch: float) -> str:
    """Create a raw session line for the `user` record claude appends itself when a stop hook blocks the turn end."""
    return json.dumps(
        make_user_record(
            uuid4().hex,
            text="Stop hook feedback:\n[check.sh]: Not done yet.\n",
            is_meta=True,
            timestamp=_iso_z_timestamp(timestamp_epoch),
        )
    )


def _make_assistant_record_line(timestamp_epoch: float) -> str:
    """Create a raw session line for an `assistant` record (a reply calling a tool)."""
    return json.dumps(
        {
            "uuid": uuid4().hex,
            "type": "assistant",
            "timestamp": _iso_z_timestamp(timestamp_epoch),
            "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tool-1", "name": "Bash"}]},
        }
    )


def _make_queue_operation_line(operation: str, timestamp_epoch: float) -> str:
    """Create a raw session line for a `queue-operation` record (Claude's prompt queue)."""
    return json.dumps(
        {"type": "queue-operation", "operation": operation, "timestamp": _iso_z_timestamp(timestamp_epoch)}
    )


def _make_stop_hook_summary_line(timestamp_epoch: float) -> str:
    """Create a raw session line for the `system` record claude writes once a turn's stop hooks finish."""
    return json.dumps(
        {
            "uuid": uuid4().hex,
            "type": "system",
            "subtype": "stop_hook_summary",
            "timestamp": _iso_z_timestamp(timestamp_epoch),
        }
    )


def _make_custom_title_line(title: str, session_id: str) -> str:
    """Create a raw session line for the record claude appends for a session's custom title (e.g. from /rename)."""
    return json.dumps(
        {"type": "custom-title", "customTitle": title, "sessionId": session_id},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _make_ai_title_line(title: str, session_id: str) -> str:
    """Create a raw session line for the record claude appends for the title it generated for a session."""
    return json.dumps(
        {"type": "ai-title", "aiTitle": title, "sessionId": session_id}, ensure_ascii=False, separators=(",", ":")
    )


def _write_lines(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n" if lines else "", encoding="utf-8")


def _read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line for line in path.read_text().splitlines() if line.strip()]


def _count_projects_tree_searches(trace: str, session_id: str) -> int:
    """How many times a ``bash -x`` trace of the streamer searched all of ``projects/`` for ``session_id``'s file
    and missed: a glob that matches nothing stays the literal pattern, which the search then tests for."""
    return sum(1 for line in trace.splitlines() if " -f " in line and f"/projects/*/{session_id}.jsonl" in line)


def _count_poll_waits(trace_file: Path) -> int:
    """How many waits between poll cycles a ``bash -x`` trace of the daemon has started."""
    if not trace_file.exists():
        return 0
    return sum(
        1
        for line in trace_file.read_text().splitlines()
        if line.lstrip("+").startswith(" mngr_common_transcript_poll_wait ")
    )


def _extract_uuids(lines: list[str]) -> list[str]:
    uuids = []
    for line in lines:
        try:
            uuids.append(json.loads(line)["uuid"])
        except (json.JSONDecodeError, KeyError):
            pass
    return uuids


class ScriptRunner:
    """Helper to run stream_transcript.sh in a test environment."""

    def __init__(self, tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
        self.tmp_path = tmp_path
        self.agent_state_dir = tmp_path / "agent_state"
        self.host_dir = tmp_path / "host"
        # Fake HOME so ~/.claude/projects/ resolves to our test dir
        self.fake_home = tmp_path / "fakehome"
        self.claude_projects_dir = self.fake_home / ".claude" / "projects"

        # Create directory structure
        self.agent_state_dir.mkdir(parents=True)
        self.host_dir.mkdir(parents=True)
        self.claude_projects_dir.mkdir(parents=True)
        (self.agent_state_dir / "commands").mkdir(parents=True)
        (self.agent_state_dir / "events" / "logs" / "stream_transcript").mkdir(parents=True)

        # Write stub mngr_log.sh
        log_path = self.agent_state_dir / "commands" / "mngr_log.sh"
        log_path.write_text(stub_mngr_log_sh)
        log_path.chmod(0o755)

        # Write the real mngr_transcript_lib.sh (the streamer sources it).
        lib_path = self.agent_state_dir / "commands" / "mngr_transcript_lib.sh"
        lib_path.write_text(mngr_transcript_lib_sh)
        lib_path.chmod(0o755)

        # The streamer sources the real shared lib to take the convert lock.
        convert_lib_path = self.agent_state_dir / "commands" / "mngr_common_transcript_lib.sh"
        convert_lib_path.write_text(
            importlib.resources.files(mngr_resources).joinpath("mngr_common_transcript_lib.sh").read_text()
        )
        convert_lib_path.chmod(0o755)

        # The streamer sources the real background task library to record an interrupted turn's end.
        self.background_task_lib_path = self.agent_state_dir / "commands" / "mngr_background_task_lib.sh"
        self.background_task_lib_path.write_text(
            importlib.resources.files(mngr_resources).joinpath("mngr_background_task_lib.sh").read_text()
        )

        # Standard paths
        self.script_path = Path(__file__).parent / "stream_transcript.sh"
        self.history_file = self.agent_state_dir / "claude_session_id_history"
        self.output_file = self.agent_state_dir / "logs" / "claude_transcript" / "events.jsonl"
        self.offset_dir = self.agent_state_dir / "plugin" / "claude" / ".transcript_offsets"
        self.session_search_backoff_dir = self.offset_dir / ".session_search_backoff"
        # The mkdir-based mutex the streamer takes around its emit and reconciliation.
        self.lock_dir = self.agent_state_dir / ".common_transcript_convert.lock"
        self.session_title_file = self.agent_state_dir / SESSION_TITLE_RELATIVE_PATH

    def read_session_title(self) -> str | None:
        """The session_title the streamer wrote, decoded as UTF-8; None when there is none."""
        return read_session_title_in(self.agent_state_dir)

    def is_lock_taken_from_the_streamer(self) -> bool:
        """Take the lock the way the streamer does, by making its directory; False while the streamer holds it."""
        try:
            self.lock_dir.mkdir()
        except FileExistsError:
            return False
        return True

    def add_session(self, session_id: str, lines: list[str]) -> Path:
        """Create a session JSONL file and add the session to the history."""
        project_hash = get_short_random_string()
        session_dir = self.claude_projects_dir / project_hash
        session_dir.mkdir(parents=True, exist_ok=True)
        session_file = session_dir / f"{session_id}.jsonl"
        _write_lines(session_file, lines)

        self.history_file.parent.mkdir(parents=True, exist_ok=True)
        with self.history_file.open("a") as f:
            f.write(f"{session_id} hook\n")

        return session_file

    def set_offset(self, session_id: str, offset: int) -> None:
        self.offset_dir.mkdir(parents=True, exist_ok=True)
        (self.offset_dir / session_id).write_text(str(offset))

    def get_offset(self, session_id: str) -> int:
        offset_file = self.offset_dir / session_id
        if offset_file.exists():
            return int(offset_file.read_text().strip())
        return 0

    def get_output_lines(self) -> list[str]:
        return _read_lines(self.output_file)

    def get_output_uuids(self) -> list[str]:
        return _extract_uuids(self.get_output_lines())

    def get_work_dir_project_dir(self, work_dir: Path) -> Path:
        """The projects/ subdir Claude files the sessions of a claude started in ``work_dir`` under."""
        return self.claude_projects_dir / encode_claude_project_dir_name(work_dir.resolve())

    def start_daemon(
        self, extra_env: Mapping[str, str] | None = None, trace_file: Path | None = None
    ) -> subprocess.Popen[bytes]:
        """Start the real poll loop (no --single-pass); it never exits on its own.

        Its own process group, so stop_daemon can reach the whole loop with one
        signal. The caller owns the handle and must stop it by that exact handle.
        With ``trace_file``, the loop runs under ``bash -x`` and its trace goes there.
        """
        bash_command = ["bash", "-x"] if trace_file is not None else ["bash"]
        with open(trace_file if trace_file is not None else os.devnull, "w") as stderr:
            return subprocess.Popen(
                [*bash_command, str(self.script_path)],
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                env={
                    **os.environ,
                    "MNGR_AGENT_STATE_DIR": str(self.agent_state_dir),
                    "HOME": str(self.fake_home),
                    "CLAUDE_CONFIG_DIR": str(self.fake_home / ".claude"),
                    **(extra_env or {}),
                },
                start_new_session=True,
            )

    def stop_daemon(self, daemon: subprocess.Popen[bytes]) -> None:
        """Stop a daemon started by ``start_daemon``, along with anything it is running.

        The kill precedes the wait: waiting frees bash's pid, which is also the group
        id, and a later killpg could hit an unrelated group.
        """
        try:
            os.killpg(daemon.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        daemon.wait(timeout=10)

    def set_current_session(self, session_id: str) -> None:
        """Write the claude_session_id marker the SessionStart hook maintains."""
        (self.agent_state_dir / "claude_session_id").write_text(session_id + "\n")

    def create_active_marker(self, mtime_epoch: float) -> Path:
        """Create the agent's `active` marker with its mtime pinned to mtime_epoch."""
        marker = self.agent_state_dir / "active"
        marker.touch()
        os.utime(marker, (mtime_epoch, mtime_epoch))
        return marker

    def mark_idle_as_the_stop_hook_does(
        self, turn_end_kind: TurnEndKind | None, blocks_seen: int, session_id: str
    ) -> None:
        """Leave the state dir as the Stop hook leaves it at a turn end, when it had seen ``blocks_seen``
        stop hook blocks in ``session_id``'s file; None for ``turn_end_kind`` leaves no turn end, as after a prompt."""
        if turn_end_kind is not None:
            (self.agent_state_dir / "turn_end").write_text(f"ended:{int(time.time())} kind:{turn_end_kind}\n")
        (self.agent_state_dir / "idle_since").write_text("2026-01-01T00:00:00.000000000Z\n")
        (self.agent_state_dir / "stop_hook_blocks_seen").write_text(f"{blocks_seen}\n{session_id}.jsonl\n")

    def get_activity_event_lines(self) -> list[str]:
        return _read_lines(self.host_dir / "events" / "mngr" / "activity" / "events.jsonl")

    def run_single_pass(
        self,
        timeout: float = 10.0,
        path_prefix: Path | None = None,
        work_dir: Path | None = None,
        is_traced: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Run the script with --single-pass (initialize + one cycle + exit).

        ``is_traced`` runs it under ``bash -x``, so the trace lands in the result's stderr.
        """
        env = {
            **os.environ,
            "MNGR_AGENT_STATE_DIR": str(self.agent_state_dir),
            "MNGR_HOST_DIR": str(self.host_dir),
            "HOME": str(self.fake_home),
            "CLAUDE_CONFIG_DIR": str(self.fake_home / ".claude"),
        }
        if path_prefix is not None:
            env["PATH"] = f"{path_prefix}{os.pathsep}{env['PATH']}"
        if work_dir is not None:
            env["MNGR_AGENT_WORK_DIR"] = str(work_dir)
        bash_command = ["bash", "-x"] if is_traced else ["bash"]
        result = subprocess.run(
            [*bash_command, str(self.script_path), "--single-pass"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return result


# Tests


def test_empty_history_produces_no_output(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """With no history file, the script should produce no output."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_lines() == []


def test_single_session_emits_all_lines(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """A single session with 3 lines should emit all 3 to the output."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(3)]
    lines = [_make_jsonl_line(u) for u in uuids]
    runner.add_session("sess-1", lines)

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert runner.get_output_uuids() == uuids
    assert runner.get_offset("sess-1") == 3


def test_multiple_sessions_emit_all(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """Multiple sessions should all have their lines emitted."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids_a = [uuid4().hex for _ in range(2)]
    uuids_b = [uuid4().hex for _ in range(2)]

    runner.add_session("sess-a", [_make_jsonl_line(u) for u in uuids_a])
    runner.add_session("sess-b", [_make_jsonl_line(u) for u in uuids_b])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    output_uuids = runner.get_output_uuids()
    assert set(output_uuids) == set(uuids_a + uuids_b)
    assert len(output_uuids) == 4


def test_offset_tracking_skips_already_emitted(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """With a stored offset, only new lines should be emitted."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(5)]
    lines = [_make_jsonl_line(u) for u in uuids]
    runner.add_session("sess-1", lines)

    # Pretend we already emitted the first 3 lines
    runner.set_offset("sess-1", 3)
    runner.output_file.parent.mkdir(parents=True, exist_ok=True)
    _write_lines(runner.output_file, lines[:3])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    output_uuids = runner.get_output_uuids()
    assert output_uuids == uuids
    assert runner.get_offset("sess-1") == 5


def test_reconciliation_after_crash(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """If we crashed after emitting but before saving the offset, reconciliation
    should find the true offset by scanning backwards."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(5)]
    lines = [_make_jsonl_line(u) for u in uuids]
    runner.add_session("sess-1", lines)

    # Simulate crash: offset says 2 (stale), but output has lines 1-4
    runner.set_offset("sess-1", 2)
    runner.output_file.parent.mkdir(parents=True, exist_ok=True)
    _write_lines(runner.output_file, lines[:4])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    output_uuids = runner.get_output_uuids()
    # Reconciliation should find offset=4, then emit only line 5
    assert output_uuids == uuids
    assert runner.get_offset("sess-1") == 5


def test_missing_session_file_no_crash(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """If a session ID is in the history but its file doesn't exist,
    the script should not crash and should produce partial output."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)

    uuids_real = [uuid4().hex for _ in range(2)]
    runner.add_session("sess-real", [_make_jsonl_line(u) for u in uuids_real])

    # Add a session ID to history without creating its file
    with runner.history_file.open("a") as f:
        f.write("sess-missing hook\n")

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert runner.get_output_uuids() == uuids_real


def test_waiting_for_an_unwritten_session_file_spawns_no_find(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A never-messaged chat's session has no file, and its poller looks for one every
    cycle for as long as the chat stays idle; that lookup must not spawn a process.
    The file must still be picked up once Claude writes it."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    with runner.history_file.open("a") as f:
        f.write("sess-unwritten hook\n")
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    real_find = shutil.which("find")
    assert real_find is not None
    find_calls_log = tmp_path / "find_calls.log"
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    find_shim = shim_dir / "find"
    find_shim.write_text(
        f'#!/usr/bin/env bash\necho "$*" >> {shlex.quote(str(find_calls_log))}\nexec {shlex.quote(real_find)} "$@"\n'
    )
    find_shim.chmod(0o755)

    result = runner.run_single_pass(path_prefix=shim_dir, work_dir=work_dir)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not find_calls_log.exists(), f"find was spawned: {find_calls_log.read_text()}"
    assert runner.get_output_lines() == []

    uuids = [uuid4().hex for _ in range(2)]
    _write_lines(
        runner.get_work_dir_project_dir(work_dir) / "sess-unwritten.jsonl", [_make_jsonl_line(u) for u in uuids]
    )
    result = runner.run_single_pass(path_prefix=shim_dir, work_dir=work_dir)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids


def test_a_session_filed_under_the_work_dirs_project_is_read_from_there(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """Claude files a session under the project named after its physical cwd, the agent's work dir.

    The work dir is reached through a symlink and its name holds characters the encoding replaces,
    and a copy of the session filed under another project sorts ahead of it, so a search of the
    whole ``projects/`` tree would read that copy instead.
    """
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    real_work_dir = tmp_path / "real.work_dir"
    real_work_dir.mkdir()
    work_dir_link = tmp_path / "work-link"
    work_dir_link.symlink_to(real_work_dir)
    filed_uuids = [uuid4().hex for _ in range(2)]
    _write_lines(
        runner.get_work_dir_project_dir(real_work_dir) / "sess-filed.jsonl",
        [_make_jsonl_line(u) for u in filed_uuids],
    )
    _write_lines(runner.claude_projects_dir / "-0-another-project" / "sess-filed.jsonl", [_make_jsonl_line()])
    _write_lines(runner.history_file, ["sess-filed startup"])

    result = runner.run_single_pass(work_dir=work_dir_link)

    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == filed_uuids


def test_a_flush_skips_the_projects_search_that_just_missed_but_still_reads_the_work_dirs_project(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A session whose file is gone (Claude deletes old ones) would otherwise cost every flush a search of
    the whole ``projects/`` tree; the next search waits out the last miss, across processes."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _write_lines(runner.history_file, ["sess-later startup"])

    first_pass = runner.run_single_pass(work_dir=work_dir, is_traced=True)
    assert first_pass.returncode == 0, f"stderr: {first_pass.stderr}"
    assert _count_projects_tree_searches(first_pass.stderr, "sess-later") == 1

    second_pass = runner.run_single_pass(work_dir=work_dir, is_traced=True)
    assert second_pass.returncode == 0, f"stderr: {second_pass.stderr}"
    assert _count_projects_tree_searches(second_pass.stderr, "sess-later") == 0

    uuids = [uuid4().hex for _ in range(2)]
    _write_lines(runner.get_work_dir_project_dir(work_dir) / "sess-later.jsonl", [_make_jsonl_line(u) for u in uuids])
    third_pass = runner.run_single_pass(work_dir=work_dir, is_traced=True)

    assert third_pass.returncode == 0, f"stderr: {third_pass.stderr}"
    assert _count_projects_tree_searches(third_pass.stderr, "sess-later") == 0
    assert runner.get_output_uuids() == uuids


def test_a_projects_search_deferred_past_the_longest_delay_runs_anyway(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A miss recorded before the clock stepped back must not hold off the search for longer than a minute."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    _write_lines(runner.history_file, ["sess-skewed startup"])
    runner.session_search_backoff_dir.mkdir(parents=True)
    (runner.session_search_backoff_dir / "sess-skewed").write_text(f"{int(time.time()) + 3600} 60\n")

    result = runner.run_single_pass(is_traced=True)

    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert _count_projects_tree_searches(result.stderr, "sess-skewed") == 1


def test_an_idle_daemon_searches_the_projects_tree_for_a_missing_session_less_and_less_often(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A search of a large ``projects/`` tree is expensive, so a session whose file never turns up must not
    be searched for on every one-second cycle; the search still runs now and then, and finds a late file."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    _write_lines(runner.history_file, ["sess-elsewhere startup"])
    trace_file = tmp_path / "daemon_trace"

    daemon = runner.start_daemon(trace_file=trace_file)
    try:
        assert poll_until(lambda: _count_poll_waits(trace_file) >= 8, timeout=20.0, poll_interval=0.1), (
            "the daemon never waited through eight cycles"
        )
        searches = _count_projects_tree_searches(trace_file.read_text(), "sess-elsewhere")
        assert 2 <= searches <= 3, f"searched the projects tree {searches} times in eight cycles"
        _due_at, delay = (runner.session_search_backoff_dir / "sess-elsewhere").read_text().split()
        assert int(delay) == 5 * 2 ** (searches - 1), f"deferred {delay}s after {searches} misses"

        late_uuids = [uuid4().hex for _ in range(2)]
        _write_lines(
            runner.claude_projects_dir / "another-project" / "sess-elsewhere.jsonl",
            [_make_jsonl_line(u) for u in late_uuids],
        )
        assert poll_until(lambda: runner.get_output_uuids() == late_uuids, timeout=30.0, poll_interval=0.2), (
            f"the daemon never found the late session file: {runner.get_output_uuids()}"
        )
    finally:
        runner.stop_daemon(daemon)


def test_empty_session_file(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """An empty session file should be handled gracefully."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    runner.add_session("sess-empty", [])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_lines() == []
    assert runner.get_offset("sess-empty") == 0


def test_no_duplicate_emission(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """Running the script twice should not produce duplicates."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(3)]
    lines = [_make_jsonl_line(u) for u in uuids]
    runner.add_session("sess-1", lines)

    # First pass
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids

    # Second pass (no new lines)
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids


def test_incremental_emission(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """Adding lines to a session file between passes should emit only new lines."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids_batch1 = [uuid4().hex for _ in range(2)]
    session_file = runner.add_session("sess-1", [_make_jsonl_line(u) for u in uuids_batch1])

    # First pass
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids_batch1
    assert runner.get_offset("sess-1") == 2

    # Append more lines to the session file
    uuids_batch2 = [uuid4().hex for _ in range(3)]
    with session_file.open("a") as f:
        for u in uuids_batch2:
            f.write(_make_jsonl_line(u) + "\n")

    # Second pass
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids_batch1 + uuids_batch2
    assert runner.get_offset("sess-1") == 5


def test_multiple_sessions_concurrent_writes(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """Both sessions can have new lines appended and both should be emitted."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids_a = [uuid4().hex for _ in range(2)]
    uuids_b = [uuid4().hex for _ in range(2)]
    file_a = runner.add_session("sess-a", [_make_jsonl_line(u) for u in uuids_a])
    file_b = runner.add_session("sess-b", [_make_jsonl_line(u) for u in uuids_b])

    # First pass
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    first_uuids = set(runner.get_output_uuids())
    assert first_uuids == set(uuids_a + uuids_b)

    # Append to both sessions
    new_a = uuid4().hex
    new_b = uuid4().hex
    with file_a.open("a") as f:
        f.write(_make_jsonl_line(new_a) + "\n")
    with file_b.open("a") as f:
        f.write(_make_jsonl_line(new_b) + "\n")

    # Second pass
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    all_uuids = set(runner.get_output_uuids())
    assert all_uuids == set(uuids_a + uuids_b + [new_a, new_b])


def test_reconciliation_with_empty_output(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """If the output file is empty but offset is stored, reconciliation
    should reset to 0 and re-emit everything."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(3)]
    lines = [_make_jsonl_line(u) for u in uuids]
    runner.add_session("sess-1", lines)

    # Stale offset with no output
    runner.set_offset("sess-1", 3)

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids
    assert runner.get_offset("sess-1") == 3


def test_offset_clamped_to_file_size(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """If the stored offset exceeds the file size, reconciliation should
    handle it gracefully."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(2)]
    lines = [_make_jsonl_line(u) for u in uuids]
    runner.add_session("sess-1", lines)

    runner.set_offset("sess-1", 100)

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids
    assert runner.get_offset("sess-1") == 2


def test_offset_directory_created(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """The offset directory should be created if it doesn't exist."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    runner.add_session("sess-1", [_make_jsonl_line()])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.offset_dir.exists()
    assert runner.get_offset("sess-1") == 1


def test_offset_stored_in_plugin_claude_directory(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """Offsets should be stored under plugin/claude/.transcript_offsets/."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    runner.add_session("sess-1", [_make_jsonl_line()])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    expected = runner.agent_state_dir / "plugin" / "claude" / ".transcript_offsets" / "sess-1"
    assert expected.exists()
    assert expected.read_text().strip() == "1"


def test_session_added_after_initial_load(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """A session added to the history file after the first pass should be
    picked up on the second pass."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids_a = [uuid4().hex for _ in range(2)]
    runner.add_session("sess-a", [_make_jsonl_line(u) for u in uuids_a])

    # First pass
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids_a

    # Add new session
    uuids_b = [uuid4().hex for _ in range(2)]
    runner.add_session("sess-b", [_make_jsonl_line(u) for u in uuids_b])

    # Second pass
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    all_uuids = runner.get_output_uuids()
    assert set(all_uuids) == set(uuids_a + uuids_b)


def test_history_with_extra_fields(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """History lines with extra fields should correctly extract just the session ID."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuid1 = uuid4().hex
    session_file = runner.claude_projects_dir / "proj1" / "sess-src.jsonl"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    _write_lines(session_file, [_make_jsonl_line(uuid1)])

    runner.history_file.parent.mkdir(parents=True, exist_ok=True)
    runner.history_file.write_text("sess-src hook_type extra_field\n")

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == [uuid1]


def test_duplicate_session_id_in_history(tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str) -> None:
    """Duplicate session IDs in the history file should not cause duplicates."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(2)]
    runner.add_session("sess-dup", [_make_jsonl_line(u) for u in uuids])

    # Add same session ID again
    with runner.history_file.open("a") as f:
        f.write("sess-dup hook\n")

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids


# The empty-file (0-line) boundary is covered by test_empty_session_file, so this
# only exercises a single representative non-zero size; 10/50 walked the identical
# code path and were redundant.
@pytest.mark.parametrize("line_count", [10])
def test_various_file_sizes(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str, line_count: int
) -> None:
    """The script should handle a multi-line session file."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(line_count)]
    lines = [_make_jsonl_line(u) for u in uuids]
    runner.add_session("sess-sized", lines)

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids
    assert runner.get_offset("sess-sized") == line_count


def test_reconciliation_finds_highest_emitted_line(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """Reconciliation should find the LAST emitted line, not just any emitted line."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(10)]
    lines = [_make_jsonl_line(u) for u in uuids]
    runner.add_session("sess-1", lines)

    # Simulate: offset says 3, but output has lines 1-8
    runner.set_offset("sess-1", 3)
    runner.output_file.parent.mkdir(parents=True, exist_ok=True)
    _write_lines(runner.output_file, lines[:8])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    # Reconciliation should find offset=8, emit lines 9-10
    output_uuids = runner.get_output_uuids()
    assert output_uuids == uuids
    assert runner.get_offset("sess-1") == 10


def test_multiple_sessions_partial_reconciliation(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """When one session needs reconciliation and another doesn't, both
    should end up with correct offsets."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids_a = [uuid4().hex for _ in range(4)]
    uuids_b = [uuid4().hex for _ in range(4)]
    lines_a = [_make_jsonl_line(u) for u in uuids_a]
    lines_b = [_make_jsonl_line(u) for u in uuids_b]

    runner.add_session("sess-a", lines_a)
    runner.add_session("sess-b", lines_b)

    # sess-a: stale offset 1, output has lines 1-3
    # sess-b: correct offset 4, output has lines 1-4
    runner.set_offset("sess-a", 1)
    runner.set_offset("sess-b", 4)
    runner.output_file.parent.mkdir(parents=True, exist_ok=True)
    _write_lines(runner.output_file, lines_a[:3] + lines_b[:4])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    output_uuids = set(runner.get_output_uuids())
    assert output_uuids == set(uuids_a + uuids_b)
    assert runner.get_offset("sess-a") == 4
    assert runner.get_offset("sess-b") == 4


def _is_output_read_for_reconciling(trace: str) -> bool:
    """Whether a ``bash -x`` trace of the streamer shows it reading the whole output file to reconcile offsets."""
    return any(line.lstrip("+").startswith(" mngr_transcript_build_id_set ") for line in trace.splitlines())


def test_a_flush_reads_the_output_file_only_while_an_offset_is_in_doubt(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A flush runs at the end of every turn, and the output file grows with every turn the agent has run."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(5)]
    lines = [_make_jsonl_line(u) for u in uuids]
    session_file = runner.add_session("sess-1", lines[:3])

    first_flush = runner.run_single_pass(is_traced=True)
    _append_lines(session_file, lines[3:])
    second_flush = runner.run_single_pass(is_traced=True)

    assert first_flush.returncode == 0 and second_flush.returncode == 0, second_flush.stderr
    assert _is_output_read_for_reconciling(first_flush.stderr)
    assert not _is_output_read_for_reconciling(second_flush.stderr)
    assert runner.get_output_uuids() == uuids


def test_a_crash_after_a_later_append_is_reconciled(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """The streamer died between appending lines and saving their offset, after earlier flushes had gone cleanly."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(5)]
    lines = [_make_jsonl_line(u) for u in uuids]
    session_file = runner.add_session("sess-1", lines[:2])
    assert runner.run_single_pass().returncode == 0

    _append_lines(session_file, lines[2:])
    _append_lines(runner.output_file, lines[2:4])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids
    assert runner.get_offset("sess-1") == 5


def test_a_session_missing_when_a_crash_was_recovered_is_reconciled_once_its_file_appears(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """The flush that recovers from a crash cannot reconcile a session whose file is not there."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(5)]
    lines = [_make_jsonl_line(u) for u in uuids]
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    _write_lines(runner.history_file, ["sess-late hook"])
    runner.set_offset("sess-late", 2)
    _write_lines(runner.output_file, lines[:4])
    assert runner.run_single_pass(work_dir=work_dir).returncode == 0

    _write_lines(runner.get_work_dir_project_dir(work_dir) / "sess-late.jsonl", lines)

    result = runner.run_single_pass(work_dir=work_dir)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids
    assert runner.get_offset("sess-late") == 5


def test_a_new_session_that_opens_with_lines_already_streamed_does_not_repeat_them(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A session forked from another starts with a copy of its lines."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(5)]
    lines = [_make_jsonl_line(u) for u in uuids]
    runner.add_session("sess-original", lines[:3])
    assert runner.run_single_pass().returncode == 0

    runner.add_session("sess-fork", lines)

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == uuids
    assert runner.get_offset("sess-fork") == 5


def test_a_session_file_shorter_than_its_offset_is_reconciled(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(4)]
    lines = [_make_jsonl_line(u) for u in uuids]
    session_file = runner.add_session("sess-1", lines[:3])
    assert runner.run_single_pass().returncode == 0

    replacement_uuid = uuid4().hex
    _write_lines(session_file, [lines[0], _make_jsonl_line(replacement_uuid)])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert runner.get_output_uuids() == [*uuids[:3], replacement_uuid]
    assert runner.get_offset("sess-1") == 2


def test_a_session_file_that_appears_shorter_than_its_offset_while_the_daemon_runs_is_reconciled(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """The daemon counts a cycle's session files before it finds one that has just appeared."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(3)]
    lines = [_make_jsonl_line(u) for u in uuids]
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    session_file = runner.get_work_dir_project_dir(work_dir) / "sess-1.jsonl"
    _write_lines(runner.history_file, ["sess-1 hook"])
    _write_lines(session_file, lines)
    assert runner.run_single_pass(work_dir=work_dir).returncode == 0
    session_file.unlink()

    daemon = runner.start_daemon({"MNGR_AGENT_WORK_DIR": str(work_dir)})
    try:
        assert poll_until((runner.offset_dir / ".daemon_pass_stamp").exists, timeout=30.0, poll_interval=0.05), (
            "the daemon never ran a pass"
        )
        replacement_uuid = uuid4().hex
        # Renamed into place, so the daemon never finds the file without its lines
        staged_file = session_file.with_suffix(".staged")
        _write_lines(staged_file, [lines[0], _make_jsonl_line(replacement_uuid)])
        staged_file.rename(session_file)
        assert poll_until(
            lambda: runner.get_output_uuids() == [*uuids, replacement_uuid], timeout=30.0, poll_interval=0.05
        ), f"the daemon never streamed the line the output lacked: {runner.get_output_uuids()}"
        # The daemon saves the offset just after the line reaches the output
        offset_file = runner.offset_dir / "sess-1"
        assert poll_until(lambda: offset_file.read_text().strip() == "2", timeout=30.0, poll_interval=0.05), (
            f"the daemon never saved the reconciled offset: {offset_file.read_text()!r}"
        )
    finally:
        runner.stop_daemon(daemon)


def test_daemon_does_not_re_emit_what_a_flush_streamed(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A running daemon must not re-stream lines a concurrent flush already emitted.

    The daemon keeps its offsets in memory across cycles while the turn-end
    ``--single-pass`` flush advances the persisted one, so a cycle that trusts the
    in-memory value re-appends every line the flush emitted. The lock is held across
    the whole setup so the daemon cannot act on a half-built state, and a further
    batch appended before the release gives the first unblocked cycle something to
    emit -- which is what makes "it emitted only that batch" observable.
    """
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    streamed = [uuid4().hex for _ in range(5)]
    session_file = runner.add_session("sess-1", [_make_jsonl_line(u) for u in streamed])

    daemon = runner.start_daemon()
    try:
        assert poll_until(condition=lambda: runner.get_output_uuids() == streamed, timeout=30.0, poll_interval=0.2), (
            f"daemon never streamed the first batch: {runner.get_output_uuids()}"
        )

        # The daemon still holds the lock for a moment after its lines reach the output.
        assert poll_until(runner.is_lock_taken_from_the_streamer, timeout=30.0, poll_interval=0.01), (
            "the daemon never released the lock it streamed the first batch under"
        )

        # What the flush does once it holds the lock: emit the new range, then
        # advance the persisted offset past it.
        flushed = [uuid4().hex for _ in range(5)]
        _append_lines(session_file, [_make_jsonl_line(u) for u in flushed])
        _append_lines(runner.output_file, [_make_jsonl_line(u) for u in flushed])
        runner.set_offset("sess-1", len(streamed) + len(flushed))

        remaining = [uuid4().hex for _ in range(5)]
        _append_lines(session_file, [_make_jsonl_line(u) for u in remaining])

        runner.lock_dir.rmdir()

        assert poll_until(
            condition=lambda: remaining[-1] in runner.get_output_uuids(), timeout=30.0, poll_interval=0.2
        ), f"daemon never streamed the batch left for it: {runner.get_output_uuids()}"
        assert runner.get_output_uuids() == streamed + flushed + remaining
        assert runner.get_offset("sess-1") == len(streamed) + len(flushed) + len(remaining)
    finally:
        runner.stop_daemon(daemon)


def _is_after_first_loop_count(spawned_commands: list[str]) -> bool:
    return "rm" in spawned_commands and "wc" in spawned_commands[spawned_commands.index("rm") :]


def test_an_idle_daemon_starts_no_process_until_a_session_is_written(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """Covers both ways a session changes: a file that appears for a session the history already lists, and an append."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    first_batch = [uuid4().hex for _ in range(3)]
    session_file = runner.add_session("sess-written", [_make_jsonl_line(u) for u in first_batch])
    with runner.history_file.open("a") as f:
        f.write("sess-unwritten hook\n")
    spawn_log = tmp_path / "spawned"
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    daemon = runner.start_daemon(
        {"PATH": write_spawn_logging_path(tmp_path / "bin", spawn_log), "MNGR_AGENT_WORK_DIR": str(work_dir)}
    )
    try:
        # The startup backlog emit streams the batch; the loop then opens its wait (an `rm`)
        # and runs its first pass, which counts lines and finds nothing more to emit.
        assert poll_until(
            lambda: (
                runner.get_offset("sess-written") == len(first_batch)
                and not runner.lock_dir.exists()
                and _is_after_first_loop_count(read_spawned_commands(spawn_log))
            ),
            timeout=30.0,
            poll_interval=0.05,
        ), f"daemon never streamed the first batch: {runner.get_output_uuids()}"
        assert_poll_loop_stays_idle(daemon, spawn_log, seconds=3.5)

        spawned_while_idle = len(read_spawned_commands(spawn_log))
        late_batch = [uuid4().hex for _ in range(2)]
        _write_lines(
            runner.get_work_dir_project_dir(work_dir) / "sess-unwritten.jsonl",
            [_make_jsonl_line(u) for u in late_batch],
        )
        assert poll_until(
            lambda: runner.get_output_uuids() == first_batch + late_batch, timeout=30.0, poll_interval=0.05
        ), f"daemon never streamed the late session: {runner.get_output_uuids()}"

        appended = [uuid4().hex for _ in range(2)]
        _append_lines(session_file, [_make_jsonl_line(u) for u in appended])
        assert poll_until(
            lambda: runner.get_output_uuids() == first_batch + late_batch + appended, timeout=30.0, poll_interval=0.05
        ), f"daemon never streamed the append: {runner.get_output_uuids()}"
    finally:
        runner.stop_daemon(daemon)

    assert "wc" in read_spawned_commands(spawn_log)[spawned_while_idle:]


def test_a_daemon_pass_deferred_by_a_held_lock_streams_once_the_lock_frees(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """Nothing the daemon reads changes again, so only the deferral itself can make it try again."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    waiting = [uuid4().hex]
    session_file = runner.add_session("sess-deferred", [_make_jsonl_line(u) for u in waiting])
    an_hour_ago = time.time() - 3600
    for path in (session_file, runner.history_file):
        os.utime(path, (an_hour_ago, an_hour_ago))
    runner.lock_dir.mkdir()

    daemon = runner.start_daemon({"MNGR_CONVERT_LOCK_TIMEOUT": "0"})
    try:
        assert wait_for_a_pass_after_the_first(runner.offset_dir / ".daemon_pass_stamp", timeout=30.0), (
            "the daemon never retried the emit the lock deferred"
        )
        assert runner.get_output_uuids() == []
        runner.lock_dir.rmdir()
        assert poll_until(lambda: runner.get_output_uuids() == waiting, timeout=30.0, poll_interval=0.05), (
            f"the daemon never retried the emit the lock deferred: {runner.get_output_uuids()}"
        )
    finally:
        runner.stop_daemon(daemon)


# Claude fires no hook when a turn is interrupted in the terminal (Esc), so the
# `active` marker created at prompt submit is stranded. The streamer heals it
# when the current session's last record is an interrupt sentinel that postdates
# the marker. These tests require jq (like the hooks the heal mirrors).

_REQUIRES_JQ = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required by stream_transcript.sh")


def _assert_single_pass_leaves_marker(runner: ScriptRunner, marker: Path) -> None:
    """Run one pass and check the heal was skipped: the marker stays and no activity event is emitted."""
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert marker.exists()
    assert runner.get_activity_event_lines() == []
    assert read_turn_end_in(runner.agent_state_dir) is None


@_REQUIRES_JQ
@pytest.mark.parametrize(
    "sentinel_text", ["[Request interrupted by user]", "[Request interrupted by user for tool use]"]
)
@pytest.mark.parametrize("is_string_content", [False, True])
def test_single_pass_heals_marker_stranded_by_trailing_interrupt_sentinel(
    tmp_path: Path,
    stub_mngr_log_sh: str,
    mngr_transcript_lib_sh: str,
    sentinel_text: str,
    is_string_content: bool,
) -> None:
    """Both sentinel shapes, in both content forms, clear the stranded markers and emit one activity event."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    content: Any = sentinel_text if is_string_content else [{"type": "text", "text": sentinel_text}]
    runner.add_session("sess-cur", [_make_jsonl_line(), _make_user_record_line(content, now)])
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(now - 300.0)
    permissions_marker = runner.agent_state_dir / "permissions_waiting"
    permissions_marker.touch()

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert not marker.exists()
    assert not permissions_marker.exists()
    # Like every other idle path, so idle-time consumers (auto-compaction) see the agent idle.
    assert (runner.agent_state_dir / "idle_since").read_text().strip().endswith("Z")
    event_lines = runner.get_activity_event_lines()
    assert len(event_lines) == 1
    event = json.loads(event_lines[0])
    assert event["type"] == "activity"
    assert event["reason"] == "interrupt_heal"
    # The sentinel line itself still streams into the output like any other line.
    assert len(runner.get_output_lines()) == 2
    turn_end = read_turn_end_in(runner.agent_state_dir)
    assert turn_end is not None
    assert (turn_end.kind, turn_end.native_type) == (TurnEndKind.INTERRUPTED, "")


@_REQUIRES_JQ
def test_single_pass_heals_a_stranded_marker_without_the_background_task_library(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """An agent provisioned before the library existed still heals, and records no turn end."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    runner.background_task_lib_path.unlink()
    now = time.time()
    runner.add_session("sess-cur", [_make_interrupt_sentinel_line(now)])
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(now - 300.0)

    result = runner.run_single_pass()

    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not marker.exists()
    assert len(runner.get_activity_event_lines()) == 1
    assert read_turn_end_in(runner.agent_state_dir) is None


@_REQUIRES_JQ
def test_single_pass_keeps_marker_touched_after_the_interrupt(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A marker at/after the sentinel belongs to a newer turn (an immediate resubmit): keep it."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    sentinel = _make_interrupt_sentinel_line(now - 30.0)
    runner.add_session("sess-cur", [sentinel])
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(now)

    _assert_single_pass_leaves_marker(runner, marker)


@_REQUIRES_JQ
def test_single_pass_ignores_tool_result_quoting_the_sentinel(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A trailing tool_result that merely quotes the sentinel (e.g. an agent grepping its own session) never heals."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    quoting_tool_result = _make_user_record_line(
        [{"type": "tool_result", "tool_use_id": "tool-1", "content": "[Request interrupted by user]"}], now
    )
    runner.add_session("sess-cur", [quoting_tool_result])
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(now - 300.0)

    _assert_single_pass_leaves_marker(runner, marker)


@_REQUIRES_JQ
def test_single_pass_heal_without_marker_emits_nothing(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A trailing sentinel with no marker (the turn already settled) heals nothing and emits no event."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    sentinel = _make_interrupt_sentinel_line(time.time())
    runner.add_session("sess-cur", [sentinel])
    runner.set_current_session("sess-cur")

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert not (runner.agent_state_dir / "active").exists()
    assert runner.get_activity_event_lines() == []


@_REQUIRES_JQ
def test_single_pass_ignores_sentinel_in_non_current_session(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """Only the CURRENT session's tail heals: an old session's interrupt is history."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    old_sentinel = _make_interrupt_sentinel_line(now)
    runner.add_session("sess-old", [old_sentinel])
    runner.add_session("sess-new", [_make_jsonl_line()])
    runner.set_current_session("sess-new")
    marker = runner.create_active_marker(now - 300.0)

    _assert_single_pass_leaves_marker(runner, marker)


@_REQUIRES_JQ
def test_single_pass_survives_an_empty_session_id_marker(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """An empty claude_session_id names no session to heal from, and must not take the streamer down."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    sentinel = _make_interrupt_sentinel_line(now)
    runner.add_session("sess-cur", [sentinel])
    runner.set_current_session("")
    marker = runner.create_active_marker(now - 300.0)

    _assert_single_pass_leaves_marker(runner, marker)


@_REQUIRES_JQ
def test_single_pass_ignores_sentinel_without_timestamp(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A sentinel record with no parseable timestamp is skipped: the heal acts only on positive evidence."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    sentinel = _make_interrupt_sentinel_line(None)
    runner.add_session("sess-cur", [sentinel])
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(time.time() - 300.0)

    _assert_single_pass_leaves_marker(runner, marker)


@_REQUIRES_JQ
@pytest.mark.parametrize("is_prompt_ahead_of_sentinel", [False, True])
def test_single_pass_keeps_marker_while_an_interrupt_flushes_a_queued_prompt(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str, is_prompt_ahead_of_sentinel: bool
) -> None:
    """An interrupt with a prompt queued dequeues it around the sentinel and starts its turn with no hook.

    The marker dates from the enqueue (UserPromptSubmit fires then), so only the dequeue after the
    interrupted turn's last reply tells this from a plain interrupt. Claude writes the flushed prompt on
    either side of the sentinel; both orders were seen live.
    """
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    flushed_prompt = _make_user_record_line("Queued follow-up: run sleep 21", now - 0.03)
    tool_result = _make_user_record_line(
        [{"type": "tool_result", "tool_use_id": "tool-1", "content": ""}], now - 0.004
    )
    sentinel = _make_interrupt_sentinel_line(now, "[Request interrupted by user for tool use]")
    interrupted_turn = [
        _make_user_record_line("Run sleep 44 in the foreground", now - 10.5),
        _make_assistant_record_line(now - 10.0),
        _make_queue_operation_line("enqueue", now - 5.6),
        _make_queue_operation_line("dequeue", now - 0.07),
    ]
    tail = [flushed_prompt, tool_result, sentinel] if is_prompt_ahead_of_sentinel else [tool_result, sentinel]
    runner.add_session("sess-cur", interrupted_turn + tail)
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(now - 5.5)

    _assert_single_pass_leaves_marker(runner, marker)


@_REQUIRES_JQ
def test_single_pass_heals_an_interrupted_turn_that_a_dequeued_prompt_started(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A turn started from the queue (a background task's notification) and then interrupted still heals."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    runner.add_session(
        "sess-cur",
        [
            _make_queue_operation_line("enqueue", now - 5.1),
            _make_queue_operation_line("dequeue", now - 5.07),
            _make_user_record_line("<task-notification>Background command completed</task-notification>", now - 5.05),
            _make_assistant_record_line(now - 2.9),
            _make_user_record_line([{"type": "tool_result", "tool_use_id": "tool-1", "content": "rejected"}], now),
            _make_interrupt_sentinel_line(now, "[Request interrupted by user for tool use]"),
        ],
    )
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(now - 4.9)

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert not marker.exists()
    assert len(runner.get_activity_event_lines()) == 1


@_REQUIRES_JQ
@pytest.mark.parametrize(
    ("reply_age_seconds", "summary_ages_seconds"),
    [
        pytest.param(29.0, (25.0,), id="plain"),
        pytest.param(25.0, (25.0,), id="reply_and_summary_share_a_timestamp"),
        pytest.param(29.0, (25.0, 24.0), id="summary_not_after_a_reply"),
    ],
)
def test_single_pass_heals_a_turn_the_queue_started_when_interrupted_before_its_first_reply(
    tmp_path: Path,
    stub_mngr_log_sh: str,
    mngr_transcript_lib_sh: str,
    reply_age_seconds: float,
    summary_ages_seconds: tuple[float, ...],
) -> None:
    """A turn the queue started on an idle agent (a background task's notice) heals when interrupted before it replies."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    runner.add_session(
        "sess-cur",
        [
            _make_user_record_line("Start sleep 20 in the background", now - 30.0),
            _make_assistant_record_line(now - reply_age_seconds),
            *(_make_stop_hook_summary_line(now - age) for age in summary_ages_seconds),
            _make_queue_operation_line("enqueue", now - 5.1),
            _make_queue_operation_line("dequeue", now - 5.09),
            _make_user_record_line("<task-notification>Background command completed</task-notification>", now - 5.08),
            _make_interrupt_sentinel_line(now),
        ],
    )
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(now - 5.1)

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert not marker.exists()
    assert len(runner.get_activity_event_lines()) == 1


@_REQUIRES_JQ
@pytest.mark.parametrize(
    ("notice_age_seconds", "summary_age_seconds"),
    [
        pytest.param(5.09, 25.0, id="dequeue_ties_the_notice"),
        pytest.param(5.08, -1.0, id="turn_end_stamped_after_the_sentinel"),
    ],
)
def test_single_pass_keeps_marker_when_the_stamps_do_not_show_the_queue_started_the_turn(
    tmp_path: Path,
    stub_mngr_log_sh: str,
    mngr_transcript_lib_sh: str,
    notice_age_seconds: float,
    summary_age_seconds: float,
) -> None:
    """The heal needs a record since the turn end, every one stamped after the dequeue, to read the turn as queued."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    runner.add_session(
        "sess-cur",
        [
            _make_user_record_line("Start sleep 20 in the background", now - 30.0),
            _make_assistant_record_line(now - 29.0),
            _make_stop_hook_summary_line(now - summary_age_seconds),
            _make_queue_operation_line("enqueue", now - 5.1),
            _make_queue_operation_line("dequeue", now - 5.09),
            _make_user_record_line(
                "<task-notification>Background command completed</task-notification>", now - notice_age_seconds
            ),
            _make_interrupt_sentinel_line(now),
        ],
    )
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(now - 5.1)

    _assert_single_pass_leaves_marker(runner, marker)


@_REQUIRES_JQ
def test_single_pass_keeps_marker_while_an_interrupt_flushes_a_prompt_queued_during_a_queued_turn(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """The interrupt flushes a prompt queued during a turn the queue started; claude can stamp that dequeue late."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    runner.add_session(
        "sess-cur",
        [
            _make_assistant_record_line(now - 48.0),
            _make_stop_hook_summary_line(now - 47.0),
            _make_queue_operation_line("enqueue", now - 12.2),
            _make_queue_operation_line("dequeue", now - 12.19),
            _make_user_record_line("<task-notification>Background agent completed</task-notification>", now - 12.18),
            _make_queue_operation_line("enqueue", now - 3.2),
            _make_queue_operation_line("dequeue", now + 0.014),
            _make_assistant_record_line(now - 8.6),
            _make_interrupt_sentinel_line(now),
        ],
    )
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(now - 3.2)

    _assert_single_pass_leaves_marker(runner, marker)


@_REQUIRES_JQ
@pytest.mark.parametrize(
    "continuation_text", ["Stop hook feedback:\n[reviewer]: open a PR", "Goal check-in: the goal is not met yet"]
)
def test_single_pass_keeps_marker_while_an_interrupt_flushes_a_prompt_queued_during_a_stop_hook_continuation(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str, continuation_text: str
) -> None:
    """A stop hook that sends claude back to work writes a summary mid-turn, so that summary does not end the turn."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    continuation_record = json.loads(_make_user_record_line(continuation_text, now - 4.0))
    continuation_record["isMeta"] = True
    runner.add_session(
        "sess-cur",
        [
            _make_user_record_line("Do the task", now - 12.0),
            _make_assistant_record_line(now - 10.0),
            json.dumps(continuation_record),
            _make_stop_hook_summary_line(now - 4.0),
            _make_queue_operation_line("enqueue", now - 3.0),
            _make_queue_operation_line("dequeue", now - 0.05),
            _make_interrupt_sentinel_line(now),
        ],
    )
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(now - 3.0)

    _assert_single_pass_leaves_marker(runner, marker)


@_REQUIRES_JQ
def test_single_pass_keeps_marker_while_a_second_interrupt_flushes_before_the_first_flushed_turn_replies(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """An interrupt that flushed a queued prompt does not end the turn, so a second flush right after it is kept."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    runner.add_session(
        "sess-cur",
        [
            _make_assistant_record_line(now - 21.0),
            _make_stop_hook_summary_line(now - 20.0),
            _make_user_record_line("Run sleep 60 in the foreground", now - 8.0),
            _make_assistant_record_line(now - 7.0),
            _make_queue_operation_line("enqueue", now - 5.0),
            _make_queue_operation_line("dequeue", now - 3.0),
            _make_user_record_line("First follow-up", now - 2.99),
            _make_user_record_line([{"type": "tool_result", "tool_use_id": "tool-1", "content": ""}], now - 2.96),
            _make_interrupt_sentinel_line(now - 2.959, "[Request interrupted by user for tool use]"),
            _make_queue_operation_line("enqueue", now - 2.5),
            _make_queue_operation_line("dequeue", now - 0.01),
            _make_interrupt_sentinel_line(now),
        ],
    )
    runner.set_current_session("sess-cur")
    marker = runner.create_active_marker(now - 2.5)

    _assert_single_pass_leaves_marker(runner, marker)


@_REQUIRES_JQ
def test_single_pass_marks_the_agent_active_again_when_a_stop_hook_blocked_after_it_was_marked_idle(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """The Stop hook did not wait for a hook that went on to block the turn end, and no hook fires as claude resumes."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    session_file = runner.add_session("sess-cur", [_make_assistant_record_line(now - 5.0)])
    runner.set_current_session("sess-cur")
    runner.mark_idle_as_the_stop_hook_does(TurnEndKind.COMPLETED, blocks_seen=0, session_id="sess-cur")
    _append_lines(session_file, [_make_stop_hook_block_feedback_line(now), _make_assistant_record_line(now + 1.0)])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert (runner.agent_state_dir / "active").exists()
    assert read_turn_end_in(runner.agent_state_dir) is None
    # Like a turn's start, so idle-time consumers (auto-compaction) do not take the agent for idle.
    assert not (runner.agent_state_dir / "idle_since").exists()
    assert [json.loads(line)["reason"] for line in runner.get_activity_event_lines()] == ["stop_hook_block_heal"]

    # The restored marker is cleared by whatever ends the continuation, and this block does not restore it again.
    (runner.agent_state_dir / "active").unlink()
    assert runner.run_single_pass().returncode == 0
    assert not (runner.agent_state_dir / "active").exists()


@_REQUIRES_JQ
@pytest.mark.parametrize(
    ("turn_end_kind", "blocks_seen", "counted_session_id", "later_record"),
    [
        pytest.param(TurnEndKind.COMPLETED, 1, "sess-cur", "block", id="a_block_the_stop_hook_had_seen"),
        pytest.param(TurnEndKind.INTERRUPTED, 0, "sess-cur", "block", id="a_turn_an_interrupt_ended_since"),
        pytest.param(TurnEndKind.FAILED, 0, "sess-cur", "block", id="a_turn_that_failed"),
        pytest.param(None, 0, "sess-cur", "block", id="a_prompt_submitted_since"),
        pytest.param(TurnEndKind.COMPLETED, 0, "sess-earlier", "block", id="a_count_from_another_session"),
        pytest.param(TurnEndKind.COMPLETED, 0, "sess-cur", "quoted", id="a_tool_result_that_quotes_the_feedback"),
    ],
)
def test_single_pass_leaves_the_agent_idle_without_a_stop_hook_block_the_stop_hook_had_not_seen(
    tmp_path: Path,
    stub_mngr_log_sh: str,
    mngr_transcript_lib_sh: str,
    turn_end_kind: TurnEndKind | None,
    blocks_seen: int,
    counted_session_id: str,
    later_record: str,
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    now = time.time()
    session_file = runner.add_session("sess-cur", [_make_assistant_record_line(now - 5.0)])
    runner.set_current_session("sess-cur")
    runner.mark_idle_as_the_stop_hook_does(turn_end_kind, blocks_seen=blocks_seen, session_id=counted_session_id)
    later_line = (
        _make_stop_hook_block_feedback_line(now)
        if later_record == "block"
        else _make_user_record_line(
            [{"type": "tool_result", "tool_use_id": "tool-1", "content": "Stop hook feedback:\n[check.sh]: quoted"}],
            now,
        )
    )
    _append_lines(session_file, [later_line])

    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"

    assert not (runner.agent_state_dir / "active").exists()
    assert (runner.agent_state_dir / "idle_since").exists()
    assert runner.get_activity_event_lines() == []
    turn_end = read_turn_end_in(runner.agent_state_dir)
    assert (turn_end.kind if turn_end is not None else None) == turn_end_kind


# The agent's session_title is the title claude shows for its current session: the latest custom title, else the latest
# title claude generated.


def _run_passing_single_pass(runner: ScriptRunner) -> None:
    result = runner.run_single_pass()
    assert result.returncode == 0, f"stderr: {result.stderr}"


@_REQUIRES_JQ
def test_a_custom_title_stays_the_session_title_while_later_passes_stream_generated_titles(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    session_file = runner.add_session(
        "sess-cur", [_make_jsonl_line(), _make_ai_title_line("Generated title", "sess-cur")]
    )
    runner.set_current_session("sess-cur")
    _run_passing_single_pass(runner)
    assert runner.read_session_title() == "Generated title"

    _append_lines(session_file, [_make_custom_title_line("Name from rename", "sess-cur")])
    _run_passing_single_pass(runner)
    assert runner.read_session_title() == "Name from rename"

    _append_lines(session_file, [_make_ai_title_line("Newer generated title", "sess-cur"), _make_jsonl_line()])
    _run_passing_single_pass(runner)
    assert runner.read_session_title() == "Name from rename"

    _append_lines(session_file, [_make_custom_title_line("Second name", "sess-cur")])
    _run_passing_single_pass(runner)
    assert runner.read_session_title() == "Second name"


@_REQUIRES_JQ
def test_a_custom_title_emptied_hands_the_session_title_back_to_the_generated_title(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    session_file = runner.add_session(
        "sess-cur",
        [_make_ai_title_line("Generated title", "sess-cur"), _make_custom_title_line("Name from rename", "sess-cur")],
    )
    runner.set_current_session("sess-cur")
    _run_passing_single_pass(runner)
    assert runner.read_session_title() == "Name from rename"

    _append_lines(session_file, [_make_custom_title_line("", "sess-cur")])
    _run_passing_single_pass(runner)
    assert runner.read_session_title() == "Generated title"


@_REQUIRES_JQ
def test_the_latest_generated_title_is_the_session_title_of_a_session_without_a_custom_title(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    runner.add_session(
        "sess-cur",
        [
            _make_ai_title_line("First generated title", "sess-cur"),
            _make_jsonl_line(),
            _make_ai_title_line("Latest generated title", "sess-cur"),
            _make_jsonl_line(),
        ],
    )
    runner.set_current_session("sess-cur")

    _run_passing_single_pass(runner)

    assert runner.read_session_title() == "Latest generated title"


@_REQUIRES_JQ
def test_titles_of_other_sessions_never_become_the_session_title(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """Neither another session's file nor a record in the current session's file naming another session counts."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    runner.add_session("sess-earlier", [_make_custom_title_line("Earlier session's name", "sess-earlier")])
    session_file = runner.add_session(
        "sess-cur", [_make_custom_title_line("Another session's name", "sess-elsewhere"), _make_jsonl_line()]
    )
    runner.set_current_session("sess-cur")
    _run_passing_single_pass(runner)
    assert runner.read_session_title() is None

    _append_lines(session_file, [_make_ai_title_line("Current session's title", "sess-cur")])
    _run_passing_single_pass(runner)
    assert runner.read_session_title() == "Current session's title"


@_REQUIRES_JQ
def test_returning_to_an_earlier_session_brings_back_its_title_at_its_next_line(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    first_session_file = runner.add_session(
        "sess-first", [_make_custom_title_line("First session's name", "sess-first")]
    )
    runner.set_current_session("sess-first")
    _run_passing_single_pass(runner)
    runner.add_session("sess-second", [_make_ai_title_line("Second session's title", "sess-second")])
    runner.set_current_session("sess-second")
    _run_passing_single_pass(runner)
    assert runner.read_session_title() == "Second session's title"

    runner.set_current_session("sess-first")
    _append_lines(first_session_file, [_make_jsonl_line()])
    _run_passing_single_pass(runner)

    assert runner.read_session_title() == "First session's name"


@_REQUIRES_JQ
def test_titles_a_session_appends_after_it_stopped_being_current_leave_the_session_title_alone(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    first_session_file = runner.add_session("sess-first", [_make_ai_title_line("First session's title", "sess-first")])
    runner.set_current_session("sess-first")
    _run_passing_single_pass(runner)
    runner.add_session("sess-second", [_make_ai_title_line("Second session's title", "sess-second")])
    runner.set_current_session("sess-second")
    _run_passing_single_pass(runner)

    _append_lines(first_session_file, [_make_custom_title_line("First session's late name", "sess-first")])
    _run_passing_single_pass(runner)

    assert runner.read_session_title() == "Second session's title"


@_REQUIRES_JQ
def test_a_new_session_keeps_the_previous_sessions_title_until_it_gets_a_title_of_its_own(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    runner.add_session("sess-first", [_make_ai_title_line("First session's title", "sess-first")])
    runner.set_current_session("sess-first")
    _run_passing_single_pass(runner)
    second_session_file = runner.add_session("sess-second", [_make_jsonl_line()])
    runner.set_current_session("sess-second")
    _run_passing_single_pass(runner)
    assert runner.read_session_title() == "First session's title"

    _append_lines(second_session_file, [_make_ai_title_line("Second session's title", "sess-second")])
    _run_passing_single_pass(runner)

    assert runner.read_session_title() == "Second session's title"


@_REQUIRES_JQ
def test_title_records_streamed_before_are_not_read_again(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    """A title streamed by a streamer that kept no titles only counts once claude appends it again."""
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    session_file = runner.add_session(
        "sess-cur", [_make_jsonl_line(), _make_ai_title_line("Already streamed title", "sess-cur")]
    )
    runner.set_current_session("sess-cur")
    _run_passing_single_pass(runner)
    runner.session_title_file.unlink()
    shutil.rmtree(runner.offset_dir / ".session_titles")

    _append_lines(session_file, [_make_jsonl_line()])
    _run_passing_single_pass(runner)
    assert runner.read_session_title() is None

    _append_lines(session_file, [_make_ai_title_line("Already streamed title", "sess-cur")])
    _run_passing_single_pass(runner)
    assert runner.read_session_title() == "Already streamed title"


@_REQUIRES_JQ
def test_a_title_claude_appends_again_leaves_the_session_title_file_untouched(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    session_file = runner.add_session("sess-cur", [_make_ai_title_line("Stable title", "sess-cur")])
    runner.set_current_session("sess-cur")
    _run_passing_single_pass(runner)
    an_hour_ago = time.time() - 3600
    os.utime(runner.session_title_file, (an_hour_ago, an_hour_ago))
    written = runner.session_title_file.stat()

    _append_lines(session_file, [_make_jsonl_line(), _make_ai_title_line("Stable title", "sess-cur")])
    _run_passing_single_pass(runner)

    rewritten = runner.session_title_file.stat()
    assert (rewritten.st_ino, rewritten.st_mtime_ns) == (written.st_ino, written.st_mtime_ns)
    assert runner.read_session_title() == "Stable title"


@_REQUIRES_JQ
@pytest.mark.parametrize("make_title_line", [_make_custom_title_line, _make_ai_title_line])
def test_a_title_with_quotes_and_non_ascii_text_is_the_session_title_byte_for_byte(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str, make_title_line: Callable[[str, str], str]
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    title = 'Fix the "login" bug\'s edge case \\ ü 登录 — ok'
    runner.add_session("sess-cur", [make_title_line(title, "sess-cur")])
    runner.set_current_session("sess-cur")

    _run_passing_single_pass(runner)

    assert runner.session_title_file.read_bytes() == title.encode("utf-8")
    assert list(runner.session_title_file.parent.iterdir()) == [runner.session_title_file]


@_REQUIRES_JQ
def test_a_session_title_that_cannot_be_written_leaves_a_pass_silent_and_its_streaming_done(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    uuids = [uuid4().hex for _ in range(2)]
    runner.add_session("sess-cur", [_make_jsonl_line(uuids[0]), _make_ai_title_line("Unwritable title", "sess-cur")])
    runner.add_session("sess-other", [_make_jsonl_line(uuids[1])])
    runner.set_current_session("sess-cur")
    runner.session_title_file.parent.write_text("a file where the status dir belongs\n")

    result = runner.run_single_pass()

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert set(runner.get_output_uuids()) == set(uuids)
    assert (runner.get_offset("sess-cur"), runner.get_offset("sess-other")) == (2, 1)


@_REQUIRES_JQ
def test_a_daemon_that_cannot_write_the_session_title_keeps_streaming(
    tmp_path: Path, stub_mngr_log_sh: str, mngr_transcript_lib_sh: str
) -> None:
    runner = ScriptRunner(tmp_path, stub_mngr_log_sh, mngr_transcript_lib_sh)
    first_uuid = uuid4().hex
    session_file = runner.add_session(
        "sess-cur", [_make_ai_title_line("Unwritable title", "sess-cur"), _make_jsonl_line(first_uuid)]
    )
    runner.set_current_session("sess-cur")
    runner.session_title_file.parent.write_text("a file where the status dir belongs\n")

    daemon = runner.start_daemon()
    try:
        assert poll_until(lambda: runner.get_output_uuids() == [first_uuid], timeout=30.0, poll_interval=0.05), (
            f"the daemon never streamed the first batch: {runner.get_output_uuids()}"
        )
        later_uuid = uuid4().hex
        _append_lines(session_file, [_make_custom_title_line("Another unwritable title", "sess-cur")])
        _append_lines(session_file, [_make_jsonl_line(later_uuid)])
        assert poll_until(
            lambda: runner.get_output_uuids() == [first_uuid, later_uuid], timeout=30.0, poll_interval=0.05
        ), f"the daemon stopped streaming after failing to write the session_title: {runner.get_output_uuids()}"
        assert daemon.poll() is None, f"the daemon exited with {daemon.returncode}"
    finally:
        runner.stop_daemon(daemon)
