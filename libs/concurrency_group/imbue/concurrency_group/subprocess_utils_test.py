import errno
import gc
import os
import signal
import subprocess
import sys
import time
import warnings
from io import BytesIO
from threading import Event
from typing import Callable
from typing import Final
from typing import IO
from typing import cast

import pytest
from pydantic import PrivateAttr

from imbue.concurrency_group.errors import ProcessError
from imbue.concurrency_group.errors import ProcessTimeoutError
from imbue.concurrency_group.event_utils import ShutdownEvent
from imbue.concurrency_group.subprocess_utils import FinishedProcess
from imbue.concurrency_group.subprocess_utils import OutputGatherer
from imbue.concurrency_group.subprocess_utils import PartialOutputContainer
from imbue.concurrency_group.subprocess_utils import _POST_KILL_DRAIN_TIMEOUT_SECONDS
from imbue.concurrency_group.subprocess_utils import _is_timeout
from imbue.concurrency_group.subprocess_utils import _send_shutdown_signal
from imbue.concurrency_group.subprocess_utils import _shutdown_popen
from imbue.concurrency_group.subprocess_utils import _start_exit_waiter
from imbue.concurrency_group.subprocess_utils import _write_and_close_child_stdin
from imbue.concurrency_group.subprocess_utils import run_local_command_modern_version
from imbue.concurrency_group.test_utils import LONG_SLEEP_SECONDS
from imbue.concurrency_group.test_utils import is_process_with_marker_running
from imbue.concurrency_group.test_utils import make_idle_child_script
from imbue.concurrency_group.test_utils import poll_until


def test_check_raises_process_timeout_error_when_timed_out() -> None:
    process = FinishedProcess(
        returncode=None,
        stdout="some output",
        stderr="some error",
        command=("sleep", "100"),
        is_timed_out=True,
        is_output_already_logged=False,
    )

    with pytest.raises(ProcessTimeoutError) as exc_info:
        process.check()

    assert exc_info.value.command == ("sleep", "100")
    assert exc_info.value.stdout == "some output"
    assert exc_info.value.stderr == "some error"


def test_check_raises_process_error_when_nonzero_exit() -> None:
    process = FinishedProcess(
        returncode=42,
        stdout="stdout content",
        stderr="stderr content",
        command=("test_cmd", "arg1"),
        is_timed_out=False,
        is_output_already_logged=False,
    )

    with pytest.raises(ProcessError) as exc_info:
        process.check()

    assert exc_info.value.returncode == 42
    assert exc_info.value.command == ("test_cmd", "arg1")
    assert exc_info.value.stdout == "stdout content"
    assert exc_info.value.stderr == "stderr content"


def test_check_propagates_display_name_and_hides_secret_command() -> None:
    """A ``FinishedProcess`` carrying a ``display_name`` raises a ProcessError that renders
    the name -- not the raw argv -- so a secret argument value stays out of the message,
    while ``.command`` keeps the real argv."""
    process = FinishedProcess(
        returncode=1,
        stdout="",
        stderr="boom",
        command=("modal", "secret", "create", "NAME=s3cr3t-value"),
        is_timed_out=False,
        is_output_already_logged=False,
        display_name="modal secret create NAME=***",
    )

    with pytest.raises(ProcessError) as exc_info:
        process.check()

    assert "s3cr3t-value" not in str(exc_info.value)
    assert exc_info.value.display_command == "modal secret create NAME=***"
    assert exc_info.value.command == ("modal", "secret", "create", "NAME=s3cr3t-value")


def test_check_returns_self_on_success() -> None:
    process = FinishedProcess(
        returncode=0,
        stdout="success output",
        stderr="",
        command=("echo", "hello"),
        is_timed_out=False,
        is_output_already_logged=False,
    )

    result = process.check()

    assert result is process


