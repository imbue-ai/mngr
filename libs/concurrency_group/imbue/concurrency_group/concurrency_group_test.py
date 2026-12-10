import contextlib
import os
import signal
import subprocess
import sys
from pathlib import Path
from threading import Event
from typing import Any
from typing import Final

import pytest

from imbue.concurrency_group.concurrency_group import AncestorConcurrentFailure
from imbue.concurrency_group.concurrency_group import ChildConcurrencyGroupDidNotExitError
from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroupState
from imbue.concurrency_group.concurrency_group import ConcurrentShutdownError
from imbue.concurrency_group.concurrency_group import InvalidConcurrencyGroupStateError
from imbue.concurrency_group.concurrency_group import StrandTimedOutError
from imbue.concurrency_group.errors import ProcessError
from imbue.concurrency_group.event_utils import ShutdownEvent
from imbue.concurrency_group.local_process import RunningProcess
from imbue.concurrency_group.subprocess_utils import FinishedProcess
from imbue.concurrency_group.test_utils import IdleChildrenCpuMeasurement
from imbue.concurrency_group.test_utils import LONG_SLEEP_SECONDS
from imbue.concurrency_group.test_utils import make_idle_child_script
from imbue.concurrency_group.test_utils import poll_until
from imbue.concurrency_group.thread_utils import ObservableThread

TINY_SLEEP = 0.001
SMALL_SLEEP = 0.05


class _IntentionalTestError(Exception):
    """Raised intentionally by test threads to simulate failures."""


def _raise_intentional_error() -> None:
    raise _IntentionalTestError("intentional test failure")


def _signal_then_raise_intentional_error(ran_event: Event) -> None:
    """Set ran_event (proving the thread reached this point) and then raise.

    Used by suppression/unchecked tests so they can confirm the failing thread actually executed and
    reached its raise, rather than passing vacuously when the thread never ran or never failed.
    """
    ran_event.set()
    raise _IntentionalTestError("intentional test failure")


# Process commands for tests: one that exits immediately, one that runs for a long time. The
# long-running command uses a globally-unique sleep duration (see LONG_SLEEP_SECONDS) so it cannot
# collide with unrelated processes.
INSTANT_SUCCESS_COMMAND: Final[tuple[str, ...]] = ("true",)
LONG_RUNNING_COMMAND: Final[tuple[str, ...]] = ("sleep", LONG_SLEEP_SECONDS)


def _block_and_return_1(release: Event) -> int:
    """Thread target that blocks until released, then returns 1."""
    release.wait(timeout=5.0)
    return 1


def test_concurrency_group_shortly_waits_for_threads_to_finish() -> None:
    release_event = Event()

    def _wait_for_event_and_return_1() -> int:
        release_event.wait(timeout=5.0)
        return 1

    with ConcurrencyGroup(name="outer") as cg:
        thread1 = cg.start_new_thread(target=_wait_for_event_and_return_1)
        thread2 = cg.start_new_thread(target=_wait_for_event_and_return_1)
        assert thread1.is_alive()
        assert thread2.is_alive()
        release_event.set()
    assert not thread1.is_alive()
    assert not thread2.is_alive()


def test_concurrency_group_shortly_waits_for_processes_to_finish(tmp_path: Path) -> None:
    signal_file = tmp_path / "go"
    # Each process polls for the signal file, then exits.
    poll_cmd = f"while [ ! -f {signal_file} ]; do sleep 0.01; done"
    with ConcurrencyGroup(name="outer") as cg:
        process1 = cg.run_process_in_background(["bash", "-c", poll_cmd])
        process2 = cg.run_process_in_background(["bash", "-c", poll_cmd])
        # Processes are blocked waiting for signal file -- guaranteed still running.
        assert process1.poll() is None
        assert process2.poll() is None
        # Signal the processes to exit.
        signal_file.write_text("done")
    # ConcurrencyGroup.__exit__ waits for processes to finish.
    assert process1.poll() is not None
    assert process2.poll() is not None


def test_concurrency_group_supports_running_process_to_completion() -> None:
    with ConcurrencyGroup(name="outer") as cg:
        process = cg.run_process_to_completion(INSTANT_SUCCESS_COMMAND)
    assert process.returncode == 0


def test_run_process_to_completion_name_keeps_secret_out_of_failure() -> None:
    """End-to-end: a ``name`` passed to ``run_process_to_completion`` masks a
    secret-bearing command in the raised ProcessError message, so it never reaches
    logs, while the real command still executes (non-zero exit is detected)."""
    with ConcurrencyGroup(name="outer") as cg:
        # ``run_process_to_completion`` checks the exit code itself and raises the
        # ProcessError inline (the process is not group-checked), so we catch it
        # here and the group still exits cleanly.
        with pytest.raises(ProcessError) as exc_info:
            cg.run_process_to_completion(
                ["bash", "-c", "exit 3", "--token=s3cr3t-value"],
                name="bash -c <redacted> --token=***",
            )

    assert "s3cr3t-value" not in str(exc_info.value)
    assert "--token=***" in str(exc_info.value)


