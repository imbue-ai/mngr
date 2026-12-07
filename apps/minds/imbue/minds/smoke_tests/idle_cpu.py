"""How busy the journey's workspace's CPU is at rest, measured inside its gVisor container.

gVisor's ``/proc/stat`` and load average read as zero, so CPU is counted the way
the template's resource sampler counts it: each process's ``/proc/<pid>/stat``
carries its own CPU time and that of every child it has reaped, so the change
in the sum over every live process between two walks is the CPU used in
between, with a process that exits mid-window folded into its parent.

A program run in the workspace makes the two walks and prints them; everything
else, from leaving out the measurement's own processes to the shares, is
worked out here.
"""

import base64
import math
import shlex
import threading
import time
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Final

from pydantic import ValidationError
from tenacity import retry
from tenacity import retry_if_exception_type
from tenacity import stop_after_attempt
from tenacity import wait_exponential

from imbue.imbue_common.logging import log_span
from imbue.imbue_common.primitives import PositiveFloat
from imbue.imbue_common.primitives import PositiveInt
from imbue.imbue_common.primitives import UnitFloat
from imbue.imbue_common.pure import pure
from imbue.minds.smoke_tests.data_types import IdleCpuMeasurement
from imbue.minds.smoke_tests.data_types import IdleCpuProcess
from imbue.minds.smoke_tests.data_types import IdleCpuProcessShare
from imbue.minds.smoke_tests.data_types import IdleCpuWalks
from imbue.minds.smoke_tests.dwt_workspace_scripts import IDLE_CPU_PROGRAM
from imbue.minds.smoke_tests.interfaces import WorkspaceShellInterface
from imbue.minds.smoke_tests.primitives import SmokeIdleCpuError
from imbue.minds.smoke_tests.primitives import SmokeWorkspaceExecError

# The most an idle workspace may use, in cores. A count of cores is the same budget on every machine,
# where a share of the workspace's cores would grow with them: more than twice as much on a 9-core
# workspace as on a 4-core pool host.
IDLE_CPU_MAX_CORES: Final[float] = 0.3
_TOP_PROCESS_COUNT: Final[int] = 10
_WORKSPACE_PROC_ROOT: Final[PurePosixPath] = PurePosixPath("/proc")
_WORKSPACE_CGROUP_DIR: Final[PurePosixPath] = PurePosixPath("/sys/fs/cgroup")
# The program's start-up and its two walks, on top of the settle and the window; the shell adds mngr's own overhead.
_MEASURE_OVERHEAD_SECONDS: Final[float] = 30.0
_STATUS_TIMEOUT_SECONDS: Final[float] = 120.0
_ENV_CONVERGE_STATUS_COMMAND: Final[str] = "supervisorctl status env-converge 2>&1 || true"
_ENV_CONVERGE_BUSY_STATES: Final[tuple[str, ...]] = ("RUNNING", "STARTING")
_STATUS_READ_ATTEMPT_COUNT: Final[int] = 4


@pure
def idle_cpu_command(
    proc_root: PurePosixPath, cgroup_dir: PurePosixPath, settle_seconds: float, window_seconds: float
) -> str:
    """The shell command that runs :data:`IDLE_CPU_PROGRAM` in the workspace, carried as base64 so no quoting can bend it."""
    encoded_program = base64.b64encode(IDLE_CPU_PROGRAM.encode()).decode()
    arguments = " ".join(shlex.quote(str(value)) for value in (proc_root, cgroup_dir, settle_seconds, window_seconds))
    return f"printf '%s' {shlex.quote(encoded_program)} | base64 -d | python3 - {arguments}"


@pure
def parse_idle_cpu_walks(stdout: str) -> IdleCpuWalks:
    try:
        return IdleCpuWalks.model_validate_json(stdout)
    except ValidationError as error:
        raise SmokeIdleCpuError(f"The idle CPU walks the workspace printed cannot be read: {error}") from error


@pure
def workspace_cores(cpu_count: int, cpu_max: str | None) -> int:
    """The cores the workspace may use: its cgroup's ``cpu.max`` quota where it sets one, else the CPUs it sees.

    Under gVisor there is no ``cpu.max`` and the CPU count already is the quota. Never fewer than 1.
    """
    quota_text, _, period_text = (cpu_max or "").partition(" ")
    if quota_text.isdigit() and period_text.isdigit() and int(period_text) > 0:
        return max(1, math.ceil(int(quota_text) / int(period_text)))
    return max(1, cpu_count)


@pure
def measurement_pids(processes: Sequence[IdleCpuProcess], self_pid: int) -> frozenset[int]:
    """The program that made the walks and the chain that started it (the exec's shell and session), up to
    but not including the first process whose parent is the container's init or outside it: a daemon such as
    sshd, which runs whether or not anyone measures."""
    parent_by_pid: dict[int, int] = {process.pid: process.ppid for process in processes}
    pids: set[int] = set()
    pid = self_pid
    while pid in parent_by_pid and pid not in pids and parent_by_pid[pid] > 1:
        pids.add(pid)
        pid = parent_by_pid[pid]
    pids.add(self_pid)
    return frozenset(pids)