def test_check_timeout_takes_precedence_over_nonzero_exit() -> None:
    process = FinishedProcess(
        returncode=1,
        stdout="",
        stderr="",
        command=("cmd",),
        is_timed_out=True,
        is_output_already_logged=True,
    )

    with pytest.raises(ProcessTimeoutError):
        process.check()


def test_check_preserves_is_output_already_logged_in_error() -> None:
    process = FinishedProcess(
        returncode=1,
        stdout="",
        stderr="",
        command=("cmd",),
        is_timed_out=False,
        is_output_already_logged=True,
    )

    with pytest.raises(ProcessError) as exc_info:
        process.check()

    assert exc_info.value.is_output_already_logged is True


def test_write_accumulates_output_in_buffer() -> None:
    container = PartialOutputContainer()

    container.write(b"hello ")
    container.write(b"world")

    assert container.get_complete_output() == b"hello world"


def test_write_calls_callback_on_complete_line_ending_with_newline() -> None:
    received_lines: list[str] = []
    container = PartialOutputContainer(on_complete_line=received_lines.append)

    container.write(b"complete line\n")

    assert received_lines == ["complete line\n"]


def test_write_calls_callback_on_complete_line_ending_with_carriage_return() -> None:
    received_lines: list[str] = []
    container = PartialOutputContainer(on_complete_line=received_lines.append)

    container.write(b"complete line\r")

    assert received_lines == ["complete line\r"]


def test_write_does_not_call_callback_for_incomplete_line() -> None:
    received_lines: list[str] = []
    container = PartialOutputContainer(on_complete_line=received_lines.append)

    container.write(b"incomplete line without newline")

    assert received_lines == []
    assert container.in_progress_line == bytearray(b"incomplete line without newline")


def test_write_accumulates_partial_line_across_writes() -> None:
    received_lines: list[str] = []
    container = PartialOutputContainer(on_complete_line=received_lines.append)

    container.write(b"first ")
    container.write(b"part ")
    container.write(b"final\n")

    assert received_lines == ["first part final\n"]


def test_write_handles_multiple_lines_in_single_write() -> None:
    received_lines: list[str] = []
    container = PartialOutputContainer(on_complete_line=received_lines.append)

    container.write(b"line1\nline2\nline3\n")

    assert received_lines == ["line1\n", "line2\n", "line3\n"]


def test_write_handles_mixed_complete_and_incomplete_lines() -> None:
    received_lines: list[str] = []
    container = PartialOutputContainer(on_complete_line=received_lines.append)

    container.write(b"complete\nincomplete")

    assert received_lines == ["complete\n"]
    assert container.in_progress_line == bytearray(b"incomplete")


def test_write_handles_empty_bytes() -> None:
    received_lines: list[str] = []
    container = PartialOutputContainer(on_complete_line=received_lines.append)

    container.write(b"")

    assert received_lines == []
    assert container.get_complete_output() == b""


def test_write_with_no_callback_just_accumulates() -> None:
    container = PartialOutputContainer(on_complete_line=None)

    container.write(b"line1\nline2\n")

    assert container.get_complete_output() == b"line1\nline2\n"


def test_write_handles_utf8_characters() -> None:
    received_lines: list[str] = []
    container = PartialOutputContainer(on_complete_line=received_lines.append)

    container.write("unicode: \u00e9\u00e8\u00ea\n".encode("utf-8"))

    assert received_lines == ["unicode: \u00e9\u00e8\u00ea\n"]


def test_write_handles_invalid_utf8_with_replacement() -> None:
    received_lines: list[str] = []
    container = PartialOutputContainer(on_complete_line=received_lines.append)

    container.write(b"invalid: \xff\xfe\n")

    assert len(received_lines) == 1
    assert "invalid:" in received_lines[0]


def test_is_timeout_returns_false_when_timeout_is_none() -> None:
    assert _is_timeout(None) is False


