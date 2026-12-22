import importlib.resources
import json
import os
import shutil
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr import resources as mngr_resources
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import assert_poll_loop_stays_idle
from imbue.mngr.utils.testing import read_spawned_commands
from imbue.mngr.utils.testing import running_in_own_process_group
from imbue.mngr.utils.testing import write_spawn_logging_path
from imbue.mngr_antigravity.resources.testing import AGY_STATUSLINE_QUOTA
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import BASELINE_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import CURSOR_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import EVENTS_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import QUOTA_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import RAW_TRANSCRIPT_PATH
from imbue.mngr_antigravity_usage.testing import AGY_RAW_TRANSCRIPT_FIXTURE_PATH

_WRITER_PATH: Final[Path] = Path(__file__).parent / "antigravity_usage.sh"
_LOG_PATH: Final[Path] = Path("events", "logs", "antigravity_usage", "events.jsonl")
_BASELINE_BEFORE_THE_FIXTURE: Final[str] = json.dumps({"recorded_at": "2026-12-18T07:00:00.000000000Z"})

# Appends a line to emitter_runs in the agent's state dir, then fails on its first run only.
_EMITTER_FAILING_ITS_FIRST_RUN: Final[str] = """import os, pathlib, sys
runs_path = pathlib.Path(os.environ["MNGR_AGENT_STATE_DIR"], "emitter_runs")
with runs_path.open("a") as runs_file:
    runs_file.write("run\\n")
sys.exit(1 if len(runs_path.read_text().split()) == 1 else 0)
"""


def _make_state_dir(tmp_path: Path) -> Path:
    state_dir = tmp_path / "agent"
    (state_dir / RAW_TRANSCRIPT_PATH).parent.mkdir(parents=True)
    (state_dir / "commands").mkdir()
    for library_name in ("mngr_log.sh", "mngr_common_transcript_lib.sh"):
        (state_dir / "commands" / library_name).write_text(
            importlib.resources.files(mngr_resources).joinpath(library_name).read_text()
        )
    return state_dir


def _write_baseline_before_the_fixture(state_dir: Path) -> None:
    (state_dir / BASELINE_PATH).parent.mkdir(parents=True, exist_ok=True)
    (state_dir / BASELINE_PATH).write_text(_BASELINE_BEFORE_THE_FIXTURE)


def _writer_env(state_dir: Path) -> dict[str, str]:
    return {**os.environ, "MNGR_AGENT_STATE_DIR": str(state_dir)}


def _run_writer(state_dir: Path, arguments: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(_WRITER_PATH), *arguments],
        capture_output=True,
        text=True,
        timeout=30,
        env=_writer_env(state_dir),
    )


def _read_events(state_dir: Path) -> list[dict[str, Any]]:
    events_path = state_dir / EVENTS_PATH
    return [json.loads(line) for line in events_path.read_text().splitlines()] if events_path.exists() else []


@contextmanager
def _running_writer(state_dir: Path, output_path: Path) -> Generator[None, None, None]:
    """Run the writer in its polling mode, its stdout and stderr going to ``output_path``."""
    with output_path.open("w") as output_file:
        process = subprocess.Popen(
            ["bash", str(_WRITER_PATH)],
            stdout=output_file,
            stderr=output_file,
            env=_writer_env(state_dir),
        )
        try:
            yield
        finally:
            process.terminate()
            process.wait(timeout=10)


def test_the_writer_runs_the_emitter_s_record_baseline_and_single_pass_modes(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)

    baseline_result = _run_writer(state_dir, ["--record-baseline"])
    is_baseline_recorded = (state_dir / BASELINE_PATH).is_file()
    _write_baseline_before_the_fixture(state_dir)
    (state_dir / RAW_TRANSCRIPT_PATH).write_text(AGY_RAW_TRANSCRIPT_FIXTURE_PATH.read_text())
    pass_result = _run_writer(state_dir, ["--single-pass"])

    assert (baseline_result.returncode, is_baseline_recorded, pass_result.returncode) == (0, True, 0)
    assert len(_read_events(state_dir)) == 4