def test_run_process_to_completion_hands_stdin_bytes_to_the_child() -> None:
    """``stdin_bytes`` is how a value reaches a command without appearing in its argv."""
    with ConcurrencyGroup(name="outer") as cg:
        process = cg.run_process_to_completion(["cat"], stdin_bytes=b"secret-7741\n")

    assert process.returncode == 0
    assert process.stdout == "secret-7741\n"


def test_run_process_to_completion_closes_stdin_so_a_reader_terminates() -> None:
    """The child must see EOF; otherwise a command that reads stdin would hang to its timeout."""
    with ConcurrencyGroup(name="outer") as cg:
        process = cg.run_process_to_completion(["cat"], timeout=30, stdin_bytes=b"")

    assert process.returncode == 0
    assert process.stdout == ""
    assert process.is_timed_out is False


def test_run_process_to_completion_leaves_stdin_empty_by_default() -> None:
    with ConcurrencyGroup(name="outer") as cg:
        process = cg.run_process_to_completion(["cat"], timeout=30)

    assert process.returncode == 0
    assert process.stdout == ""


def test_concurrency_group_supports_running_processes_with_on_output_callbacks() -> None:
    calls: list[tuple[str, bool]] = []

    def callback(line: str, is_stdout: bool) -> None:
        calls.append((line, is_stdout))

    with ConcurrencyGroup(name="outer") as cg:
        process = cg.run_process_to_completion(["echo", "foo"], on_output=callback)
    assert process.returncode == 0
    assert len(calls) == 1
    assert calls[0] == ("foo\n", True)


def test_concurrency_group_supports_running_running_local_process_in_background() -> None:
    with ConcurrencyGroup(name="outer") as cg:
        process = cg.run_process_in_background(INSTANT_SUCCESS_COMMAND)
        process.wait()
    assert process.poll() == 0


def test_concurrency_group_kills_a_background_process_that_outlives_its_shutdown_grace() -> None:
    seen_lines: list[str] = []
    with ConcurrencyGroup(name="outer") as cg:
        # SIGTERM is ignored across the exec, so only the SIGKILL that follows the grace can stop it.
        process = cg.run_process_in_background(
            ["bash", "-c", "trap '' TERM; echo trap-installed; exec sleep 58213"],
            is_checked_by_group=False,
            on_output=lambda line, is_stdout: seen_lines.append(line),
            shutdown_timeout_sec=0.2,
        )
        assert poll_until(lambda: len(seen_lines) > 0)
        process.terminate(force_kill_seconds=20.0)
    assert process.returncode == -signal.SIGKILL


def test_concurrency_group_raises_timeout_when_not_finished_in_time() -> None:
    # Never set -- thread stays blocked, guaranteeing the CG times out.
    blocked = Event()
    thread: ObservableThread | None = None
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with ConcurrencyGroup(name="outer", exit_timeout_seconds=SMALL_SLEEP) as cg:
            thread = cg.start_new_thread(target=blocked.wait)
    assert exception_info.value.only_exception_is_instance_of(StrandTimedOutError)
    assert thread is not None
    assert thread.is_alive()


def test_concurrency_group_does_not_raise_when_within_timeout() -> None:
    with ConcurrencyGroup(name="outer", exit_timeout_seconds=SMALL_SLEEP) as cg:
        thread = cg.start_new_thread(target=lambda: None)
    # The group joined the fast thread well within its exit timeout: the `with` block exited without
    # propagating a ConcurrencyExceptionGroup, and the thread is no longer alive. (We deliberately do
    # not assert a wall-clock upper bound on exit duration, which would be flaky under load.)
    assert not thread.is_alive()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_failed_threads_raise_when_probed() -> None:
    i = 0
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with ConcurrencyGroup(name="outer") as cg:
            cg.start_new_thread(target=_raise_intentional_error)
            cg.raise_if_any_strands_or_ancestors_failed_or_is_shutting_down()
            i += 1
    assert exception_info.value.only_exception_is_instance_of(_IntentionalTestError)
    assert i == 0


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_failed_threads_raise_when_exiting() -> None:
    i = 0
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with ConcurrencyGroup(name="outer") as cg:
            cg.start_new_thread(target=_raise_intentional_error)
            i += 1
    assert exception_info.value.only_exception_is_instance_of(_IntentionalTestError)
    assert i == 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_failed_threads_do_not_raise_when_suppressed() -> None:
    thread_ran = Event()
    with ConcurrencyGroup(name="outer") as cg:
        cg.start_new_thread(
            target=_signal_then_raise_intentional_error,
            args=(thread_ran,),
            suppressed_exceptions=(_IntentionalTestError,),
        )
        cg.raise_if_any_strands_or_ancestors_failed_or_is_shutting_down()
    # The group exited without raising even though the thread really ran and raised the suppressed
    # error -- asserting the thread executed prevents this test from passing vacuously.
    assert poll_until(thread_ran.is_set, timeout=5.0)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_failed_threads_do_not_raise_when_explicitly_unchecked() -> None:
    thread_ran = Event()
    with ConcurrencyGroup(name="outer") as cg:
        cg.start_new_thread(target=_signal_then_raise_intentional_error, args=(thread_ran,), is_checked=False)
        cg.raise_if_any_strands_or_ancestors_failed_or_is_shutting_down()
    # The group exited without raising even though the unchecked thread really ran and raised --
    # asserting the thread executed prevents this test from passing vacuously.
    assert poll_until(thread_ran.is_set, timeout=5.0)


