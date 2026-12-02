"""Tests for the codex stream_transcript.sh raw streamer.

Exercises the streamer's core behaviors by running it with --single-pass in a
controlled filesystem layout. The streamer reads the single active rollout path
from ``$MNGR_AGENT_STATE_DIR/codex_transcript_path`` (the file
record_session_pointers.sh records), tails that rollout JSONL, and appends every new
line verbatim to ``$MNGR_AGENT_STATE_DIR/logs/codex_transcript/events.jsonl``.

Each test stages:
  - A fake $MNGR_AGENT_STATE_DIR with stub mngr_log.sh and the real
    mngr_common_transcript_lib.sh in commands/
  - A rollout-*.jsonl file somewhere under the state dir's tmp tree
  - A codex_transcript_path file pointing at that rollout

The streamer's contract:
  - Read the rollout path from codex_transcript_path (re-read each cycle).
  - Append every new line of that rollout, verbatim, to the output.
  - Persist a per-rollout offset under
    plugin/codex/.transcript_offsets/<sanitized-basename> so the next pass picks
    up only new lines, with a defensive reset if the rollout shrinks.
  - Re-read the persisted offset on every pass and advance it under the shared
    per-agent transcript lock, so the 1s daemon and the turn-end --single-pass
    flush never re-emit lines the other already streamed.
  - Record how the last turn among the streamed lines ended in turn_end, and
    remove it when that turn record opens a turn; a compaction does neither.
  - Replay each task the streamed lines start or end onto the markers: a task
    started since MNGR_CODEX_LAUNCHED_AT writes its turn id into an absent
    `active`, and a task's end removes `active` and `permissions_waiting` when
    `active` names it.
"""

from __future__ import annotations

import importlib.resources
import json
import os
import signal
import subprocess
import time
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr import resources as mngr_resources
from imbue.mngr.hosts.background_tasks import TURN_END_FILE_NAME
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import assert_poll_loop_stays_idle
from imbue.mngr.utils.testing import read_spawned_commands
from imbue.mngr.utils.testing import read_turn_end_in
from imbue.mngr.utils.testing import wait_for_a_pass_after_the_first
from imbue.mngr.utils.testing import write_spawn_logging_path
from imbue.mngr_codex.codex_config import ACTIVE_MARKER_FILENAME
from imbue.mngr_codex.codex_config import PERMISSIONS_WAITING_FILENAME

_SCRIPT_PATH = Path(__file__).parent / "stream_transcript.sh"
# A real rollout captured from the patched codex-cli 0.146.0 build (one full
# exec turn); the streamer copies lines verbatim, so the exactly-once tests
# drive it with the real wire shapes rather than hand-written ones.
_REAL_0146_ROLLOUT = Path(__file__).parent / "test_fixtures" / "codex_0146_rollout_exec_turn.jsonl"
# Real codex-cli 0.163.0 turn records: a completed turn, one interrupted by Esc, one failed on an unoffered model.
_REAL_0163_TURN_ENDS: Final[tuple[str, ...]] = tuple(
    (Path(__file__).parent / "test_fixtures" / "codex_0163_rollout_turn_ends.jsonl").read_text().splitlines()
)
# A real codex-cli 0.163.0 compaction (thread/compact/start): its task_started and task_complete.
_REAL_0163_COMPACTION: Final[tuple[str, ...]] = tuple(
    (Path(__file__).parent / "test_fixtures" / "codex_0163_rollout_compaction.jsonl").read_text().splitlines()
)
_CLOCK_SLACK: Final[timedelta] = timedelta(seconds=5)


def _make_line(type_: str, payload: dict[str, Any], timestamp: str = "2026-06-09T07:00:00.000Z") -> str:
    """Build one codex rollout wire line: {timestamp, type, payload}."""
    return json.dumps({"timestamp": timestamp, "type": type_, "payload": payload})