def test_a_single_pass_reports_its_failure_to_the_caller(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    (state_dir / BASELINE_PATH).parent.mkdir(parents=True)
    (state_dir / BASELINE_PATH).write_text("{")

    result = _run_writer(state_dir, ["--single-pass"])

    assert result.returncode != 0
    assert "usage_baseline.json" in result.stderr


def test_the_writer_rejects_an_unknown_argument(tmp_path: Path) -> None:
    result = _run_writer(_make_state_dir(tmp_path), ["--bogus"])

    assert result.returncode == 2
    assert "Usage: antigravity_usage.sh" in result.stderr


def test_the_running_writer_reports_new_requests_and_logs_a_pass_s_warnings_instead_of_printing_them(
    tmp_path: Path,
) -> None:
    state_dir = _make_state_dir(tmp_path)
    _write_baseline_before_the_fixture(state_dir)
    (state_dir / RAW_TRANSCRIPT_PATH).write_text("not json\n" + AGY_RAW_TRANSCRIPT_FIXTURE_PATH.read_text())

    output_path = tmp_path / "writer_output.txt"

    with _running_writer(state_dir, output_path):
        is_reported = poll_until(lambda: len(_read_events(state_dir)) == 4, timeout=5.0)
        is_logged = poll_until(
            lambda: (state_dir / _LOG_PATH).exists() and "usage pass warning" in (state_dir / _LOG_PATH).read_text(),
            timeout=5.0,
        )

    assert (is_reported, is_logged) == (True, True)
    assert "Skipped an unreadable line" in (state_dir / _LOG_PATH).read_text()
    assert output_path.read_text() == ""


@pytest.mark.timeout(30)
def test_an_idle_writer_starts_no_process_until_the_transcript_grows(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _write_baseline_before_the_fixture(state_dir)
    transcript_path = state_dir / RAW_TRANSCRIPT_PATH
    fixture_lines = AGY_RAW_TRANSCRIPT_FIXTURE_PATH.read_text().splitlines(keepends=True)
    transcript_path.write_text("".join(fixture_lines[:-1]))
    an_hour_ago = time.time() - 3600
    os.utime(transcript_path, (an_hour_ago, an_hour_ago))
    spawn_log = tmp_path / "spawned"
    env = {**_writer_env(state_dir), "PATH": write_spawn_logging_path(tmp_path / "bin", spawn_log)}

    with running_in_own_process_group(["bash", str(_WRITER_PATH)], env, subprocess.DEVNULL) as writer:
        is_first_pass_done = poll_until(
            lambda: len(_read_events(state_dir)) == 3 and (state_dir / CURSOR_PATH).exists(), timeout=10.0
        )
        assert is_first_pass_done, "the writer never reported the requests already in the transcript"
        assert_poll_loop_stays_idle(writer, spawn_log, seconds=6.0)

        spawned_while_idle = len(read_spawned_commands(spawn_log))
        with transcript_path.open("a") as transcript_file:
            transcript_file.write(fixture_lines[-1])
        assert poll_until(lambda: len(_read_events(state_dir)) == 4, timeout=10.0), "the writer never read the append"

    assert "python3" in read_spawned_commands(spawn_log)[spawned_while_idle:]


@pytest.mark.timeout(30)
def test_an_idle_writer_reports_quota_windows_recorded_while_the_transcript_stays_unchanged(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    _write_baseline_before_the_fixture(state_dir)
    transcript_path = state_dir / RAW_TRANSCRIPT_PATH
    transcript_path.write_text(AGY_RAW_TRANSCRIPT_FIXTURE_PATH.read_text())
    an_hour_ago = time.time() - 3600
    os.utime(transcript_path, (an_hour_ago, an_hour_ago))

    with running_in_own_process_group(["bash", str(_WRITER_PATH)], _writer_env(state_dir), subprocess.DEVNULL):
        is_first_pass_done = poll_until(
            lambda: len(_read_events(state_dir)) == 4 and (state_dir / CURSOR_PATH).exists(), timeout=10.0
        )
        assert is_first_pass_done, "the writer never reported the requests already in the transcript"
        (state_dir / QUOTA_PATH).write_text(json.dumps(AGY_STATUSLINE_QUOTA))
        is_quota_reported = poll_until(
            lambda: any("rate_limits" in event for event in _read_events(state_dir)), timeout=10.0
        )

    assert is_quota_reported, "the writer never reported quota windows recorded after its first pass"


def test_a_failed_pass_is_retried_without_a_transcript_write(tmp_path: Path) -> None:
    state_dir = _make_state_dir(tmp_path)
    writer_path = state_dir / "commands" / _WRITER_PATH.name
    shutil.copy(_WRITER_PATH, writer_path)
    (state_dir / "commands" / "antigravity_usage_emit.py").write_text(_EMITTER_FAILING_ITS_FIRST_RUN)
    runs_path = state_dir / "emitter_runs"

    with running_in_own_process_group(["bash", str(writer_path)], _writer_env(state_dir), subprocess.DEVNULL):
        is_retried = poll_until(lambda: runs_path.exists() and len(runs_path.read_text().split()) == 2, timeout=9.0)

    assert is_retried, "the writer never retried the failed pass"
    assert "usage pass failed" in (state_dir / _LOG_PATH).read_text()