@pure
def idle_cpu_measurement(walks: IdleCpuWalks) -> IdleCpuMeasurement:
    """The CPU used between the two walks, as shares of the workspace's capacity, without the measurement's own."""
    excluded_pids = measurement_pids(walks.after, walks.self_pid)
    before = _ticks_by_pid(walks.before, excluded_pids)
    after: dict[int, IdleCpuProcess] = {
        process.pid: process for process in walks.after if process.pid not in excluded_pids
    }
    cores = workspace_cores(walks.cpu_count, walks.cpu_max)
    capacity_ticks = walks.clk_tck * walks.elapsed_seconds * cores
    busy_ticks_by_pid = _busy_ticks_by_pid(walks.before, before, after)
    busy_ticks = sum(busy_ticks_by_pid.values())
    shares = sorted(
        (
            IdleCpuProcessShare(
                pid=PositiveInt(pid),
                command=process.command,
                share=_share_of_capacity(busy_ticks_by_pid[pid], capacity_ticks),
            )
            for pid, process in after.items()
        ),
        key=lambda share: share.share,
        reverse=True,
    )
    return IdleCpuMeasurement(
        usage=_share_of_capacity(busy_ticks, capacity_ticks),
        cores=PositiveInt(cores),
        window_seconds=PositiveFloat(walks.elapsed_seconds),
        top_processes=tuple(share for share in shares[:_TOP_PROCESS_COUNT] if share.share > 0),
    )


def _share_of_capacity(ticks: int, capacity_ticks: float) -> UnitFloat:
    return UnitFloat(min(1.0, max(0.0, ticks / capacity_ticks)))


def _ticks_by_pid(processes: Sequence[IdleCpuProcess], excluded_pids: frozenset[int]) -> Mapping[int, int]:
    return {process.pid: process.ticks for process in processes if process.pid not in excluded_pids}


def _busy_ticks_by_pid(
    before_walk: Sequence[IdleCpuProcess], before: Mapping[int, int], after: Mapping[int, IdleCpuProcess]
) -> dict[int, int]:
    """Each live process's ticks over the window. A process that exited mid-window reached its reaper's
    children's time with all of its ticks, so the ones it had before the window come off the nearest live
    ancestor, which the first walk's parents lead to. One with no live ancestor in the walk (entered from
    outside the container) took its ticks out of sight, so it counts for nothing."""
    busy_ticks_by_pid: dict[int, int] = {pid: process.ticks - before.get(pid, 0) for pid, process in after.items()}
    parent_by_pid: dict[int, int] = {process.pid: process.ppid for process in before_walk}
    for exited_pid in before.keys() - after.keys():
        seen_pids = {exited_pid}
        ancestor_pid = parent_by_pid.get(exited_pid, 0)
        while ancestor_pid not in after and ancestor_pid in parent_by_pid and ancestor_pid not in seen_pids:
            seen_pids.add(ancestor_pid)
            ancestor_pid = parent_by_pid[ancestor_pid]
        if ancestor_pid in after:
            busy_ticks_by_pid[ancestor_pid] -= before[exited_pid]
    return busy_ticks_by_pid


@pure
def idle_cpu_cores_in_use(measurement: IdleCpuMeasurement) -> float:
    """The CPU in use over the window, in cores."""
    return measurement.usage * measurement.cores


@pure
def idle_cpu_markdown(measurement: IdleCpuMeasurement) -> str:
    """The measurement for a CI job's summary page, and for the failure message when it is over the limit."""
    process_rows = tuple(
        f"| {share.share * measurement.cores:.3f} | {share.pid} | `{share.command.replace('|', '/')}` |"
        for share in measurement.top_processes
    )
    lines = (
        "## An idle workspace's CPU",
        "",
        f"{idle_cpu_cores_in_use(measurement):.2f} cores ({measurement.usage:.2%} of the workspace's "
        f"{measurement.cores}) over {measurement.window_seconds:.0f}s at rest "
        f"(the limit is {IDLE_CPU_MAX_CORES:.2f} cores).",
        "",
        "| Cores | Pid | Command |",
        "| --- | --- | --- |",
        *process_rows,
    )
    return "\n".join(lines) + "\n"


def wait_for_workspace_at_rest(
    workspace: WorkspaceShellInterface, repo_root: PurePosixPath, wait_seconds: float, poll_interval_seconds: float
) -> None:
    """Wait for the workspace's first-boot ``env-converge`` to end: until it does, the workspace is not at rest."""
    deadline = time.monotonic() + wait_seconds
    with log_span("Waiting for the workspace's first-boot env-converge to end"):
        status_line = _env_converge_status(workspace, repo_root)
        while any(state in status_line for state in _ENV_CONVERGE_BUSY_STATES):
            if time.monotonic() >= deadline:
                raise SmokeIdleCpuError(
                    f"The workspace's env-converge was still running after {wait_seconds:.0f}s ({status_line}), "
                    f"so it never came to rest to be measured."
                )
            threading.Event().wait(timeout=poll_interval_seconds)
            status_line = _env_converge_status(workspace, repo_root)


@retry(
    retry=retry_if_exception_type(SmokeWorkspaceExecError),
    stop=stop_after_attempt(_STATUS_READ_ATTEMPT_COUNT),
    wait=wait_exponential(multiplier=2, min=2, max=30),
    reraise=True,
)
def _env_converge_status(workspace: WorkspaceShellInterface, repo_root: PurePosixPath) -> str:
    return workspace.run(_ENV_CONVERGE_STATUS_COMMAND, repo_root, _STATUS_TIMEOUT_SECONDS).strip()


def measure_idle_cpu(
    workspace: WorkspaceShellInterface, repo_root: PurePosixPath, settle_seconds: float, window_seconds: float
) -> IdleCpuMeasurement:
    """Let the workspace settle, then measure its CPU over one window, from inside it."""
    command = idle_cpu_command(_WORKSPACE_PROC_ROOT, _WORKSPACE_CGROUP_DIR, settle_seconds, window_seconds)
    with log_span("Measuring the workspace's CPU at rest over {:.0f}s", window_seconds):
        stdout = workspace.run(command, repo_root, settle_seconds + window_seconds + _MEASURE_OVERHEAD_SECONDS)
    return idle_cpu_measurement(parse_idle_cpu_walks(stdout))
