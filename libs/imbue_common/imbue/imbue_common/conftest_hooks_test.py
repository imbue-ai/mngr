"""Tests for the shared conftest hooks."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from imbue.imbue_common.conftest_hooks import _acquire_global_test_lock
from imbue.imbue_common.conftest_hooks import _compute_junit_test_id
from imbue.imbue_common.conftest_hooks import _compute_lock_deadline
from imbue.imbue_common.conftest_hooks import _compute_max_duration
from imbue.imbue_common.conftest_hooks import _is_process_alive
from imbue.imbue_common.conftest_hooks import _read_lock_info
from imbue.imbue_common.conftest_hooks import _resolve_marker_class_timeout
from imbue.imbue_common.conftest_hooks import _try_break_stale_lock
from imbue.imbue_common.conftest_hooks import _verify_lock_inode
from imbue.imbue_common.conftest_hooks import _write_lock_info

pytest_plugins = ["pytester"]


def test_current_process_is_alive() -> None:
    assert _is_process_alive(os.getpid()) is True


def test_nonexistent_pid_is_not_alive() -> None:
    # PID 2**22 is unlikely to exist (and is within the valid PID range).
    assert _is_process_alive(2**22) is False


def test_lock_info_round_trip_with_deadline(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    lock_file.touch()
    with lock_file.open("r+") as fh:
        _write_lock_info(fh, pid=12345, deadline=1000.5)

    info = _read_lock_info(lock_file)
    assert info is not None
    assert info["pid"] == 12345
    assert info["deadline"] == 1000.5


def test_lock_info_round_trip_without_deadline(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    lock_file.touch()
    with lock_file.open("r+") as fh:
        _write_lock_info(fh, pid=99, deadline=None)

    info = _read_lock_info(lock_file)
    assert info is not None
    assert info["pid"] == 99
    assert "deadline" not in info


def test_read_lock_info_empty_file(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    lock_file.touch()
    assert _read_lock_info(lock_file) is None


def test_read_lock_info_missing_file(tmp_path: Path) -> None:
    assert _read_lock_info(tmp_path / "no_such_file") is None


def test_read_lock_info_invalid_json(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    lock_file.write_text("not json{")
    assert _read_lock_info(lock_file) is None


def test_read_lock_info_non_dict_json(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    lock_file.write_text("[1, 2, 3]")
    assert _read_lock_info(lock_file) is None


def test_max_duration_explicit_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTEST_MAX_DURATION_SECONDS", "42")
    assert _compute_max_duration() == 42.0


def test_max_duration_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IS_RELEASE", "1")
    monkeypatch.delenv("PYTEST_MAX_DURATION_SECONDS", raising=False)
    assert _compute_max_duration() == 600.0


def test_max_duration_acceptance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IS_ACCEPTANCE", "1")
    monkeypatch.delenv("PYTEST_MAX_DURATION_SECONDS", raising=False)
    monkeypatch.delenv("IS_RELEASE", raising=False)
    assert _compute_max_duration() == 360.0


def test_max_duration_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "1")
    monkeypatch.delenv("PYTEST_MAX_DURATION_SECONDS", raising=False)
    monkeypatch.delenv("IS_RELEASE", raising=False)
    monkeypatch.delenv("IS_ACCEPTANCE", raising=False)
    assert _compute_max_duration() == 150.0


def test_max_duration_local_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_MAX_DURATION_SECONDS", raising=False)
    monkeypatch.delenv("IS_RELEASE", raising=False)
    monkeypatch.delenv("IS_ACCEPTANCE", raising=False)
    monkeypatch.delenv("CI", raising=False)
    assert _compute_max_duration() == 300.0


def test_lock_deadline_none_without_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_MAX_DURATION_SECONDS", raising=False)
    assert _compute_lock_deadline(1000.0) is None


def test_lock_deadline_computed_with_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTEST_MAX_DURATION_SECONDS", "120")
    deadline = _compute_lock_deadline(1000.0)
    assert deadline is not None
    # 1000 + 120 + 60 (grace)
    assert deadline == 1180.0


def test_break_stale_lock_dead_pid(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    # Use a PID that is almost certainly not alive.
    lock_file.write_text(json.dumps({"pid": 2**22}))
    assert _try_break_stale_lock(lock_file) is True
    assert not lock_file.exists()


def test_break_stale_lock_alive_pid_no_deadline(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    lock_file.write_text(json.dumps({"pid": os.getpid()}))
    assert _try_break_stale_lock(lock_file) is False
    assert lock_file.exists()


def test_break_stale_lock_alive_pid_future_deadline(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    future = time.time() + 9999
    lock_file.write_text(json.dumps({"pid": os.getpid(), "deadline": future}))
    assert _try_break_stale_lock(lock_file) is False
    assert lock_file.exists()


def test_break_stale_lock_empty_file(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    lock_file.touch()
    assert _try_break_stale_lock(lock_file) is False


def test_break_stale_lock_missing_file(tmp_path: Path) -> None:
    assert _try_break_stale_lock(tmp_path / "no_such_file") is False


def test_break_stale_lock_expired_deadline_kills(tmp_path: Path) -> None:
    """Start a real subprocess, set an expired deadline, and verify it gets killed."""
    lock_file = tmp_path / "lock"
    # Start a subprocess that blocks forever (waiting on stdin).
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
    )
    try:
        past = time.time() - 10
        lock_file.write_text(json.dumps({"pid": proc.pid, "deadline": past}))
        assert _try_break_stale_lock(lock_file) is True
        assert not lock_file.exists()
        # The process should be dead (SIGKILL was sent).
        proc.wait(timeout=5)
    finally:
        proc.kill()
        proc.wait()


def test_verify_inode_matching(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    lock_file.touch()
    with lock_file.open("r+") as fh:
        assert _verify_lock_inode(fh, lock_file) is True


def test_verify_inode_after_recreate(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    lock_file.touch()
    with lock_file.open("r+") as fh:
        # Delete and recreate to get a different inode.
        lock_file.unlink()
        lock_file.touch()
        assert _verify_lock_inode(fh, lock_file) is False


def test_verify_inode_missing_path(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    lock_file.touch()
    with lock_file.open("r+") as fh:
        lock_file.unlink()
        assert _verify_lock_inode(fh, lock_file) is False


def test_acquire_lock_basic(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    handle = _acquire_global_test_lock(lock_file)
    try:
        # We should be able to write to the handle.
        _write_lock_info(handle, os.getpid(), None)
        info = _read_lock_info(lock_file)
        assert info is not None
        assert info["pid"] == os.getpid()
    finally:
        handle.close()


def test_acquire_lock_after_stale_dead_pid(tmp_path: Path) -> None:
    lock_file = tmp_path / "lock"
    lock_file.write_text(json.dumps({"pid": 2**22}))

    # The stale PID detection will unlink the file before attempting flock.
    handle = _acquire_global_test_lock(lock_file)
    try:
        assert handle is not None
    finally:
        handle.close()


def test_compute_junit_test_id_without_offload_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OFFLOAD_ROOT", raising=False)
    assert (
        _compute_junit_test_id(
            nodeid="libs/foo/test_bar.py::test_thing",
            fspath="/some/abs/libs/foo/test_bar.py",
        )
        == "libs/foo/test_bar.py::test_thing"
    )


def test_compute_junit_test_id_with_offload_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OFFLOAD_ROOT", "/code/mngr")
    assert (
        _compute_junit_test_id(
            nodeid="test_bar.py::test_thing",
            fspath="/code/mngr/libs/foo/test_bar.py",
        )
        == "libs/foo/test_bar.py::test_thing"
    )


def test_compute_junit_test_id_with_class(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OFFLOAD_ROOT", "/code/mngr")
    assert (
        _compute_junit_test_id(
            nodeid="test_bar.py::TestCls::test_method",
            fspath="/code/mngr/libs/foo/test_bar.py",
        )
        == "libs/foo/test_bar.py::TestCls::test_method"
    )


def test_marker_class_timeout_is_offered_to_a_test_in_that_class() -> None:
    assert _resolve_marker_class_timeout(["tmux"], has_explicit_timeout=False, global_timeout=10.0) == 60


def test_marker_class_timeout_gives_a_release_test_the_release_budget() -> None:
    assert _resolve_marker_class_timeout(["release"], has_explicit_timeout=False, global_timeout=10.0) == 300


def test_marker_class_timeout_takes_the_most_generous_class_for_a_release_tmux_test() -> None:
    assert _resolve_marker_class_timeout(["release", "tmux"], has_explicit_timeout=False, global_timeout=10.0) == 300


def test_marker_class_timeout_is_declined_for_a_test_in_no_such_class() -> None:
    assert _resolve_marker_class_timeout(["flaky"], has_explicit_timeout=False, global_timeout=10.0) is None


def test_marker_class_timeout_is_declined_for_a_test_with_no_markers_at_all() -> None:
    assert _resolve_marker_class_timeout([], has_explicit_timeout=False, global_timeout=10.0) is None


def test_an_explicitly_declared_timeout_beats_the_class_budget() -> None:
    """A test's own @pytest.mark.timeout is how it says it differs from its class."""
    assert _resolve_marker_class_timeout(["tmux"], has_explicit_timeout=True, global_timeout=10.0) is None