def test_checked_failed_processes_raise_when_waited_for() -> None:
    i = 0
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with ConcurrencyGroup(name="outer") as cg:
            process = cg.run_process_in_background(["bash", "-c", "exit 1"], is_checked_by_group=True)
            process.wait()
            i += 1
        assert process.poll() == 1
    assert exception_info.value.only_exception_is_instance_of(ProcessError)
    assert i == 0


def test_checked_failed_processes_raise_when_probed() -> None:
    i = 0
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with ConcurrencyGroup(name="outer") as cg:
            process = cg.run_process_in_background(["bash", "-c", "exit 1"], is_checked_by_group=True)
            assert poll_until(lambda: process.poll() is not None, timeout=5.0)
            cg.raise_if_any_strands_or_ancestors_failed_or_is_shutting_down()
            i += 1
        assert process.poll() == 1
    assert exception_info.value.only_exception_is_instance_of(ProcessError)
    assert i == 0


def test_unchecked_failed_processes_do_not_raise() -> None:
    i = 0
    with ConcurrencyGroup(name="outer") as cg:
        process = cg.run_process_in_background(["bash", "-c", "exit 1"], is_checked_by_group=False)
        process.wait()
        cg.raise_if_any_strands_or_ancestors_failed_or_is_shutting_down()
        i += 1
    assert process.poll() == 1
    assert i == 1


def test_failed_background_processes_raise_by_default() -> None:
    """Pins down that is_checked_by_group defaults to True so silent process failures don't slip through."""
    i = 0
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with ConcurrencyGroup(name="outer") as cg:
            process = cg.run_process_in_background(["bash", "-c", "exit 1"])
            process.wait()
            i += 1
        assert process.poll() == 1
    assert exception_info.value.only_exception_is_instance_of(ProcessError)
    assert i == 0


def test_unchecked_failed_foreground_process_setup_does_not_raise() -> None:
    with ConcurrencyGroup(name="group") as cg:
        with contextlib.suppress(ProcessError):
            cg.run_process_to_completion(["does_not_exist_command"])


def test_probing_does_not_raise_when_no_failures_happened() -> None:
    with ConcurrencyGroup(name="outer") as cg:
        process = cg.run_process_in_background(["bash", "-c", "exit 0"], is_checked_by_group=True)
        process.wait()
        thread = cg.start_new_thread(target=lambda: 1 + 1)
        thread.join()
        cg.raise_if_any_strands_or_ancestors_failed_or_is_shutting_down()


def test_do_not_allow_starting_new_strands_if_the_previous_failed() -> None:
    process1: RunningProcess | None = None
    process2: RunningProcess | None = None
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with ConcurrencyGroup(name="outer") as cg:
            process1 = cg.run_process_in_background(["bash", "-c", "exit 1"], is_checked_by_group=True)
            assert poll_until(lambda: process1.poll() is not None, timeout=5.0)
            process2 = cg.run_process_in_background(INSTANT_SUCCESS_COMMAND, is_checked_by_group=True)
    assert isinstance(exception_info.value.exceptions[0], ProcessError)
    assert process1 is not None
    assert process1.poll() == 1
    assert process2 is None


class _ProcessThatEndsOnRequest(RunningProcess):
    """Ends its run with ``returncode`` once ``may_end`` is set, which ``wait_until_finished`` does before waiting.

    So a group exit that found the run unfinished is already waiting on it when the run ends.
    """

    def __init__(self, returncode: int | None, is_checked: bool = False) -> None:
        super().__init__(
            command=("fake",), output_queue=None, shutdown_event=ShutdownEvent.build_root(), is_checked=is_checked
        )
        self._returncode = returncode
        self.may_end = Event()
        self.run_ended = Event()

    def wait_until_finished(self, timeout: float | None = None) -> None:
        self.may_end.set()
        super().wait_until_finished(timeout)

    def run(self, kwargs: dict[str, Any]) -> None:
        kwargs["on_initialization_complete"](None)
        self.may_end.wait(timeout=5.0)
        self._completed_process = FinishedProcess(
            command=tuple(self.command),
            returncode=self._returncode,
            stdout="",
            stderr="",
            is_output_already_logged=False,
        )
        self.run_ended.set()