def test_is_timeout_returns_true_when_time_has_passed() -> None:
    past_time = time.monotonic() - 10.0
    assert _is_timeout(past_time) is True


def test_is_timeout_returns_false_when_time_has_not_passed() -> None:
    future_time = time.monotonic() + 100.0
    assert _is_timeout(future_time) is False


def test_is_timeout_reads_the_clock_a_suspended_machine_does_not_advance() -> None:
    """The deadline is monotonic, so time the machine was suspended for is not spent.

    A process cannot notice its own deadline while it is frozen, so a wall-clock
    deadline hands the whole budget to a sleep: two fifteen-minute suspends burn
    a twenty-one minute cap in a couple of hundred seconds of running time, and
    the command is killed and reported as timed out at the wake. Only a
    monotonic reading answers False for a monotonic deadline still in the
    future -- wall clock is epoch seconds, far past any uptime reading, so it
    would call this one expired.
    """
    assert _is_timeout(time.monotonic() + 100.0) is False


def _do_nothing() -> None:
    pass


def test_shutdown_popen_terminates_with_sigterm_and_returns_signal_returncode() -> None:
    # A process that dies cleanly on SIGTERM must be reaped within the shutdown timeout, and
    # _shutdown_popen must return its signal-based returncode (negative SIGTERM on POSIX) rather than
    # escalating to SIGKILL. Asserting the exact signal (not merely "not None") pins down that the
    # graceful-terminate path was taken; the SIGKILL-escalation path is covered separately by
    # test_shutdown_popen_raises_when_process_cannot_be_killed below.
    process = subprocess.Popen(
        ["sleep", LONG_SLEEP_SECONDS],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    exited_event = _start_exit_waiter(process, on_exit=_do_nothing)

    returncode = _shutdown_popen(process, exited_event, shutdown_timeout_sec=5.0, reason="the test requested shutdown")

    assert returncode == -signal.SIGTERM
    assert process.poll() == -signal.SIGTERM


def test_shutdown_popen_signals_only_the_child_when_it_is_not_its_own_process_group() -> None:
    # A child spawned into the caller's process group -- the opt-out for a command that must
    # keep the user's terminal -- is signalled by pid alone: signalling the group would take
    # down everything else in it, this test process included. The bystander shares the group
    # and must come through untouched.
    process = subprocess.Popen(
        ["sleep", LONG_SLEEP_SECONDS],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    bystander = subprocess.Popen(
        ["sleep", LONG_SLEEP_SECONDS],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    exited_event = _start_exit_waiter(process, on_exit=_do_nothing)

    try:
        returncode = _shutdown_popen(
            process,
            exited_event,
            shutdown_timeout_sec=5.0,
            reason="the test requested shutdown",
            is_own_process_group=False,
        )

        assert returncode == -signal.SIGTERM
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait(timeout=5)


def test_shutdown_popen_reaps_already_exited_process_with_its_own_exit_code() -> None:
    # A process that finished before the shutdown request must be reaped with its own
    # exit code rather than reported as SIGTERMed: single-use workers routinely exit
    # on their own right before the parent's cleanup reaches them. The group is still
    # swept, since a child that exits on its own can leave descendants behind; here it
    # is empty, so the sweep is a no-op rather than an error.
    process = subprocess.Popen(
        ["true"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    exited_event = _start_exit_waiter(process, on_exit=_do_nothing)
    assert exited_event.wait(timeout=5.0)

    returncode = _shutdown_popen(
        process,
        exited_event,
        shutdown_timeout_sec=5.0,
        reason="the test requested shutdown",
        is_own_process_group=True,
    )

    assert returncode == 0


# Tokens unique to these tests, carried in the grandchildren's argv so ``pgrep`` finds only them.
_SIGTERM_IGNORING_GRANDCHILD_MARKER: Final[str] = "sigterm-ignoring-grandchild-36311"
_ORPHANED_GRANDCHILD_COMMAND: Final[str] = "sleep 36312"


def _spawn_session_leader(script: str) -> subprocess.Popen[bytes]:
    """Start ``sh -c script`` as the leader of a session of its own, the way the runner spawns every child."""
    return subprocess.Popen(
        ["sh", "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def test_shutdown_popen_kills_what_a_child_that_exits_on_sigterm_left_in_its_process_group() -> None:
    # A child that exits on SIGTERM takes nothing it spawned with it, so its group is
    # SIGKILLed after the exit as well. This grandchild ignores SIGTERM and says so once
    # it does, so only that sweep can end it and the test cannot pass by racing its startup.
    grandchild = (
        f"{sys.executable} -c 'import signal, sys; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f'sys.stdout.write("ready\\n"); sys.stdout.flush(); signal.pause()\' {_SIGTERM_IGNORING_GRANDCHILD_MARKER}'
    )
    process = _spawn_session_leader(f"{grandchild} & wait")
    exited_event = _start_exit_waiter(process, on_exit=_do_nothing)
    try:
        assert process.stdout is not None
        assert process.stdout.readline() == b"ready\n"

        returncode = _shutdown_popen(
            process,
            exited_event,
            shutdown_timeout_sec=5.0,
            reason="the test requested shutdown",
            is_own_process_group=True,
        )

        assert returncode == -signal.SIGTERM
        assert poll_until(lambda: not is_process_with_marker_running(_SIGTERM_IGNORING_GRANDCHILD_MARKER))
    finally:
        _send_shutdown_signal(process, signal.SIGKILL, is_own_process_group=True)


def test_shutdown_popen_kills_what_an_already_exited_child_left_in_its_process_group() -> None:
    # The commonest leak: a wrapper that starts work in the background and exits at once.
    # Its exit is reaped with its own code, and the group it led is swept all the same.
    process = _spawn_session_leader(f"{_ORPHANED_GRANDCHILD_COMMAND} &")
    exited_event = _start_exit_waiter(process, on_exit=_do_nothing)
    try:
        assert exited_event.wait(timeout=5.0)
        assert is_process_with_marker_running(_ORPHANED_GRANDCHILD_COMMAND)

        returncode = _shutdown_popen(
            process,
            exited_event,
            shutdown_timeout_sec=5.0,
            reason="the test requested shutdown",
            is_own_process_group=True,
        )

        assert returncode == 0
        assert poll_until(lambda: not is_process_with_marker_running(_ORPHANED_GRANDCHILD_COMMAND))
    finally:
        _send_shutdown_signal(process, signal.SIGKILL, is_own_process_group=True)


class _SignalRefusingPopen(subprocess.Popen[bytes]):
    """A real child whose every signal is refused with EPERM, as macOS does for a child in the middle of exiting.

    Linux never refuses a signal to a same-user child, so the refusal is
    raised here directly; ``on_refused_signal`` stands in for whatever the
    child does on its own while the signal is being refused.
    """

    def __init__(self, args: list[str], on_refused_signal: Callable[["_SignalRefusingPopen"], None]) -> None:
        super().__init__(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self._on_refused_signal = on_refused_signal

    def send_signal(self, sig: int) -> None:
        self._on_refused_signal(self)
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))


def _close_stdin(process: _SignalRefusingPopen) -> None:
    assert process.stdin is not None
    process.stdin.close()


def test_shutdown_popen_reaps_a_child_that_exits_while_refusing_sigterm() -> None:
    # A child that is already on its way out can refuse SIGTERM with EPERM; its own
    # exit must still be reaped and its exit code returned. Closing ``cat``'s stdin
    # makes it exit 0 while the signal is being refused.
    process = _SignalRefusingPopen(["cat"], on_refused_signal=_close_stdin)
    exited_event = _start_exit_waiter(process, on_exit=_do_nothing)

    returncode = _shutdown_popen(process, exited_event, shutdown_timeout_sec=5.0, reason="the test requested shutdown")

    assert returncode == 0


def _ignore_refused_signal(process: _SignalRefusingPopen) -> None:
    pass


def test_shutdown_popen_reports_a_child_that_refuses_every_signal_as_unkilled() -> None:
    # A child that refuses both SIGTERM and SIGKILL and never exits must come
    # back as unkilled (None) through the existing "didn't die" path, rather
    # than the refusal escaping as an exception out of the shutdown.
    process = _SignalRefusingPopen(["sleep", LONG_SLEEP_SECONDS], on_refused_signal=_ignore_refused_signal)
    exited_event = _start_exit_waiter(process, on_exit=_do_nothing)
    try:
        returncode = _shutdown_popen(
            process, exited_event, shutdown_timeout_sec=0.1, reason="the test requested shutdown"
        )

        assert returncode is None
        assert not exited_event.is_set()
    finally:
        subprocess.Popen.send_signal(process, signal.SIGKILL)
        assert exited_event.wait(timeout=5.0)


_TRAP_ARMED_LINE: Final[str] = "trap-armed"
_DYING_WORDS_LINE: Final[str] = "dying-words"

# The trap is armed before the line that announces it, so a TERM sent in response to that
# line always reaches an armed handler. sh defers a trap that arrives while it is blocked
# in ``wait`` until the waited child exits, so this one waits in short foreground sleeps
# instead, after each of which sh runs a pending trap.
_CHILD_THAT_ANNOUNCES_ITS_TRAP: Final[str] = (
    f"trap 'echo {_DYING_WORDS_LINE}; exit 1' TERM; echo {_TRAP_ARMED_LINE}; while :; do sleep 0.05; done"
)

# Real time never reaches this deadline: the clock it is measured against moves only when
# the test moves it, so the test never waits for it and its length does not matter.
_POSED_TIMEOUT_SECONDS: Final[float] = 30.0
_PAST_THE_POSED_DEADLINE_SECONDS: Final[float] = _POSED_TIMEOUT_SECONDS + 1.0


class _PosableMonotonicClock:
    """A monotonic reading that advances only when the test advances it.

    Lets a test say *when* a command's deadline expires, instead of betting that
    the child reaches the state under test before a real deadline arrives.
    """

    def __init__(self) -> None:
        self.seconds = 1000.0

    def __call__(self) -> float:
        return self.seconds

    def advance(self, seconds: float) -> None:
        self.seconds += seconds


def test_timed_out_process_dying_words_are_captured() -> None:
    """Output written while the child handles its shutdown signal reaches the result.

    A timeout kill's final output is the tail that diagnoses where the command
    was stuck, and it is written after the read loop has stopped gathering --
    only the post-kill drain picks it up.

    The deadline is stamped at spawn and nothing orders the child's startup against
    it, so a real deadline has to be won: the TERM can reach a child that has not
    armed its trap yet, which then dies on the default disposition having printed
    nothing. Posing the clock supplies the missing order -- the deadline expires
    only once the child's own output says the trap is armed -- so this holds for
    any deadline, however short.
    """
    clock = _PosableMonotonicClock()

    def expire_the_deadline_once_the_trap_is_armed(line: str, is_stdout: bool) -> None:
        if _TRAP_ARMED_LINE in line:
            clock.advance(seconds=_PAST_THE_POSED_DEADLINE_SECONDS)

    finished = run_local_command_modern_version(
        ["sh", "-c", _CHILD_THAT_ANNOUNCES_ITS_TRAP],
        is_checked=False,
        timeout=_POSED_TIMEOUT_SECONDS,
        trace_output=True,
        trace_on_line_callback=expire_the_deadline_once_the_trap_is_armed,
        monotonic_fn=clock,
    )

    assert finished.is_timed_out
    assert _TRAP_ARMED_LINE in finished.stdout
    assert _DYING_WORDS_LINE in finished.stdout


def test_shutdown_killed_process_dying_words_are_captured() -> None:
    """Output written while the child handles a shutdown-requested kill also reaches the result.

    The post-kill drain must ignore the shutdown event: it is set in exactly
    this case, and the mid-loop gathers stop once it is set, so only the drain
    can pick up what the child printed while dying. The shutdown is requested
    from the output callback on the child's own trap-armed line, so the TERM
    always reaches an armed handler.
    """
    shutdown_event = ShutdownEvent.build_root()

    def request_shutdown_once_trap_is_armed(line: str, is_stdout: bool) -> None:
        if _TRAP_ARMED_LINE in line:
            shutdown_event.set()

    finished = run_local_command_modern_version(
        ["sh", "-c", _CHILD_THAT_ANNOUNCES_ITS_TRAP],
        is_checked=False,
        shutdown_event=shutdown_event,
        trace_output=True,
        trace_on_line_callback=request_shutdown_once_trap_is_armed,
    )
    assert not finished.is_timed_out
    assert _TRAP_ARMED_LINE in finished.stdout
    assert _DYING_WORDS_LINE in finished.stdout


class _EndlessStream:
    """Pipe stand-in that always has another full chunk ready, like a live writer would."""

    def read(self, size: int) -> bytes:
        return b"x" * size


def test_post_kill_drain_gives_up_on_a_stream_that_never_runs_dry() -> None:
    """The post-kill drain is bounded even when the pipes keep yielding.

    Only the direct child is signalled, so a grandchild that inherited the pipes
    can keep the write ends open and keep writing. The drain has no shutdown
    short-circuit to fall back on, so without its own deadline it would never
    return and the kill path -- the one place a hang is least acceptable --
    would hang.
    """
    gatherer = OutputGatherer(
        stdout=cast(IO[bytes], _EndlessStream()),
        stderr=cast(IO[bytes], _EndlessStream()),
        stdout_container=PartialOutputContainer(is_output_accumulated=False),
        stderr_container=PartialOutputContainer(is_output_accumulated=False),
        shutdown_event=Event(),
    )

    started_at = time.monotonic()
    gatherer.gather_output(is_draining_after_exit=True)
    elapsed = time.monotonic() - started_at

    assert elapsed >= _POST_KILL_DRAIN_TIMEOUT_SECONDS
    assert elapsed < _POST_KILL_DRAIN_TIMEOUT_SECONDS + 10.0


def test_gather_output_reads_from_stdout_and_stderr() -> None:
    stdout_data = b"stdout content\n"
    stderr_data = b"stderr content\n"

    stdout_io = BytesIO(stdout_data)
    stderr_io = BytesIO(stderr_data)

    stdout_container = PartialOutputContainer()
    stderr_container = PartialOutputContainer()
    shutdown_event = Event()

    gatherer = OutputGatherer(
        stdout=stdout_io,
        stderr=stderr_io,
        stdout_container=stdout_container,
        stderr_container=stderr_container,
        shutdown_event=shutdown_event,
    )

    gatherer.gather_output()

    stdout_output, stderr_output = gatherer.get_output()
    assert stdout_output == stdout_data
    assert stderr_output == stderr_data


def test_gather_output_stops_when_shutdown_event_is_set() -> None:
    class InfiniteReader:
        """A reader that returns data forever until stopped."""

        def __init__(self) -> None:
            self.read_count = 0

        def read(self, size: int) -> bytes:
            self.read_count += 1
            if self.read_count > 100:
                return b""
            return b"x" * 10

    stdout_reader = InfiniteReader()
    stderr_reader = InfiniteReader()

    stdout_container = PartialOutputContainer()
    stderr_container = PartialOutputContainer()
    shutdown_event = Event()
    shutdown_event.set()

    gatherer = OutputGatherer(
        stdout=stdout_reader,  # ty: ignore[invalid-argument-type]
        stderr=stderr_reader,  # ty: ignore[invalid-argument-type]
        stdout_container=stdout_container,
        stderr_container=stderr_container,
        shutdown_event=shutdown_event,
    )

    gatherer.gather_output()

    assert stdout_reader.read_count == 0


def test_get_incomplete_lines_returns_partial_content() -> None:
    stdout_io = BytesIO(b"complete\nincomplete_stdout")
    stderr_io = BytesIO(b"done\nincomplete_stderr")

    stdout_container = PartialOutputContainer(on_complete_line=lambda _: None)
    stderr_container = PartialOutputContainer(on_complete_line=lambda _: None)
    shutdown_event = Event()

    gatherer = OutputGatherer(
        stdout=stdout_io,
        stderr=stderr_io,
        stdout_container=stdout_container,
        stderr_container=stderr_container,
        shutdown_event=shutdown_event,
    )

    gatherer.gather_output()

    incomplete_stdout, incomplete_stderr = gatherer.get_incomplete_lines()
    assert incomplete_stdout == "incomplete_stdout"
    assert incomplete_stderr == "incomplete_stderr"


def test_gather_output_handles_none_reads() -> None:
    class NoneReader:
        """A reader that returns None (non-blocking with no data)."""

        def read(self, size: int) -> bytes | None:
            return None

    stdout_reader = NoneReader()
    stderr_reader = NoneReader()

    stdout_container = PartialOutputContainer()
    stderr_container = PartialOutputContainer()
    shutdown_event = Event()

    gatherer = OutputGatherer(
        stdout=stdout_reader,  # ty: ignore[invalid-argument-type]
        stderr=stderr_reader,  # ty: ignore[invalid-argument-type]
        stdout_container=stdout_container,
        stderr_container=stderr_container,
        shutdown_event=shutdown_event,
    )

    gatherer.gather_output()

    stdout_output, stderr_output = gatherer.get_output()
    assert stdout_output == b""
    assert stderr_output == b""


def test_run_local_command_closes_subprocess_pipes() -> None:
    """Verify stdout/stderr pipes are closed after command completes, not left for GC."""
    gc.collect()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        run_local_command_modern_version(["echo", "hello"])
        gc.collect()

    resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
    assert resource_warnings == [], (
        f"Subprocess pipes not closed explicitly; got {len(resource_warnings)} ResourceWarning(s): "
        + ", ".join(str(w.message) for w in resource_warnings)
    )


def test_run_local_command_returns_when_the_child_exits_while_a_grandchild_holds_its_pipes() -> None:
    # The grandchild inherits the output pipes, so they never reach end-of-file
    # while it lives: only the child's own exit can end the command.
    finished = run_local_command_modern_version(
        ["sh", "-c", f"sleep {LONG_SLEEP_SECONDS} & echo $!"],
        is_checked=False,
        timeout=30.0,
    )
    os.kill(int(finished.stdout.strip()), signal.SIGKILL)

    assert finished.is_timed_out is False
    assert finished.returncode == 0


def test_run_local_command_returns_the_exit_code_of_a_child_that_closed_its_pipes() -> None:
    finished = run_local_command_modern_version(
        ["sh", "-c", "exec >&- 2>&-; sleep 0.3; exit 7"],
        is_checked=False,
        timeout=30.0,
    )

    assert finished.is_timed_out is False
    assert finished.returncode == 7


def test_run_local_command_reports_a_child_that_exits_without_reading_its_stdin() -> None:
    # A payload larger than any pipe buffer is still being written when the child
    # closes its stdin. macOS fails that write with a broken pipe; Linux usually
    # returns the partial count instead, so
    # test_writing_stdin_that_no_process_reads_any_more_still_closes_it pins the broken pipe there.
    finished = run_local_command_modern_version(
        ["sh", "-c", "exec <&-; echo 'Not logged in' >&2; exit 1"],
        is_checked=False,
        timeout=30.0,
        stdin_bytes=b"x" * (1024 * 1024),
    )

    assert finished.returncode == 1
    assert finished.stderr == "Not logged in\n"


def test_writing_stdin_that_no_process_reads_any_more_still_closes_it() -> None:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    child_stdin = os.fdopen(write_fd, "wb", buffering=0)

    _write_and_close_child_stdin(child_stdin, b"prompt")

    assert child_stdin.closed


# An idle child's whole lifetime: long enough for a reintroduced timer to fire
# repeatedly inside it, short enough to keep this a unit test, and unusual enough
# not to collide with other tests' sleeps.
_IDLE_CHILD_LIFETIME_SECONDS: Final[str] = "0.53"
# A healthy run measures six or nine consultations -- two or three passes of the
# loop -- and the same count whether the child idles for half a second or for two,
# since the loop wakes for the child's exit and nothing else. The bound trips on a
# timer with a period under about 70ms (measured: a 60ms poll reaches 36, an 80ms
# poll only 27), and the 10ms poll this loop replaced reaches 159.
_MAX_SHUTDOWN_EVENT_CONSULTATIONS_WHILE_IDLE: Final[int] = 30


class _CountingShutdownEvent(ShutdownEvent):
    """A real ShutdownEvent that records how often it was consulted.

    The read loop consults it a fixed number of times per pass, so the count rises
    with the number of times the loop woke.
    """

    _consultation_count: int = PrivateAttr(default=0)

    @property
    def consultation_count(self) -> int:
        return self._consultation_count

    def is_set(self) -> bool:
        self._consultation_count += 1
        return super().is_set()

    def wait(self, timeout: float | None = None) -> bool:
        self._consultation_count += 1
        return super().wait(timeout)


@pytest.mark.parametrize(
    "is_closing_its_pipes",
    [
        pytest.param(False, id="child_keeps_its_pipes_open"),
        pytest.param(True, id="child_closed_its_pipes"),
    ],
)
def test_run_local_command_does_not_wake_while_its_child_sits_idle(is_closing_its_pipes: bool) -> None:
    """The read loop must block until the child speaks, exits, or shutdown is requested.

    Waking on a timer instead is the regression this loop was written to remove: a
    poll per child per 10ms was most of what a handful of idle background processes
    cost. ``test_waiting_on_idle_background_processes_uses_almost_no_cpu`` bounds that
    cost end to end but cannot resolve it finely; counting the loop's wakeups pins the
    property exactly.
    """
    shutdown_event = _CountingShutdownEvent()

    finished = run_local_command_modern_version(
        ["sh", "-c", make_idle_child_script(_IDLE_CHILD_LIFETIME_SECONDS, is_closing_its_pipes=is_closing_its_pipes)],
        is_checked=False,
        shutdown_event=shutdown_event,
    )

    assert finished.returncode == 0
    assert shutdown_event.consultation_count >= 1, (
        "the read loop never consulted its shutdown event, so this test can no longer see its wakeups"
    )
    assert shutdown_event.consultation_count <= _MAX_SHUTDOWN_EVENT_CONSULTATIONS_WHILE_IDLE, (
        f"the read loop woke {shutdown_event.consultation_count} times (counted as shutdown-event "
        f"consultations) while waiting {_IDLE_CHILD_LIFETIME_SECONDS}s on a child that did nothing"
    )


def test_timeout_of_an_own_process_group_leader_kills_what_it_forked() -> None:
    """A grandchild shares the leader's group, so the timeout's signal reaches it too."""
    marker = "sleep 36293"

    result = run_local_command_modern_version(
        ["sh", "-c", f"{marker} & wait"],
        is_checked=False,
        timeout=0.5,
        shutdown_timeout_sec=1.0,
        is_own_process_group=True,
    )

    assert result.is_timed_out
    assert not is_process_with_marker_running(marker)
