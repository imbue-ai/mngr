"""Unit tests for the poll-loop helpers of mngr_common_transcript_lib.sh."""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from pathlib import Path

import pytest

from imbue.mngr.utils.deps import check_bash_version
from imbue.mngr.utils.testing import read_spawned_commands
from imbue.mngr.utils.testing import write_spawn_logging_path

_LIB = Path(__file__).parent / "mngr_common_transcript_lib.sh"
_STAMP_MTIME = 1_795_000_000


def _run_lib(script: str, state_dir: Path, path: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "MNGR_AGENT_STATE_DIR": str(state_dir)}
    if path is not None:
        env["PATH"] = path
    return subprocess.run(
        ["bash", "-c", f"set -euo pipefail\nsource {shlex.quote(str(_LIB))}\n{script}"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def _is_changed_since(tmp_path: Path, stamp: Path, watched: list[Path]) -> bool:
    quoted = " ".join(shlex.quote(str(path)) for path in [stamp, *watched])
    result = _run_lib(f"if mngr_common_transcript_changed_since {quoted}; then echo yes; else echo no; fi", tmp_path)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip() == "yes"


def _file_with_mtime(path: Path, mtime: int) -> Path:
    path.write_text("x\n")
    os.utime(path, (mtime, mtime))
    return path


@pytest.mark.parametrize(
    ("watched_mtime", "expected"),
    [
        pytest.param(_STAMP_MTIME - 1, False, id="older"),
        pytest.param(_STAMP_MTIME, True, id="same_tick"),
        pytest.param(_STAMP_MTIME + 1, True, id="newer"),
    ],
)
def test_changed_since_counts_only_a_strictly_older_file_as_unchanged(
    tmp_path: Path, watched_mtime: int, expected: bool
) -> None:
    """A write in the mark's own mtime tick may have landed after the pass read the file, so it counts."""
    stamp = _file_with_mtime(tmp_path / "stamp", _STAMP_MTIME)
    watched = _file_with_mtime(tmp_path / "watched", watched_mtime)

    assert _is_changed_since(tmp_path, stamp, [watched]) is expected


def test_changed_since_reports_any_changed_file_among_several(tmp_path: Path) -> None:
    stamp = _file_with_mtime(tmp_path / "stamp", _STAMP_MTIME)
    older = _file_with_mtime(tmp_path / "older", _STAMP_MTIME - 5)
    newer = _file_with_mtime(tmp_path / "newer", _STAMP_MTIME + 5)

    assert _is_changed_since(tmp_path, stamp, [older, tmp_path / "missing"]) is False
    assert _is_changed_since(tmp_path, stamp, [older, newer]) is True


def test_changed_since_is_true_before_any_pass_marked(tmp_path: Path) -> None:
    watched = _file_with_mtime(tmp_path / "watched", _STAMP_MTIME - 5)

    assert _is_changed_since(tmp_path, tmp_path / "never_marked", [watched]) is True


def test_a_file_written_after_a_pass_mark_reads_as_changed(tmp_path: Path) -> None:
    """The mark and a later write use the filesystem's own clock, whatever its resolution."""
    stamp = tmp_path / "stamp"
    watched = _file_with_mtime(tmp_path / "watched", _STAMP_MTIME)
    result = _run_lib(
        f"mngr_common_transcript_mark_pass {shlex.quote(str(stamp))}\n"
        f"mngr_common_transcript_changed_since {shlex.quote(str(stamp))} {shlex.quote(str(watched))} && echo before\n"
        f"echo y >> {shlex.quote(str(watched))}\n"
        f"mngr_common_transcript_changed_since {shlex.quote(str(stamp))} {shlex.quote(str(watched))} && echo after",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["after"]


_POLL_WAITS = pytest.mark.parametrize(
    ("seconds", "wait_count"),
    [pytest.param("1", 2, id="whole_seconds"), pytest.param("0.25", 4, id="a_fraction_of_a_second")],
)


@_POLL_WAITS
def test_poll_wait_waits_without_starting_a_process_once_open(tmp_path: Path, seconds: str, wait_count: int) -> None:
    if "." in seconds and not check_bash_version(minimum=5):
        pytest.skip("a bash older than 5 sleeps through a wait of a fraction of a second")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    spawn_log = tmp_path / "spawned"
    path = write_spawn_logging_path(tmp_path / "bin", spawn_log)

    started_at = time.monotonic()
    result = _run_lib(
        "mngr_common_transcript_open_poll_wait\n"
        + f"mngr_common_transcript_poll_wait {seconds}\n" * wait_count
        + f"ls -A {shlex.quote(str(state_dir))}",
        state_dir,
        path,
    )
    elapsed = time.monotonic() - started_at

    assert result.returncode == 0, result.stderr
    assert elapsed >= float(seconds) * wait_count - 0.1
    assert read_spawned_commands(spawn_log) == ["rm"]
    assert result.stdout == "", "the FIFO was left in the state dir"


@_POLL_WAITS
def test_poll_wait_falls_back_to_sleep_where_it_cannot_make_its_fifo(
    tmp_path: Path, seconds: str, wait_count: int
) -> None:
    spawn_log = tmp_path / "spawned"
    path = write_spawn_logging_path(tmp_path / "bin", spawn_log)

    started_at = time.monotonic()
    result = _run_lib(
        f"mngr_common_transcript_poll_wait {seconds}\n" * wait_count, tmp_path / "no_such_state_dir", path
    )
    elapsed = time.monotonic() - started_at

    assert result.returncode == 0, result.stderr
    assert elapsed >= float(seconds) * wait_count - 0.1
    assert read_spawned_commands(spawn_log)[-wait_count:] == ["sleep"] * wait_count