def _start_in_group(cg: ConcurrencyGroup, process: _ProcessThatEndsOnRequest) -> None:
    def _start() -> RunningProcess:
        process.start(kwargs={})
        return process

    cg.start_background_process_from_factory(_start)


@pytest.mark.parametrize("is_ended_before_exit", [True, False], ids=["ended_before_exit", "ends_while_exit_waits"])
def test_exiting_a_group_does_not_report_a_process_whose_run_ends_without_an_exit_code(
    is_ended_before_exit: bool,
) -> None:
    process = _ProcessThatEndsOnRequest(returncode=None)
    with ConcurrencyGroup(name="unconfirmed-kill") as cg:
        _start_in_group(cg, process)
        if is_ended_before_exit:
            process.may_end.set()
            assert process.run_ended.wait(timeout=5.0)

    assert process.is_finished()
    assert process.returncode is None


def test_exiting_a_group_reports_a_checked_process_that_fails_while_the_exit_waits_for_it() -> None:
    process = _ProcessThatEndsOnRequest(returncode=3, is_checked=True)
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with ConcurrencyGroup(name="fails-during-exit") as cg:
            _start_in_group(cg, process)

    assert exception_info.value.only_exception_is_instance_of(ProcessError)
    assert process.returncode == 3


def test_exiting_a_group_with_no_exit_timeout_waits_for_a_process_still_running() -> None:
    with ConcurrencyGroup(name="no-exit-timeout", exit_timeout_seconds=float("inf")) as cg:
        process = cg.run_process_in_background(["sleep", "0.3"])

    assert process.returncode == 0


def test_all_failure_modes_get_combined() -> None:
    sleep_process: RunningProcess | None = None
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with ConcurrencyGroup(name="outer", exit_timeout_seconds=SMALL_SLEEP) as cg:
            sleep_process = cg.run_process_in_background(LONG_RUNNING_COMMAND, is_checked_by_group=True)
            process2 = cg.run_process_in_background(["bash", "-c", "exit 1"], is_checked_by_group=True)
            assert poll_until(lambda: process2.poll() is not None, timeout=5.0)
            raise _IntentionalTestError("intentional test failure")
    # Three distinct failure kinds are always combined regardless of timing: the explicitly-raised
    # error, process2's non-zero exit (a ProcessError), and the StrandTimedOutError from waiting on
    # the long-running sleep past the exit window. (The killed sleep process may also surface its own
    # ProcessError, but whether that 4th exception races in before the group finishes combining is
    # timing-dependent, so we assert on the kinds that must always be present rather than an exact
    # count.)
    assert len(exception_info.value.exceptions) >= 3
    assert any(isinstance(e, ProcessError) for e in exception_info.value.exceptions)
    assert any(isinstance(e, _IntentionalTestError) for e in exception_info.value.exceptions)
    assert any(isinstance(e, StrandTimedOutError) for e in exception_info.value.exceptions)
    # The group does not return from its context manager until the processes it had to
    # terminate are actually dead.
    assert sleep_process is not None
    assert sleep_process.is_finished()


def test_nesting_in_the_same_thread_just_works() -> None:
    closure = {"i": 0}
    with ConcurrencyGroup(name="outer") as cg_outer:
        with cg_outer.make_concurrency_group(name="inner") as cg_inner:
            cg_inner.start_new_thread(target=lambda: closure.update({"i": 1}))
        # The inner group waited for its thread and exited cleanly before control returned here.
        assert cg_inner.state == ConcurrencyGroupState.EXITED
    # The thread started in the inner group actually ran to completion (not merely "did not raise").
    assert closure["i"] == 1


def _create_nested_concurrency_group(
    concurrency_group: ConcurrencyGroup,
    closure: dict,
    thread_started_event: Event,
    release_event: Event,
) -> None:
    with concurrency_group.make_concurrency_group(name="inner") as cg:
        cg.start_new_thread(target=lambda: closure.update({"i": _block_and_return_1(release_event)}))
        thread_started_event.set()


def test_nesting_across_threads_works_and_properly_waits() -> None:
    closure = {"i": 0}
    thread_started_event = Event()
    release_event = Event()
    with ConcurrencyGroup(name="outer") as cg_outer:
        cg_outer.start_new_thread(
            target=_create_nested_concurrency_group, args=(cg_outer, closure, thread_started_event, release_event)
        )
        thread_started_event.wait(timeout=5.0)
        release_event.set()
    assert closure["i"] == 1


def _create_nested_concurrency_group_that_expects_parent_failure(
    concurrency_group: ConcurrencyGroup,
    closure: dict,
    thread_started_event: Event,
    release_event: Event,
) -> None:
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with concurrency_group.make_concurrency_group(name="inner") as cg:
            cg.start_new_thread(target=lambda: closure.update({"i": _block_and_return_1(release_event)}))
            thread_started_event.set()
    assert exception_info.value.only_exception_is_instance_of(AncestorConcurrentFailure)