def test_a_more_generous_global_timeout_is_not_clamped_back_to_the_class_budget() -> None:
    """A generous `--timeout` passed while debugging must not be narrowed to the class budget."""
    assert _resolve_marker_class_timeout(["tmux"], has_explicit_timeout=False, global_timeout=300.0) is None


def test_a_global_timeout_equal_to_the_class_budget_needs_no_marker() -> None:
    assert _resolve_marker_class_timeout(["tmux"], has_explicit_timeout=False, global_timeout=60.0) is None


def test_the_class_budget_applies_when_no_global_timeout_is_configured() -> None:
    assert _resolve_marker_class_timeout(["tmux"], has_explicit_timeout=False, global_timeout=None) == 60


_CLEANUP_MARKER_NAME = "session_cleanup_ran"

# What the pytester runs below install: the session-finish hook, and one cleanup callback that
# leaves a file behind. The rest of the shared hooks stay out, since their session start takes
# the global test lock the outer run is holding.
_SESSION_FINISH_CONFTEST = f"""\
from pathlib import Path

from imbue.imbue_common.conftest_hooks import _pytest_sessionfinish as pytest_sessionfinish
from imbue.resource_guards.resource_guards import register_session_cleanup_callback


def _record_session_cleanup() -> None:
    Path(__file__).with_name("{_CLEANUP_MARKER_NAME}").touch()


register_session_cleanup_callback(_record_session_cleanup)
"""


def _run_inner_session(pytester: pytest.Pytester, *args: str) -> pytest.RunResult:
    pytester.makeconftest(_SESSION_FINISH_CONFTEST)
    pytester.makepyfile("def test_passes() -> None:\n    pass\n")
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "no:randomly", "--no-header", *args)


def test_a_collect_only_session_runs_no_session_cleanup_callbacks(pytester: pytest.Pytester) -> None:
    """A session that ran no test has nothing of its own to sweep, and may be the child of a running test."""
    result = _run_inner_session(pytester, "--collect-only")

    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(["*1 test collected*"])
    assert not (pytester.path / _CLEANUP_MARKER_NAME).exists()


def test_a_session_that_runs_tests_runs_its_session_cleanup_callbacks(pytester: pytest.Pytester) -> None:
    result = _run_inner_session(pytester)

    result.assert_outcomes(passed=1)
    assert (pytester.path / _CLEANUP_MARKER_NAME).exists()