def _user_line(text: str) -> str:
    return _make_line(
        "response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}
    )


def _assistant_line(text: str) -> str:
    return _make_line(
        "response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
    )


def _state_dir(tmp_path: Path, stub_mngr_log_sh: str) -> Path:
    state_dir = tmp_path / "agent"
    commands = state_dir / "commands"
    commands.mkdir(parents=True)
    (commands / "mngr_log.sh").write_text(stub_mngr_log_sh)
    # The real lock library (not a stub): the exactly-once contract depends on
    # its mkdir-lock semantics, mirroring the production commands/ layout.
    (commands / "mngr_common_transcript_lib.sh").write_text(
        importlib.resources.files(mngr_resources).joinpath("mngr_common_transcript_lib.sh").read_text()
    )
    (commands / "mngr_background_task_lib.sh").write_text(
        importlib.resources.files(mngr_resources).joinpath("mngr_background_task_lib.sh").read_text()
    )
    return state_dir


def _lock_dir(state_dir: Path) -> Path:
    """The per-agent transcript lock dir, as laid out by mngr_common_transcript_lib.sh."""
    return state_dir / ".common_transcript_convert.lock"


def _write_rollout(tmp_path: Path, name: str, lines: list[str]) -> Path:
    rollout_dir = tmp_path / "rollouts"
    rollout_dir.mkdir(exist_ok=True)
    path = rollout_dir / name
    path.write_text("\n".join(lines) + ("\n" if lines else ""))
    return path


def _set_transcript_path(state_dir: Path, rollout_path: Path) -> None:
    (state_dir / "codex_transcript_path").write_text(str(rollout_path))


def _output_file(state_dir: Path) -> Path:
    return state_dir / "logs" / "codex_transcript" / "events.jsonl"


def _offset_dir(state_dir: Path) -> Path:
    return state_dir / "plugin" / "codex" / ".transcript_offsets"