def test_nesting_across_threads_raises_timeout_when_child_group_does_not_finish_in_time() -> None:
    closure = {"i": 0}
    thread_started_event = Event()
    # Never set -- thread stays blocked, guaranteeing the CG times out.
    release_event = Event()
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with ConcurrencyGroup(name="outer", exit_timeout_seconds=TINY_SLEEP) as cg_outer:
            cg_outer.start_new_thread(
                target=_create_nested_concurrency_group_that_expects_parent_failure,
                args=(cg_outer, closure, thread_started_event, release_event),
            )
            thread_started_event.wait(timeout=5.0)
    assert any(
        isinstance(exception, ChildConcurrencyGroupDidNotExitError) for exception in exception_info.value.exceptions
    )
    assert closure["i"] == 0


def _create_nested_failing_concurrency_group(concurrency_group: ConcurrencyGroup, thread_started_event: Event) -> None:
    with concurrency_group.make_concurrency_group(name="inner") as cg:
        cg.start_new_thread(target=_raise_intentional_error)
        thread_started_event.set()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_error_from_nested_group_in_another_thread_gets_properly_propagated() -> None:
    thread_started_event = Event()
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with ConcurrencyGroup(name="outer") as cg_outer:
            cg_outer.start_new_thread(
                target=_create_nested_failing_concurrency_group, args=(cg_outer, thread_started_event)
            )
            thread_started_event.wait(timeout=5.0)
    assert len(exception_info.value.exceptions) == 1
    assert isinstance(exception_info.value.exceptions[0], ConcurrencyExceptionGroup)
    assert len(exception_info.value.exceptions[0].exceptions) == 1
    assert isinstance(exception_info.value.exceptions[0].exceptions[0], _IntentionalTestError)


def _create_two_nested_concurrency_groups_that_expect_parent_failure(
    concurrency_group: ConcurrencyGroup, closure: dict, setup_done_event: Event, release_event: Event
) -> None:
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with concurrency_group.make_concurrency_group(name="middle") as cg_middle:
            try:
                with cg_middle.make_concurrency_group(name="inner") as cg_inner:
                    # Thread blocks until released. The outer CG's TINY_SLEEP exit timeout will
                    # expire while this thread is blocked, triggering the timeout error.
                    thread = cg_inner.start_new_thread(
                        target=lambda: closure.update({"i": _block_and_return_1(release_event)})
                    )
                    setup_done_event.set()
                    thread.join()
            except ConcurrencyExceptionGroup as exception_info:
                assert len(exception_info.exceptions) == 1
                ancestor_failure = exception_info.exceptions[0]
                assert isinstance(ancestor_failure, AncestorConcurrentFailure)
                ancestor_exception = ancestor_failure.ancestor_exception
                assert isinstance(ancestor_exception, ConcurrencyExceptionGroup)
                assert len(ancestor_exception.exceptions) == 2
                assert any(isinstance(e, StrandTimedOutError) for e in ancestor_exception.exceptions)
                assert any(isinstance(e, ChildConcurrencyGroupDidNotExitError) for e in ancestor_exception.exceptions)
                closure["i"] += 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_parent_failures_propagate_recursively() -> None:
    closure: dict[str, Any] = {"i": 0}
    setup_done_event = Event()
    release_event = Event()
    outer_thread: ObservableThread | None = None
    with pytest.raises(ConcurrencyExceptionGroup):
        with ConcurrencyGroup(name="outer", exit_timeout_seconds=TINY_SLEEP) as cg_outer:
            outer_thread = cg_outer.start_new_thread(
                target=_create_two_nested_concurrency_groups_that_expect_parent_failure,
                args=(cg_outer, closure, setup_done_event, release_event),
            )
            setup_done_event.wait(timeout=5.0)
    # Release the blocked thread so it can finish and update the closure.
    release_event.set()
    assert outer_thread is not None
    outer_thread.join()
    assert closure["i"] == 2


def _enter_child_group_on_thread(
    parent: ConcurrencyGroup,
    child_entered: Event,
    release: Event,
) -> None:
    with parent.make_concurrency_group(name="sibling_child") as child_cg:
        child_cg.start_new_thread(target=lambda: release.wait(timeout=5.0))
        child_entered.set()
        release.wait(timeout=5.0)


