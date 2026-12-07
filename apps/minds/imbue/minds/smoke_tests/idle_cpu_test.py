import pytest

from imbue.imbue_common.primitives import NonNegativeInt
from imbue.imbue_common.primitives import PositiveFloat
from imbue.imbue_common.primitives import PositiveInt
from imbue.minds.smoke_tests.data_types import IdleCpuProcess
from imbue.minds.smoke_tests.data_types import IdleCpuWalks
from imbue.minds.smoke_tests.idle_cpu import idle_cpu_cores_in_use
from imbue.minds.smoke_tests.idle_cpu import idle_cpu_markdown
from imbue.minds.smoke_tests.idle_cpu import idle_cpu_measurement
from imbue.minds.smoke_tests.idle_cpu import measurement_pids
from imbue.minds.smoke_tests.idle_cpu import parse_idle_cpu_walks
from imbue.minds.smoke_tests.idle_cpu import workspace_cores
from imbue.minds.smoke_tests.primitives import SmokeIdleCpuError


def _process(pid: int, ppid: int, ticks: int, command: str) -> IdleCpuProcess:
    return IdleCpuProcess(
        pid=PositiveInt(pid), ppid=NonNegativeInt(ppid), ticks=NonNegativeInt(ticks), command=command
    )


def _with_ticks(process: IdleCpuProcess, ticks: int) -> IdleCpuProcess:
    return _process(process.pid, process.ppid, ticks, process.command)


# init, sshd, the exec's session and shell, the measuring program, and two services.
_INIT = _process(1, 0, 50, "tini")
_SSHD = _process(27, 1, 100, "sshd -D")
_SESSION = _process(400, 27, 1_000, "sshd-session: root@notty")
_SHELL = _process(401, 400, 10, "sh -c ...")
_PROGRAM = _process(402, 401, 5, "python3 - /proc")
_CHAT = _process(70, 1, 2_000, "chat-app")
_CRON = _process(71, 1, 300, "cron -f")


def _walks(before: tuple[IdleCpuProcess, ...], after: tuple[IdleCpuProcess, ...], cpu_max: str | None) -> IdleCpuWalks:
    return IdleCpuWalks(
        clk_tck=PositiveInt(100),
        cpu_count=PositiveInt(2),
        cpu_max=cpu_max,
        self_pid=PositiveInt(402),
        elapsed_seconds=PositiveFloat(100.0),
        before=before,
        after=after,
    )


def test_the_measurement_s_own_chain_stops_at_the_first_child_of_init() -> None:
    processes = (_INIT, _SSHD, _SESSION, _SHELL, _PROGRAM, _CHAT)

    assert measurement_pids(processes, 402) == frozenset({400, 401, 402})


def test_a_program_entered_from_outside_the_container_leaves_out_only_its_own_chain() -> None:
    processes = (_INIT, _process(500, 0, 3, "bash -c"), _process(501, 500, 2, "python3 -"))

    assert measurement_pids(processes, 501) == frozenset({501})


@pytest.mark.parametrize(
    ("cpu_count", "cpu_max", "expected"),
    [
        (9, None, 9),
        (16, "200000 100000", 2),
        (16, "150000 100000", 2),
        (4, "max 100000", 4),
        (4, "garbage", 4),
    ],
)
def test_the_workspace_s_cores_follow_its_quota_when_it_has_one(
    cpu_count: int, cpu_max: str | None, expected: int
) -> None:
    assert workspace_cores(cpu_count, cpu_max) == expected


def test_usage_is_the_busy_ticks_over_capacity_without_the_measurement_s_own() -> None:
    before = (_INIT, _SSHD, _SESSION, _SHELL, _PROGRAM, _CHAT, _CRON)
    after = (
        _INIT,
        _SSHD,
        _with_ticks(_SESSION, 9_000),
        _SHELL,
        _with_ticks(_PROGRAM, 5_000),
        _with_ticks(_CHAT, 2_400),
        _with_ticks(_CRON, 400),
    )

    measurement = idle_cpu_measurement(_walks(before, after, None))

    # 500 busy ticks of 100 ticks/s * 100 s * 2 cores.
    assert measurement.usage == pytest.approx(0.025)
    assert measurement.cores == 2
    assert [(share.pid, share.command) for share in measurement.top_processes] == [(70, "chat-app"), (71, "cron -f")]
    assert measurement.top_processes[0].share == pytest.approx(0.02)


def test_a_process_that_exits_mid_window_counts_once_through_its_parent() -> None:
    worker = _process(80, 70, 40, "worker")
    before = (_INIT, _PROGRAM, _CHAT, worker)
    # The worker ran 60 more ticks before exiting; the chat app reaped it, so its children's time grew by 100.
    after = (_INIT, _PROGRAM, _with_ticks(_CHAT, 2_100))

    measurement = idle_cpu_measurement(_walks(before, after, None))

    assert measurement.usage == pytest.approx(60 / 20_000)
    assert [(share.pid, share.share) for share in measurement.top_processes] == [(70, pytest.approx(60 / 20_000))]


def test_a_process_from_outside_the_container_that_exits_mid_window_does_not_lower_usage() -> None:
    visitor = _process(90, 0, 500, "bash -c status")
    before = (_INIT, _PROGRAM, _CHAT, visitor)
    after = (_INIT, _PROGRAM, _with_ticks(_CHAT, 2_100))

    measurement = idle_cpu_measurement(_walks(before, after, None))

    assert measurement.usage == pytest.approx(100 / 20_000)


def test_unreadable_walks_raise_the_idle_cpu_error() -> None:
    with pytest.raises(SmokeIdleCpuError, match="cannot be read"):
        parse_idle_cpu_walks('{"clk_tck": 100}')


def test_the_summary_names_the_usage_the_limit_and_each_busy_process() -> None:
    after = (_INIT, _PROGRAM, _with_ticks(_CHAT, 3_000))

    summary = idle_cpu_markdown(idle_cpu_measurement(_walks((_INIT, _PROGRAM, _CHAT), after, None)))

    assert "0.10 cores (5.00% of the workspace's 2) over 100s at rest (the limit is 0.30 cores)." in summary
    assert "| 0.100 | 70 | `chat-app` |" in summary


@pytest.mark.parametrize(("cpu_max", "cores"), [("100000 100000", 1), (None, 2), ("400000 100000", 4)])
def test_the_cores_in_use_are_the_same_however_many_cores_the_workspace_has(cpu_max: str | None, cores: int) -> None:
    after = (_INIT, _PROGRAM, _with_ticks(_CHAT, 3_000))

    measurement = idle_cpu_measurement(_walks((_INIT, _PROGRAM, _CHAT), after, cpu_max))

    assert measurement.cores == cores
    # 1000 busy ticks at 100 ticks/s over 100 s.
    assert idle_cpu_cores_in_use(measurement) == pytest.approx(0.1)