def _run_streamer(state_dir: Path, launched_at: int | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "MNGR_AGENT_STATE_DIR": str(state_dir)}
    env.pop("MNGR_CODEX_LAUNCHED_AT", None)
    if launched_at is not None:
        env["MNGR_CODEX_LAUNCHED_AT"] = str(launched_at)
    result = subprocess.run(
        ["bash", str(_SCRIPT_PATH), "--single-pass"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Traceback" not in result.stderr, result.stderr
    return result


def _read_raw_events(state_dir: Path) -> list[dict[str, Any]]:
    output = _output_file(state_dir)
    if not output.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in output.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        events.append(json.loads(line))
    return events


def test_streamer_with_no_transcript_path_produces_empty_output(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """No recorded rollout path -> nothing to stream."""
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    _run_streamer(state_dir)
    assert _read_raw_events(state_dir) == []


def test_streamer_copies_rollout_lines_verbatim(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Each rollout line is appended verbatim (no reschematising)."""
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", [_user_line("hi"), _assistant_line("hello")])
    _set_transcript_path(state_dir, rollout)

    _run_streamer(state_dir)

    events = _read_raw_events(state_dir)
    assert len(events) == 2
    assert events[0]["payload"]["role"] == "user"
    assert events[1]["payload"]["content"][0]["text"] == "hello"
    # Verbatim: the raw output bytes equal the rollout's lines.
    assert _output_file(state_dir).read_text() == rollout.read_text()


def test_streamer_persists_offset_so_second_pass_emits_only_new_lines(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Per-rollout offsets are saved; lines appearing later are picked up incrementally."""
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", [_user_line("first")])
    _set_transcript_path(state_dir, rollout)
    _run_streamer(state_dir)
    assert len(_read_raw_events(state_dir)) == 1

    with rollout.open("a") as f:
        f.write(_assistant_line("second") + "\n")
    _run_streamer(state_dir)

    final = _read_raw_events(state_dir)
    assert len(final) == 2
    assert final[1]["payload"]["role"] == "assistant"

    offset_file = _offset_dir(state_dir) / "rollout-a.jsonl"
    assert offset_file.exists()
    assert offset_file.read_text().strip() == "2"


def test_streamer_follows_a_changed_transcript_path(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """On resume codex opens a fresh rollout; re-reading the path file each cycle
    means the streamer follows the new rollout."""
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout_a = _write_rollout(tmp_path, "rollout-a.jsonl", [_user_line("from A")])
    _set_transcript_path(state_dir, rollout_a)
    _run_streamer(state_dir)
    assert len(_read_raw_events(state_dir)) == 1

    rollout_b = _write_rollout(tmp_path, "rollout-b.jsonl", [_user_line("from B")])
    _set_transcript_path(state_dir, rollout_b)
    _run_streamer(state_dir)

    events = _read_raw_events(state_dir)
    assert [e["payload"]["content"][0]["text"] for e in events] == ["from A", "from B"]
    # Each rollout has its own offset key.
    assert (_offset_dir(state_dir) / "rollout-a.jsonl").read_text().strip() == "1"
    assert (_offset_dir(state_dir) / "rollout-b.jsonl").read_text().strip() == "1"


def test_streamer_resets_offset_when_rollout_shrinks(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Defensive: if codex replaces the rollout with a shorter file, reset to 0."""
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", [_user_line("first"), _assistant_line("response")])
    _set_transcript_path(state_dir, rollout)
    _run_streamer(state_dir)
    assert (_offset_dir(state_dir) / "rollout-a.jsonl").read_text().strip() == "2"

    # Replace with a shorter file (same path) -- the offset must reset and re-emit.
    rollout.write_text(_user_line("restart") + "\n")
    _run_streamer(state_dir)
    assert (_offset_dir(state_dir) / "rollout-a.jsonl").read_text().strip() == "1"


def test_streamer_handles_missing_rollout_file_gracefully(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """A recorded rollout path without an on-disk file yet is tolerated."""
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    (state_dir / "codex_transcript_path").write_text(str(tmp_path / "rollouts" / "not-there.jsonl"))
    _run_streamer(state_dir)
    assert _read_raw_events(state_dir) == []


def test_streamer_appends_lines_with_spaces_in_rollout_path(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """A rollout path containing spaces is read and tailed correctly."""
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    spaced_dir = tmp_path / "My Rollouts"
    spaced_dir.mkdir()
    rollout = spaced_dir / "rollout a.jsonl"
    rollout.write_text(_user_line("spaced") + "\n")
    _set_transcript_path(state_dir, rollout)

    _run_streamer(state_dir)

    events = _read_raw_events(state_dir)
    assert len(events) == 1
    assert events[0]["payload"]["content"][0]["text"] == "spaced"


def _start_daemon(state_dir: Path, **extra_env: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["bash", str(_SCRIPT_PATH)],
        env={**os.environ, "MNGR_AGENT_STATE_DIR": str(state_dir), **extra_env},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _stop_daemon(daemon: subprocess.Popen[bytes]) -> None:
    daemon.kill()
    daemon.wait(timeout=10)


def _wait_for_output_lines(state_dir: Path, expected_count: int, daemon: subprocess.Popen[bytes]) -> None:
    """Block until the raw output has at least expected_count lines (30s cap)."""

    def _has_expected_lines() -> bool:
        if daemon.poll() is not None:
            pytest.fail(f"streamer daemon exited unexpectedly with code {daemon.returncode}")
        output = _output_file(state_dir)
        return output.exists() and len(output.read_text().splitlines()) >= expected_count

    if not poll_until(_has_expected_lines, timeout=30.0, poll_interval=0.05):
        pytest.fail(f"raw output never reached {expected_count} lines")


def _suspend_daemon_outside_lock(daemon: subprocess.Popen[bytes], state_dir: Path) -> None:
    """SIGSTOP the daemon, retrying if it was caught holding the transcript lock.

    Stopping it mid-critical-section would leave the lock dir behind and stall
    the interleaved --single-pass on lock acquisition instead of exercising the
    offset re-read; the critical section is a few milliseconds per cycle, so a
    retry almost always lands in the daemon's wait between cycles.
    """

    def _stopped_outside_lock() -> bool:
        daemon.send_signal(signal.SIGSTOP)
        if not _lock_dir(state_dir).exists():
            return True
        daemon.send_signal(signal.SIGCONT)
        return False

    if not poll_until(_stopped_outside_lock, timeout=30.0, poll_interval=0.05):
        pytest.fail("daemon could not be suspended outside the lock's critical section")


def test_daemon_and_turn_end_single_pass_emit_each_line_exactly_once(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """Interleaving the poll daemon with a turn-end --single-pass over one
    rollout yields every rollout line exactly once, in order (invariant U5).

    Regression test for the bidirectional duplicate-emit race: the daemon used
    to cache per-rollout offsets in memory (persisted offsets were read only on
    first pickup), so after a turn-end --single-pass advanced the persisted
    offset, the daemon's next cycle re-emitted from its stale cache every line
    the single-pass had already streamed. Every pass now re-reads the persisted
    offset under the shared lock. Driven with a real codex 0.146 rollout:
    daemon streams the turn prefix, is suspended (SIGSTOP) mid-run, a
    single-pass streams the mid-turn lines, then the resumed daemon streams the
    final line.
    """
    fixture_lines = _REAL_0146_ROLLOUT.read_text().splitlines()
    assert len(fixture_lines) >= 12, "the captured rollout fixture is expected to hold one full exec turn"

    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-real.jsonl", fixture_lines[:10])
    _set_transcript_path(state_dir, rollout)

    daemon = _start_daemon(state_dir)
    try:
        _wait_for_output_lines(state_dir, 10, daemon)
        _suspend_daemon_outside_lock(daemon, state_dir)

        # Turn-end leg: more rollout lines land while the daemon still holds its
        # (stale) in-process picture, and the --single-pass flush streams them.
        with rollout.open("a") as f:
            f.write("\n".join(fixture_lines[10:-1]) + "\n")
        _run_streamer(state_dir)
        assert _output_file(state_dir).read_text().splitlines() == fixture_lines[:-1]

        # Daemon leg: the resumed daemon must pick up only the final appended
        # line -- re-reading the offset the single-pass persisted -- not re-emit
        # everything past its stale cache.
        daemon.send_signal(signal.SIGCONT)
        with rollout.open("a") as f:
            f.write(fixture_lines[-1] + "\n")
        # A buggy re-emit arrives as one append that overshoots this count, so
        # the exact-equality assertion below catches it as soon as this returns.
        _wait_for_output_lines(state_dir, len(fixture_lines), daemon)
    finally:
        daemon.send_signal(signal.SIGCONT)
        _stop_daemon(daemon)

    assert _output_file(state_dir).read_text().splitlines() == fixture_lines


def test_single_pass_defers_emit_while_transcript_lock_is_held(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    """While another pass holds the shared transcript lock, a pass emits
    nothing and leaves the offset untouched; once the lock is free the deferred
    lines are emitted normally."""
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", [_user_line("hi")])
    _set_transcript_path(state_dir, rollout)

    _lock_dir(state_dir).mkdir()
    subprocess.run(
        ["bash", str(_SCRIPT_PATH), "--single-pass"],
        env={**os.environ, "MNGR_AGENT_STATE_DIR": str(state_dir), "MNGR_CONVERT_LOCK_TIMEOUT": "0"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert _read_raw_events(state_dir) == []
    assert not (_offset_dir(state_dir) / "rollout-a.jsonl").exists()

    _lock_dir(state_dir).rmdir()
    _run_streamer(state_dir)
    assert len(_read_raw_events(state_dir)) == 1


def _turn_end_word(state_dir: Path) -> str:
    turn_end = read_turn_end_in(state_dir)
    return "-" if turn_end is None else f"{turn_end.kind.value}/{turn_end.native_type}"


def _turn_end_word_after_one_pass(tmp_path: Path, stub_mngr_log_sh: str, lines: Sequence[str]) -> str:
    """The turn end one pass records after streaming ``lines`` as a fresh rollout."""
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    _set_transcript_path(state_dir, _write_rollout(tmp_path, "rollout-a.jsonl", list(lines)))
    _run_streamer(state_dir)
    return _turn_end_word(state_dir)


def _codex_line(record: dict[str, Any]) -> str:
    """A rollout line as codex writes it, as compact JSON."""
    return json.dumps(record, separators=(",", ":"))


def _real_record(index: int, **payload_changes: Any) -> dict[str, Any]:
    record = json.loads(_REAL_0163_TURN_ENDS[index])
    payload = {**record["payload"], **payload_changes}
    return {**record, "payload": {key: value for key, value in payload.items() if value is not None}}


def test_each_streamed_turn_record_sets_or_removes_the_turn_end(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", [])
    _set_transcript_path(state_dir, rollout)
    started_at = datetime.now(timezone.utc)

    observed: list[str] = []
    for line in _REAL_0163_TURN_ENDS:
        with rollout.open("a") as f:
            f.write(line + "\n")
        _run_streamer(state_dir)
        observed.append(_turn_end_word(state_dir))

    assert observed == ["-", "COMPLETED/", "-", "INTERRUPTED/interrupted", "-", "FAILED/other"]
    turn_end = read_turn_end_in(state_dir)
    assert turn_end is not None and abs(turn_end.ended_at - started_at) <= _CLOCK_SLACK
    assert _output_file(state_dir).read_text() == rollout.read_text()


@pytest.mark.parametrize(
    ("streamed_line_count", "expected"),
    [
        pytest.param(2, "COMPLETED/", id="completed"),
        pytest.param(3, "-", id="a_later_turn_opened"),
        pytest.param(6, "FAILED/other", id="failed_last"),
    ],
)
def test_one_pass_records_how_the_last_turn_it_streams_ended(
    streamed_line_count: int, expected: str, tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    lines = _REAL_0163_TURN_ENDS[:streamed_line_count]
    assert _turn_end_word_after_one_pass(tmp_path, stub_mngr_log_sh, lines) == expected


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        pytest.param(
            _real_record(
                5, error={"message": "502", "codex_error_info": {"http_connection_failed": {"http_status_code": 502}}}
            ),
            "FAILED/http_connection_failed",
            id="failed_with_an_error_that_carries_fields",
        ),
        pytest.param(
            _real_record(5, error={"message": "no info", "codex_error_info": None}),
            "FAILED/",
            id="failed_without_an_error_name",
        ),
        pytest.param(
            _real_record(3, error={"message": "denied", "codex_error_info": "too_many_denials"}),
            "INTERRUPTED/too_many_denials",
            id="interrupted_with_an_error",
        ),
        pytest.param(
            _real_record(3, reason="budget_limited"), "INTERRUPTED/budget_limited", id="interrupted_by_a_limit"
        ),
        pytest.param(
            _real_record(1, last_agent_message=_REAL_0163_TURN_ENDS[5]),
            "COMPLETED/",
            id="completed_reply_quoting_a_failed_record",
        ),
        pytest.param(json.loads(_user_line(_REAL_0163_TURN_ENDS[5])), "-", id="user_message_quoting_a_failed_record"),
    ],
)
def test_a_turn_record_is_read_by_its_own_fields_only(
    record: dict[str, Any], expected: str, tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    assert _turn_end_word_after_one_pass(tmp_path, stub_mngr_log_sh, [_codex_line(record)]) == expected


def test_lines_without_a_turn_record_leave_the_turn_end_alone(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", list(_REAL_0163_TURN_ENDS[2:4]))
    _set_transcript_path(state_dir, rollout)
    _run_streamer(state_dir)
    recorded = (state_dir / TURN_END_FILE_NAME).read_text()
    assert " kind:INTERRUPTED " in recorded

    with rollout.open("a") as f:
        f.write(_user_line("next") + "\n" + _assistant_line("still idle") + "\n")
    _run_streamer(state_dir)

    assert (state_dir / TURN_END_FILE_NAME).read_text() == recorded


@pytest.mark.parametrize(
    "compaction_passes",
    [
        pytest.param([_REAL_0163_COMPACTION[:1], _REAL_0163_COMPACTION[1:]], id="start_and_end_in_separate_passes"),
        pytest.param([_REAL_0163_COMPACTION], id="start_and_end_in_one_pass"),
    ],
)
def test_a_compaction_leaves_the_last_turns_end(
    compaction_passes: list[tuple[str, ...]], tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", list(_REAL_0163_TURN_ENDS[4:6]))
    _set_transcript_path(state_dir, rollout)
    _run_streamer(state_dir)
    recorded = (state_dir / TURN_END_FILE_NAME).read_text()
    assert " kind:FAILED " in recorded

    for lines in compaction_passes:
        with rollout.open("a") as f:
            f.write("".join(line + "\n" for line in lines))
        _run_streamer(state_dir)
        assert (state_dir / TURN_END_FILE_NAME).read_text() == recorded

    with rollout.open("a") as f:
        f.write(_REAL_0163_TURN_ENDS[0] + "\n" + _REAL_0163_TURN_ENDS[1] + "\n")
    _run_streamer(state_dir)
    assert _turn_end_word(state_dir) == "COMPLETED/"


@pytest.mark.parametrize(
    "compaction_lines",
    [
        pytest.param(_REAL_0163_COMPACTION[:1], id="compaction_started"),
        pytest.param(_REAL_0163_COMPACTION, id="compaction_ended"),
    ],
)
def test_a_compaction_streamed_with_a_turns_end_keeps_that_end(
    compaction_lines: tuple[str, ...], tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    lines = [*_REAL_0163_TURN_ENDS[:2], *compaction_lines]
    assert _turn_end_word_after_one_pass(tmp_path, stub_mngr_log_sh, lines) == "COMPLETED/"


@pytest.mark.parametrize(
    "rollout_lines",
    [
        pytest.param(tuple(_REAL_0146_ROLLOUT.read_text().splitlines()), id="codex_0146"),
        # codex 0.156 to 0.161 write a root_turn_id on every task_started and no turn_attribution.
        pytest.param(
            (_codex_line(_real_record(0, turn_attribution=None)), _REAL_0163_TURN_ENDS[1]), id="codex_0156_to_0161"
        ),
    ],
)
def test_a_turn_from_a_codex_without_turn_attribution_still_records_its_end(
    rollout_lines: tuple[str, ...], tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    assert _turn_end_word_after_one_pass(tmp_path, stub_mngr_log_sh, rollout_lines) == "COMPLETED/"


def test_the_streamer_records_no_turn_end_without_the_background_task_library(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    (state_dir / "commands" / "mngr_background_task_lib.sh").unlink()
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", list(_REAL_0163_TURN_ENDS[:2]))
    _set_transcript_path(state_dir, rollout)

    result = _run_streamer(state_dir)

    assert result.stderr == ""
    assert _output_file(state_dir).read_text() == rollout.read_text()
    assert read_turn_end_in(state_dir) is None


def _turn_id(line: str) -> str:
    return json.loads(line)["payload"]["turn_id"]


def _mark_turn(state_dir: Path, turn_id: str) -> None:
    (state_dir / ACTIVE_MARKER_FILENAME).write_text(f"{turn_id}\n")
    (state_dir / PERMISSIONS_WAITING_FILENAME).touch()


def _markers_present(state_dir: Path) -> tuple[bool, bool]:
    return ((state_dir / ACTIVE_MARKER_FILENAME).exists(), (state_dir / PERMISSIONS_WAITING_FILENAME).exists())


@pytest.mark.parametrize(
    "turn_lines",
    [
        pytest.param(_REAL_0163_TURN_ENDS[0:2], id="completed"),
        pytest.param(_REAL_0163_TURN_ENDS[2:4], id="interrupted"),
        pytest.param(_REAL_0163_TURN_ENDS[4:6], id="failed"),
    ],
)
def test_a_turns_end_record_removes_the_markers_that_name_it(
    turn_lines: tuple[str, ...], tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", list(turn_lines[:1]))
    _set_transcript_path(state_dir, rollout)
    _mark_turn(state_dir, _turn_id(turn_lines[0]))
    _run_streamer(state_dir)
    after_start = _markers_present(state_dir)

    with rollout.open("a") as f:
        f.write(turn_lines[1] + "\n")
    _run_streamer(state_dir)

    assert after_start == (True, True)
    assert _markers_present(state_dir) == (False, False)
    assert read_turn_end_in(state_dir) is not None


def test_an_earlier_turns_end_record_leaves_the_markers_of_the_turn_that_followed(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", list(_REAL_0163_TURN_ENDS[0:2]))
    _set_transcript_path(state_dir, rollout)
    _mark_turn(state_dir, _turn_id(_REAL_0163_TURN_ENDS[2]))

    _run_streamer(state_dir)

    assert _markers_present(state_dir) == (True, True)
    assert _turn_end_word(state_dir) == "COMPLETED/"


def test_a_compactions_end_leaves_the_markers_of_the_open_turn(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", [_REAL_0163_TURN_ENDS[0], *_REAL_0163_COMPACTION])
    _set_transcript_path(state_dir, rollout)
    _mark_turn(state_dir, _turn_id(_REAL_0163_TURN_ENDS[0]))

    _run_streamer(state_dir)

    assert _markers_present(state_dir) == (True, True)


def _started_at(line: str) -> int:
    return json.loads(line)["payload"]["started_at"]


def _active_turn(state_dir: Path) -> str | None:
    active = state_dir / ACTIVE_MARKER_FILENAME
    return active.read_text().strip() if active.exists() else None


@pytest.mark.parametrize(
    "task_lines",
    [
        pytest.param(_REAL_0163_TURN_ENDS[0:2], id="completed_turn"),
        pytest.param(_REAL_0163_TURN_ENDS[4:6], id="failed_turn"),
        pytest.param(_REAL_0163_COMPACTION, id="compaction"),
    ],
)
def test_a_task_started_since_the_launch_holds_the_turn_marker_until_it_ends(
    task_lines: tuple[str, ...], tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-a.jsonl", list(task_lines[:1]))
    _set_transcript_path(state_dir, rollout)
    launched_at = _started_at(task_lines[0])
    _run_streamer(state_dir, launched_at)
    while_running = _active_turn(state_dir)

    with rollout.open("a") as f:
        f.write(task_lines[1] + "\n")
    _run_streamer(state_dir, launched_at)

    assert while_running == _turn_id(task_lines[0])
    assert _active_turn(state_dir) is None


@pytest.mark.parametrize(
    "launched_after",
    [pytest.param(1, id="started_before_the_launch"), pytest.param(None, id="launch_unknown")],
)
def test_a_task_not_known_to_start_since_the_launch_leaves_the_turn_closed(
    launched_after: int | None, tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    task_start = _REAL_0163_TURN_ENDS[0]
    _set_transcript_path(state_dir, _write_rollout(tmp_path, "rollout-a.jsonl", [task_start]))
    launched_at = None if launched_after is None else _started_at(task_start) + launched_after

    _run_streamer(state_dir, launched_at)

    assert _active_turn(state_dir) is None


def test_one_pass_closes_a_failed_turn_and_opens_the_compaction_after_it(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    lines = [*_REAL_0163_TURN_ENDS[4:6], _REAL_0163_COMPACTION[0]]
    _set_transcript_path(state_dir, _write_rollout(tmp_path, "rollout-a.jsonl", lines))
    _mark_turn(state_dir, _turn_id(lines[0]))

    _run_streamer(state_dir, _started_at(lines[0]))

    assert _active_turn(state_dir) == _turn_id(_REAL_0163_COMPACTION[0])
    assert _markers_present(state_dir) == (True, False)
    assert _turn_end_word(state_dir) == "FAILED/other"


def test_a_turn_the_hook_marked_keeps_its_marker_when_an_earlier_task_starts(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    _set_transcript_path(state_dir, _write_rollout(tmp_path, "rollout-a.jsonl", [_REAL_0163_TURN_ENDS[0]]))
    _mark_turn(state_dir, "turn-the-hook-opened")

    _run_streamer(state_dir, _started_at(_REAL_0163_TURN_ENDS[0]))

    assert _active_turn(state_dir) == "turn-the-hook-opened"


def _wait_for_pass_to_settle(state_dir: Path, rollout: Path, line_count: int) -> None:
    """Wait until a pass has streamed ``line_count`` lines, saved its offset and released the lock."""
    offset_file = _offset_dir(state_dir) / rollout.name

    def _is_settled() -> bool:
        return (
            offset_file.exists()
            and offset_file.read_text().strip() == str(line_count)
            and not _lock_dir(state_dir).exists()
        )

    assert poll_until(_is_settled, timeout=30.0, poll_interval=0.05), "the daemon's pass never settled"


def test_an_idle_daemon_starts_no_process_until_its_rollout_grows(tmp_path: Path, stub_mngr_log_sh: str) -> None:
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-idle.jsonl", [_user_line("first"), _assistant_line("reply")])
    _set_transcript_path(state_dir, rollout)
    spawn_log = tmp_path / "spawned"

    daemon = _start_daemon(state_dir, PATH=write_spawn_logging_path(tmp_path / "bin", spawn_log))
    try:
        _wait_for_pass_to_settle(state_dir, rollout, 2)
        assert_poll_loop_stays_idle(daemon, spawn_log, seconds=3.5)

        spawned_while_idle = len(read_spawned_commands(spawn_log))
        with rollout.open("a") as f:
            f.write(_user_line("second") + "\n")
        _wait_for_output_lines(state_dir, 3, daemon)
    finally:
        _stop_daemon(daemon)

    assert "wc" in read_spawned_commands(spawn_log)[spawned_while_idle:]


def test_a_daemon_pass_deferred_by_a_held_lock_streams_once_the_lock_frees(
    tmp_path: Path, stub_mngr_log_sh: str
) -> None:
    """The rollout does not change again, so only the deferral itself can make the daemon try again."""
    state_dir = _state_dir(tmp_path, stub_mngr_log_sh)
    rollout = _write_rollout(tmp_path, "rollout-deferred.jsonl", [_user_line("waiting on the lock")])
    an_hour_ago = time.time() - 3600
    os.utime(rollout, (an_hour_ago, an_hour_ago))
    _set_transcript_path(state_dir, rollout)
    _lock_dir(state_dir).mkdir()

    daemon = _start_daemon(state_dir, MNGR_CONVERT_LOCK_TIMEOUT="0")
    try:
        assert wait_for_a_pass_after_the_first(_offset_dir(state_dir) / ".daemon_pass_stamp", timeout=30.0), (
            "the daemon never retried the pass the lock deferred"
        )
        assert _read_raw_events(state_dir) == []
        _lock_dir(state_dir).rmdir()
        _wait_for_output_lines(state_dir, 1, daemon)
    finally:
        _stop_daemon(daemon)