def test_parent_exit_waits_for_child_group_on_other_thread_to_exit() -> None:
    # When a child CG is created on a worker thread (sibling-hierarchy pattern),
    # parent.__exit__ on the main thread must wait for the child to finish its own
    # __exit__ before checking the child's state, otherwise a spurious
    # ChildConcurrencyGroupDidNotExitError can be raised.
    release = Event()
    child_entered = Event()
    top = ConcurrencyGroup(name="top", exit_timeout_seconds=5.0)
    top.__enter__()
    thread = ObservableThread(target=_enter_child_group_on_thread, args=(top, child_entered, release), daemon=True)
    thread.start()
    try:
        child_entered.wait(timeout=5.0)
        # Release the worker on a separate thread so the main thread reaches __exit__ first
        # and has to wait for the child to settle.
        releaser = ObservableThread(target=release.set, daemon=True)
        releaser.start()
        try:
            top.__exit__(None, None, None)
            assert top._children[0].state == ConcurrencyGroupState.EXITED
        finally:
            releaser.join(timeout=5.0)
    finally:
        release.set()
        thread.join(timeout=5.0)


def test_exhausted_concurrency_group_cannot_be_entered_again() -> None:
    cg = ConcurrencyGroup(name="outer")
    with cg:
        cg.start_new_thread(target=lambda: 1)
    with pytest.raises(InvalidConcurrencyGroupStateError):
        with cg:
            pass


def test_exhausted_concurrency_group_cannot_start_threads() -> None:
    cg = ConcurrencyGroup(name="outer")
    with cg:
        cg.start_new_thread(target=lambda: 1)
    with pytest.raises(InvalidConcurrencyGroupStateError):
        cg.start_new_thread(target=lambda: 1)


def test_exhausted_concurrency_group_cannot_make_nested_groups() -> None:
    cg = ConcurrencyGroup(name="outer")
    with cg:
        cg.start_new_thread(target=lambda: 1)
    with pytest.raises(InvalidConcurrencyGroupStateError):
        cg.make_concurrency_group(name="inner")


# Shutdown-related tests


def _create_nested_concurrency_group_and_run_process(
    concurrency_group: ConcurrencyGroup,
    closure: dict,
    process_started_event: Event,
    process_holder: list[RunningProcess],
) -> None:
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with concurrency_group.make_concurrency_group(name="inner") as cg:
            process = cg.run_process_in_background(LONG_RUNNING_COMMAND, is_checked_by_group=True)
            process_holder.append(process)
            process_started_event.set()
            process.wait()
            closure["i"] += 1
    assert exception_info.value.only_exception_is_instance_of(ProcessError)
    closure["i"] += 10


def test_shutdown_propagates_to_children_and_kills_processes() -> None:
    closure = {"i": 0}
    process_started_event = Event()
    process_holder: list[RunningProcess] = []
    with ConcurrencyGroup(name="outer") as cg:
        cg.start_new_thread(
            target=_create_nested_concurrency_group_and_run_process,
            args=(cg, closure, process_started_event, process_holder),
        )
        process_started_event.wait(timeout=5.0)
        cg.shutdown()
    assert closure["i"] == 10
    # A shutdown reaches the nested group's process the same way an exit does, and the
    # outer group waits for that whole teardown.
    assert len(process_holder) == 1
    assert process_holder[0].is_finished()


def _create_nested_concurrency_group_and_run_process_while_shutting_down(
    concurrency_group: ConcurrencyGroup,
    closure: dict,
    process_started_event: Event,
) -> None:
    with pytest.raises(ConcurrencyExceptionGroup) as exception_info:
        with concurrency_group.make_concurrency_group(name="inner") as cg:
            process_started_event.set()
            assert poll_until(lambda: concurrency_group.is_shutting_down(), timeout=5.0)
            closure["i"] += 1
            process = cg.run_process_in_background(LONG_RUNNING_COMMAND, is_checked_by_group=True)
            process.wait()
            closure["i"] += 1
        assert exception_info.value.only_exception_is_instance_of(ConcurrentShutdownError)


def test_new_resources_cannot_be_created_when_shutting_down() -> None:
    # No process-reap wait needed here: `run_process_in_background` raises
    # ConcurrentShutdownError before any subprocess is spawned, so there is
    # nothing for the leak detector to see.
    closure = {"i": 0}
    process_started_event = Event()
    with ConcurrencyGroup(name="outer") as cg:
        cg.start_new_thread(
            target=_create_nested_concurrency_group_and_run_process_while_shutting_down,
            args=(cg, closure, process_started_event),
        )
        process_started_event.wait(timeout=5.0)
        cg.shutdown()
    assert closure["i"] == 1


def test_threads_get_cleaned_up() -> None:
    # This verifies the leak-prevention behavior: finished strands are pruned from the internal
    # tracking list rather than accumulating without bound. There is no public observable for the
    # list's size (the whole point is that it stays small), so we inspect the private _threads list
    # directly. The bound is `<= 1` rather than `== 1` because the just-started 21st thread may or
    # may not have finished by the time the start_new_thread cleanup tick runs -- a broken cleanup
    # would instead leave all 21 here.
    with ConcurrencyGroup(name="outer") as cg:
        for _ in range(20):
            cg.start_new_thread(target=lambda: 1).join()
        cg.start_new_thread(target=lambda: 1)
        assert len(cg._threads) <= 1


