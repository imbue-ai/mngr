"""The idle CPU step's workspace side, run for real on this machine through a local shell.

The program walks a fake ``/proc`` laid out like a gVisor container's, so the
numbers it prints are known; the wait reads a stub ``supervisorctl``.
"""

import os
from pathlib import Path
from pathlib import PurePosixPath

import pytest

from imbue.minds.smoke_tests.idle_cpu import idle_cpu_command
from imbue.minds.smoke_tests.idle_cpu import parse_idle_cpu_walks
from imbue.minds.smoke_tests.idle_cpu import wait_for_workspace_at_rest
from imbue.minds.smoke_tests.mock_workspace_shell_test import LocalWorkspaceShell
from imbue.minds.smoke_tests.primitives import SmokeIdleCpuError
from imbue.minds.testing import write_stub_supervisorctl

_TIMEOUT_SECONDS = 60.0


def _write_process(proc_root: Path, pid: int, stat: str, cmdline: bytes) -> None:
    process_dir = proc_root / str(pid)
    process_dir.mkdir(parents=True)
    (process_dir / "stat").write_text(stat)
    (process_dir / "cmdline").write_bytes(cmdline)


def _shell(tmp_path: Path, env_converge_status: str) -> LocalWorkspaceShell:
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    write_stub_supervisorctl(stub_bin, status_lines=(env_converge_status,))
    return LocalWorkspaceShell(environment={"PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}"})


def test_the_program_prints_each_process_s_ticks_parent_and_command(tmp_path: Path) -> None:
    proc_root = tmp_path / "proc"
    # utime, stime, cutime and cstime are the 12th to 15th fields after the name, which may hold ") ".
    _write_process(
        proc_root, 7, "7 (chat) app) S 1 7 7 0 -1 0 0 0 0 0 30 20 7 3 20 0 1 0", b"chat-app\0--port\08000\0"
    )
    _write_process(proc_root, 9, "9 (kworker) S 2 0 0 0 -1 0 0 0 0 0 1 1 0 0 20 0 1 0", b"")
    (proc_root / "self").mkdir()
    cgroup_dir = tmp_path / "cgroup"
    cgroup_dir.mkdir()
    (cgroup_dir / "cpu.max").write_text("200000 100000\n")
    shell = LocalWorkspaceShell(environment=dict(os.environ))

    stdout = shell.run(
        idle_cpu_command(PurePosixPath(proc_root), PurePosixPath(cgroup_dir), 0.0, 0.2),
        PurePosixPath(tmp_path),
        _TIMEOUT_SECONDS,
    )

    walks = parse_idle_cpu_walks(stdout)
    processes = {int(process.pid): process for process in walks.after}
    assert (processes[7].ppid, processes[7].ticks, processes[7].command) == (1, 60, "chat-app --port 8000")
    assert (processes[9].ppid, processes[9].ticks, processes[9].command) == (2, 2, "kworker")
    assert walks.before == walks.after
    assert walks.cpu_max == "200000 100000"
    assert walks.elapsed_seconds >= 0.2


def test_the_wait_returns_once_env_converge_has_exited(tmp_path: Path) -> None:
    shell = _shell(tmp_path, "env-converge EXITED Oct 29 08:00 AM")

    wait_for_workspace_at_rest(shell, PurePosixPath(tmp_path), wait_seconds=30.0, poll_interval_seconds=0.1)

    assert len(shell.commands_run) == 1


def test_a_workspace_still_converging_past_the_wait_was_never_at_rest(tmp_path: Path) -> None:
    shell = _shell(tmp_path, "env-converge RUNNING pid 4242, uptime 0:05:00")

    with pytest.raises(SmokeIdleCpuError, match="never came to rest"):
        wait_for_workspace_at_rest(shell, PurePosixPath(tmp_path), wait_seconds=0.3, poll_interval_seconds=0.1)