def test_processes_get_cleaned_up() -> None:
    # See test_threads_get_cleaned_up: same leak-prevention check, applied to the internal _processes
    # list, with the same rationale for inspecting the private attribute and the `<= 1` bound.
    with ConcurrencyGroup(name="outer") as cg:
        for _ in range(20):
            cg.run_process_in_background(["echo", "foo"]).wait()
        cg.run_process_in_background(["echo", "foo"])
        assert len(cg._processes) <= 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_new_resources_cannot_be_created_when_ancestor_has_failed_strands() -> None:
    exception_info_thread: Any = None
    with pytest.raises(ConcurrencyExceptionGroup):
        with ConcurrencyGroup(name="outer") as cg_outer:
            with pytest.raises(ConcurrencyExceptionGroup):
                with cg_outer.make_concurrency_group(name="inner") as cg_inner:
                    outer_failed_thread = cg_outer.start_new_thread(target=_raise_intentional_error)
                    with pytest.raises(_IntentionalTestError):
                        outer_failed_thread.join()
                    with pytest.raises(ConcurrencyExceptionGroup):
                        cg_outer.start_new_thread(target=lambda: 1)
                    with pytest.raises(ConcurrencyExceptionGroup) as exception_info_thread:
                        cg_inner.start_new_thread(target=lambda: 1)
    assert exception_info_thread.value.only_exception_is_instance_of(AncestorConcurrentFailure)


# Each poll shells out to ``ps``, so this is coarser than the default: the processes it
# waits on die at once or not at all, and a tighter interval only adds subprocesses.
_PROCESS_POLL_INTERVAL: Final[float] = 0.1


# A command that spawns a process of its own, reports that process's pid, and only then
# becomes a long-running process itself: the shape that orphans processes in practice,
# a wrapper that execs a tool which has already started work of its own.
_SPAWNING_COMMAND: Final[tuple[str, ...]] = (
    "bash",
    "-c",
    f'sleep {LONG_SLEEP_SECONDS} & echo "$!"; exec sleep {LONG_SLEEP_SECONDS}',
)

# A command that cannot be stopped with SIGTERM, so that only an escalation to SIGKILL
# can ever end it. It reports that it is ready once the signal is ignored, so that a
# test never races the interpreter's startup and kills it before it gets there.
_SIGTERM_IGNORING_COMMAND: Final[tuple[str, ...]] = (
    sys.executable,
    "-c",
    "import signal, sys; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    'sys.stdout.write("ready\\n"); sys.stdout.flush(); signal.pause()',
)


def _is_spawned_sleep_alive(pid: int) -> bool:
    """Whether `pid` is still the sleep the wrapper spawned.

    Checked by pid and confirmed by command line, because each alone gets one case
    wrong: a pid the kernel has since handed to something else would read as still
    alive, and a command line is shared with every other test on the machine running
    the same placeholder sleep. Both together name one process and only that one,
    which matters because the caller goes on to kill it.
    """
    listing = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True)
    return listing.stdout.strip() == f"sleep {LONG_SLEEP_SECONDS}"


def _read_spawned_pid(process: RunningProcess) -> int:
    """Block until the wrapper has reported the pid of the process it spawned."""
    assert poll_until(lambda: "\n" in process.read_stdout(), timeout=5.0)
    return int(process.read_stdout().splitlines()[0])


def test_exiting_a_group_kills_the_processes_that_its_own_processes_spawned() -> None:
    # Signalling only the pid the group knows about would leave everything below it
    # running, reparented onto init.
    spawned_pids: list[int] = []
    try:
        with pytest.raises(ConcurrencyExceptionGroup):
            with ConcurrencyGroup(name="outer", exit_timeout_seconds=SMALL_SLEEP) as cg:
                process = cg.run_process_in_background(list(_SPAWNING_COMMAND), is_checked_by_group=False)
                spawned_pids.append(_read_spawned_pid(process))
                assert _is_spawned_sleep_alive(spawned_pids[0])
        # The spawned process is reparented as it is killed, so the moment between the
        # signal landing and init reaping it is not ours to observe directly.
        assert poll_until(
            lambda: not _is_spawned_sleep_alive(spawned_pids[0]), timeout=5.0, poll_interval=_PROCESS_POLL_INTERVAL
        )
    finally:
        for pid in spawned_pids:
            if _is_spawned_sleep_alive(pid):
                os.kill(pid, signal.SIGKILL)


def test_exiting_a_group_kills_a_process_that_ignores_sigterm() -> None:
    # A process that does not stop on SIGTERM is only ever stopped by the SIGKILL that
    # follows it, so a group whose cleanup budget cannot cover that escalation has not
    # cleaned up at all -- it has handed the process to init and returned.
    with pytest.raises(ConcurrencyExceptionGroup):
        with ConcurrencyGroup(name="outer", exit_timeout_seconds=SMALL_SLEEP) as cg:
            process = cg.run_process_in_background(list(_SIGTERM_IGNORING_COMMAND), is_checked_by_group=False)
            assert poll_until(lambda: "ready" in process.read_stdout(), timeout=5.0)
    assert process.is_finished()
    assert process.returncode == -signal.SIGKILL


# Prints the pid and process group id of the process itself, so a test can see which group it was put in.
_PRINT_PID_AND_PGID_COMMAND: Final[tuple[str, ...]] = (
    sys.executable,
    "-c",
    "import os; print(os.getpid(), os.getpgrp())",
)


def _read_pid_and_pgid(output: str) -> tuple[int, int]:
    pid, pgid = (int(field) for field in output.split())
    return pid, pgid


def test_processes_lead_their_own_process_group_by_default() -> None:
    with ConcurrencyGroup(name="group") as cg:
        result = cg.run_process_to_completion(list(_PRINT_PID_AND_PGID_COMMAND))
    pid, pgid = _read_pid_and_pgid(result.stdout)
    assert pgid == pid
    assert pgid != os.getpgrp()


def test_run_process_to_completion_can_keep_the_child_in_the_callers_process_group() -> None:
    # The opt-out for a command that must reach the user's terminal, such as sudo asking for
    # a password: a child in a session of its own has no controlling terminal to prompt on.
    with ConcurrencyGroup(name="group") as cg:
        result = cg.run_process_to_completion(list(_PRINT_PID_AND_PGID_COMMAND), is_own_process_group=False)
    _, pgid = _read_pid_and_pgid(result.stdout)
    assert pgid == os.getpgrp()


# Long enough that an idle wait dominates the measurement, and unusual enough
# not to collide with other tests' sleeps.
_IDLE_CHILD_SLEEP_SECONDS: Final[str] = "2.37"
_IDLE_CHILD_COUNT: Final[int] = 8
# A ceiling in seconds, not a fraction of the wait: the noise it has to clear is a
# fixed quantity rather than a rate. CI's gVisor sandbox charges CPU in 10ms ticks
# to whichever thread is running when one fires, and this wait really costs only a
# few milliseconds, in bursts far shorter than a tick -- so what the clock reports
# is mostly tick alignment. Measured there: up to 0.06s idle, 0.07s with the
# container under CPU contention, and CI has reported 0.12s. The 10ms poll this
# loop replaced costs at least 0.56s over the same window.
_MAX_CPU_SECONDS_WHILE_WAITING_ON_IDLE_CHILDREN: Final[float] = 0.25
_IDLE_CHILDREN_CPU_PROBE_PROGRAM: Final[str] = (
    "import sys\n"
    "from imbue.concurrency_group.test_utils import measure_cpu_waiting_on_idle_children\n"
    "print(measure_cpu_waiting_on_idle_children(sys.argv[1], int(sys.argv[2])).model_dump_json())\n"
)


@pytest.mark.parametrize(
    "child_script",
    [
        pytest.param(
            make_idle_child_script(_IDLE_CHILD_SLEEP_SECONDS, is_closing_its_pipes=False),
            id="child_keeps_its_pipes_open",
        ),
        pytest.param(
            make_idle_child_script(_IDLE_CHILD_SLEEP_SECONDS, is_closing_its_pipes=True),
            id="child_closed_its_pipes",
        ),
    ],
)
def test_waiting_on_idle_background_processes_uses_almost_no_cpu(child_script: str) -> None:
    # Long-lived streams spend nearly all of their life idle, so waiting on
    # them must not cost CPU on a timer. The measurement runs in a fresh
    # interpreter because process CPU time also counts whatever threads
    # earlier tests left running in this one.
    with ConcurrencyGroup(name="idle_children_cpu_probe") as cg:
        finished = cg.run_process_to_completion(
            [sys.executable, "-c", _IDLE_CHILDREN_CPU_PROBE_PROGRAM, child_script, str(_IDLE_CHILD_COUNT)],
            timeout=60.0,
        )
    measurement = IdleChildrenCpuMeasurement.model_validate_json(finished.stdout.strip().splitlines()[-1])

    assert measurement.cpu_seconds < _MAX_CPU_SECONDS_WHILE_WAITING_ON_IDLE_CHILDREN, (
        f"used {measurement.cpu_seconds:.3f}s of CPU over {measurement.wall_seconds:.3f}s waiting on idle children"
    )


def test_wait_until_exiting_holds_a_strand_until_the_group_begins_to_exit() -> None:
    is_waiter_released = Event()

    def _wait_for_the_exit() -> None:
        if group.wait_until_exiting(timeout=30.0):
            is_waiter_released.set()

    group = ConcurrencyGroup(name="exiting")
    with group:
        assert not group.wait_until_exiting(timeout=0.0)
        group.start_new_thread(target=_wait_for_the_exit)

    # The exit waits for its strands, so it returned only because it released the waiter.
    assert is_waiter_released.is_set()
    assert group.wait_until_exiting(timeout=0.0)
