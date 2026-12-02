import os
import sys
import threading
from pathlib import Path
from queue import Empty
from queue import Queue
from subprocess import TimeoutExpired
from threading import Event
from time import monotonic

import pytest

from imbue.concurrency_group.errors import OutputNotAccumulatedError
from imbue.concurrency_group.errors import ProcessError
from imbue.concurrency_group.errors import ProcessSetupError
from imbue.concurrency_group.event_utils import ShutdownEvent
from imbue.concurrency_group.local_process import run_background
from imbue.concurrency_group.subprocess_utils import OUTPUT_NOT_ACCUMULATED_PLACEHOLDER
from imbue.concurrency_group.test_utils import LONG_SLEEP_SECONDS
from imbue.concurrency_group.test_utils import poll_until


def test_run_background_simple_command() -> None:
    """Test running a simple echo command in background."""
    process = run_background(["echo", "hello world"])

    stdout, stderr = process.wait_and_read(timeout=5.0)

    assert process.returncode == 0
    assert stdout.strip() == "hello world"
    assert stderr == ""


def test_thread_name_defaults_to_command() -> None:
    """Without a ``name``, the reader thread is named after the joined command (prior behavior)."""
    process = run_background(["echo", "hello"])
    try:
        assert process._get_name() == "RunningProcess: echo hello"
    finally:
        process.wait_and_read(timeout=5.0)


def test_thread_name_uses_supplied_name_and_keeps_command_secret() -> None:
    """A supplied ``name`` becomes the thread name, so a secret-bearing command never
    reaches the thread name (the field recorded in JSONL logs)."""
    process = run_background(
        ["echo", "--token=s3cr3t-value"],
        name="echo --token=***",
    )
    try:
        assert process._get_name() == "echo --token=***"
        assert process._thread is not None
        assert process._thread.name == "echo --token=***"
        assert "s3cr3t-value" not in process._get_name()
    finally:
        process.wait_and_read(timeout=5.0)


def test_run_background_passes_file_descriptors_to_child() -> None:
    """``pass_fds`` keeps the given fd open in the exec'd child so it can write through it."""
    read_fd, write_fd = os.pipe()
    try:
        os.set_inheritable(write_fd, True)
        program = f"import os; os.write({write_fd}, b'inherited')"
        process = run_background([sys.executable, "-c", program], pass_fds=(write_fd,))
        process.wait(timeout=10.0)
        assert process.returncode == 0
    finally:
        # Drop the parent's copy of the write end so the read below terminates.
        os.close(write_fd)
    try:
        assert os.read(read_fd, 1024) == b"inherited"
    finally:
        os.close(read_fd)


def test_run_background_with_queue() -> None:
    """Test that output is properly sent to the queue."""
    output_queue: Queue[tuple[str, bool]] = Queue()
    process = run_background(["echo", "test output"], output_queue=output_queue)

    process.wait(timeout=5.0)

    # Read from queue
    line, is_stdout = output_queue.get(timeout=1.0)
    assert line == "test output\n"
    assert is_stdout

    # Queue should be empty now
    with pytest.raises(Empty):
        output_queue.get(block=False)

    assert process.returncode == 0


def test_run_background_allocates_no_queue_when_none_supplied() -> None:
    """Test that omitting output_queue leaves no queue for output lines to pile up in.

    RunningProcess exposes no way to read its queue back, so a queue the caller did not
    supply could never be drained: populating one would retain every line a long-running
    process ever emits. Output must still reach the callers who can actually read it.
    """
    process = run_background(["echo", "test output"])

    process.wait(timeout=5.0)

    assert process._output_queue is None
    assert process.read_stdout() == "test output\n"
    assert process.returncode == 0


def test_run_background_without_output_accumulation_keeps_nothing() -> None:
    """Test that is_output_accumulated=False retains no output anywhere.

    Lines must still reach a caller-supplied queue as they arrive; what must not happen is
    the process holding onto them, at either layer that used to (the decoded per-line lists
    and the raw byte buffer behind FinishedProcess).
    """
    output_queue: Queue[tuple[str, bool]] = Queue()
    process = run_background(
        ["sh", "-c", "echo 'to stdout'; echo 'to stderr' >&2"],
        output_queue=output_queue,
        is_output_accumulated=False,
    )

    process.wait(timeout=5.0)

    # Output still reaches the consumer that can actually read it, as it arrives.
    assert sorted(output_queue.get(timeout=1.0) for _ in range(2)) == [
        ("to stderr\n", False),
        ("to stdout\n", True),
    ]

    # ...but nothing is retained: neither the decoded per-line lists...
    assert process._stdout_lines == []
    assert process._stderr_lines == []
    assert not process.is_output_accumulated
    # ...nor the raw byte buffer that backs FinishedProcess.
    assert process._completed_process is not None
    assert process._completed_process.stdout == OUTPUT_NOT_ACCUMULATED_PLACEHOLDER
    assert process._completed_process.stderr == OUTPUT_NOT_ACCUMULATED_PLACEHOLDER
    assert process.returncode == 0


def test_read_output_raises_when_not_accumulated() -> None:
    """Test that reading output raises, rather than looking like the process printed nothing."""
    process = run_background(["echo", "discarded"], is_output_accumulated=False)
    process.wait(timeout=5.0)

    for read_output in (process.read_stdout, process.read_stderr):
        with pytest.raises(OutputNotAccumulatedError) as exc_info:
            read_output()
        assert "is_output_accumulated=False" in str(exc_info.value)

    with pytest.raises(OutputNotAccumulatedError):
        process.wait_and_read(timeout=5.0)


def test_check_reports_placeholder_when_output_not_accumulated() -> None:
    """Test that a failure is still reported when the process kept no output to report."""
    process = run_background(["sh", "-c", "echo 'boom' >&2; exit 3"], is_output_accumulated=False)
    process.wait(timeout=5.0)

    with pytest.raises(ProcessError) as exc_info:
        process.check()
    assert exc_info.value.returncode == 3
    assert exc_info.value.stderr == OUTPUT_NOT_ACCUMULATED_PLACEHOLDER


def test_run_background_multiline_output() -> None:
    """Test background process with multiple lines of output."""
    process = run_background(["sh", "-c", "echo 'line1'; echo 'line2'; echo 'line3'"])

    stdout, stderr = process.wait_and_read(timeout=5.0)

    assert process.returncode == 0
    lines = stdout.strip().split("\n")
    assert len(lines) == 3
    assert lines[0] == "line1"
    assert lines[1] == "line2"
    assert lines[2] == "line3"


def test_run_background_mixed_stdout_stderr() -> None:
    """Test background process that writes to both stdout and stderr."""
    process = run_background(["sh", "-c", "echo 'stdout line'; echo 'stderr line' >&2"])

    stdout, stderr = process.wait_and_read(timeout=5.0)

    assert process.returncode == 0
    assert stdout.strip() == "stdout line"
    assert stderr.strip() == "stderr line"


def test_run_background_real_time_queue() -> None:
    """Test that output is available in real-time via queue."""
    output_queue: Queue[tuple[str, bool]] = Queue()

    # The command emits a line, sleeps, then emits a second line. The deliberate sleep gap is what
    # proves real-time streaming: if output were only delivered after the process exited, both lines
    # would arrive together with no measurable gap between them.
    process = run_background(["sh", "-c", "echo 'immediate'; sleep 0.1; echo 'delayed'"], output_queue=output_queue)

    line1, is_stdout1 = output_queue.get(timeout=5.0)
    time1 = monotonic()

    line2, is_stdout2 = output_queue.get(timeout=5.0)
    time2 = monotonic()

    process.wait(timeout=5.0)

    assert line1 == "immediate\n"
    assert is_stdout1
    assert line2 == "delayed\n"
    assert is_stdout2
    # The gap between the two lines reflects the deliberate sleep in the command, proving the queue
    # streams output as it is produced rather than buffering until the process exits. This is a
    # lower bound gated by a real sleep, so it is not flaky under load (unlike an upper bound on
    # process startup latency would be).
    assert time2 - time1 > 0.08

    assert process.returncode == 0


def test_run_background_poll_and_is_finished() -> None:
    """Test polling and checking if process is finished."""
    # Fast command
    process = run_background(["echo", "quick"])

    # Wait for completion
    process.wait(timeout=5.0)

    # After wait, should be finished
    assert process.is_finished()
    assert process.poll() == 0
    assert process.returncode == 0


def test_run_background_long_running_poll() -> None:
    """Test polling a long-running process."""
    process = run_background(["sleep", "0.2"])

    # Should not be finished immediately
    assert not process.is_finished()
    assert process.poll() is None
    assert process.returncode is None

    # Wait for completion
    process.wait(timeout=2.0)

    # Should be finished now
    assert process.is_finished()
    assert process.poll() == 0
    assert process.returncode == 0


def test_run_background_terminate() -> None:
    """Test terminating a background process."""
    process = run_background(["sleep", LONG_SLEEP_SECONDS])

    # Wait until the process is running
    assert poll_until(lambda: not process.is_finished(), timeout=5.0)

    # Terminate it
    process.terminate(force_kill_seconds=2.0)

    # Should be terminated now
    assert process.is_finished()
    # Return code will be non-zero due to termination
    assert process.returncode != 0


def test_run_background_wait_timeout() -> None:
    """Test that wait() properly times out."""
    process = run_background(["sleep", LONG_SLEEP_SECONDS])

    start_time = monotonic()
    with pytest.raises(TimeoutExpired):  # subprocess.TimeoutExpired
        process.wait(timeout=0.1)

    elapsed = monotonic() - start_time
    assert elapsed < 0.5  # Should timeout quickly

    # Process should still be running
    assert not process.is_finished()

    # Clean up
    process.terminate()


def test_run_background_with_cwd(tmp_path: Path) -> None:
    """Test running background process in specific directory."""
    # Create test files
    (tmp_path / "test1.txt").touch()
    (tmp_path / "test2.txt").touch()

    process = run_background(["ls"], cwd=tmp_path)

    stdout, stderr = process.wait_and_read(timeout=5.0)

    assert process.returncode == 0
    assert "test1.txt" in stdout
    assert "test2.txt" in stdout


def test_run_background_non_zero_exit() -> None:
    """Test background process with non-zero exit code."""
    process = run_background(["sh", "-c", "echo 'error message' >&2; exit 42"])

    stdout, stderr = process.wait_and_read(timeout=5.0)

    assert process.returncode == 42
    assert stdout == ""
    assert stderr.strip() == "error message"


def test_run_background_non_zero_exit_with_checked_output() -> None:
    """Test background process with non-zero exit code."""
    process = run_background(["sh", "-c", "echo 'error message' >&2; exit 42"], is_checked=True)
    with pytest.raises(ProcessError):
        process.wait()

    stdout, stderr = process.read_stdout(), process.read_stderr()
    assert process.returncode == 42
    assert stdout == ""
    assert stderr.strip() == "error message"


def test_process_error_message_uses_name_and_hides_secret_command() -> None:
    """When a ``name`` is supplied, a failing command's ProcessError renders the name --
    not the raw argv -- so secret argument values never reach the error message, while
    ``.command`` keeps the real argv for programmatic use."""
    process = run_background(
        ["sh", "-c", "exit 7", "--token=s3cr3t-value"],
        is_checked=True,
        name="sh -c <redacted> --token=***",
    )
    with pytest.raises(ProcessError) as exc_info:
        process.wait()

    assert "s3cr3t-value" not in str(exc_info.value)
    assert exc_info.value.display_command == "sh -c <redacted> --token=***"
    # The real argv is preserved on the attribute (only the rendering is masked).
    assert exc_info.value.command == ("sh", "-c", "exit 7", "--token=s3cr3t-value")


def test_timeout_error_uses_name_and_hides_secret_command() -> None:
    """A supplied ``name`` is what the stdlib TimeoutExpired renders, so a slow
    secret-bearing command does not leak its argv into the timeout message."""
    process = run_background(
        ["bash", "-c", "sleep " + LONG_SLEEP_SECONDS, "--token=s3cr3t-value"],
        name="bash -c <redacted> --token=***",
    )
    try:
        with pytest.raises(TimeoutExpired) as exc_info:
            process.wait(timeout=0.2)
        assert "s3cr3t-value" not in str(exc_info.value)
        assert exc_info.value.cmd == "bash -c <redacted> --token=***"
    finally:
        process.terminate(force_kill_seconds=1.0)


def test_run_background_command_not_found() -> None:
    """Test running a non-existent command."""
    with pytest.raises(ProcessSetupError):
        run_background(["nonexistent_command_xyz123"])


def test_run_background_shutdown_event() -> None:
    """Test using shutdown event to interrupt background process."""
    shutdown_event = ShutdownEvent.build_root()

    process = run_background(["sleep", LONG_SLEEP_SECONDS], shutdown_event=shutdown_event, shutdown_timeout_sec=0.2)

    # Wait until the process is running
    assert poll_until(lambda: not process.is_finished(), timeout=5.0)

    # Trigger shutdown
    shutdown_event.set()

    # Wait for the process to actually complete
    process.wait(timeout=5.0)

    # Process should be terminated
    assert process.is_finished()
    assert process.returncode != 0


def test_run_background_read_methods() -> None:
    """Test read_stdout and read_stderr methods."""
    process = run_background(["sh", "-c", "echo 'stdout1'; echo 'stderr1' >&2; echo 'stdout2'; echo 'stderr2' >&2"])

    process.wait(timeout=5.0)

    stdout = process.read_stdout()
    stderr = process.read_stderr()

    assert "stdout1" in stdout
    assert "stdout2" in stdout
    assert "stderr1" in stderr
    assert "stderr2" in stderr

    assert process.returncode == 0


def test_run_background_concurrent_processes() -> None:
    """Test running multiple background processes concurrently."""
    processes = []

    # Start multiple processes
    for i in range(3):
        process = run_background(["sh", "-c", f"sleep 0.{i}; echo 'Process {i}'"])
        processes.append(process)

    # Wait for all to complete
    results = []
    for i, process in enumerate(processes):
        stdout, stderr = process.wait_and_read(timeout=5.0)
        results.append((i, stdout.strip()))
        assert process.returncode == 0

    # Verify all processes completed successfully
    for i, output in results:
        assert output == f"Process {i}"


def test_run_background_large_output() -> None:
    """Test handling of large output."""
    # Generate ~100KB of output
    process = run_background(
        ["sh", "-c", 'for i in $(seq 1 2000); do echo "Line $i - This is a longer line to increase output size"; done']
    )

    stdout, stderr = process.wait_and_read(timeout=10.0)

    assert process.returncode == 0
    lines = stdout.strip().split("\n")
    assert len(lines) == 2000
    assert lines[0] == "Line 1 - This is a longer line to increase output size"
    assert lines[1999] == "Line 2000 - This is a longer line to increase output size"


def test_run_background_queue_ordering() -> None:
    """Test that queue preserves output order."""
    output_queue: Queue[tuple[str, bool]] = Queue()

    process = run_background(["sh", "-c", 'for i in 1 2 3 4 5; do echo "Line $i"; done'], output_queue=output_queue)

    process.wait(timeout=5.0)

    # Read all lines from queue
    lines = []
    while not output_queue.empty():
        line, is_stdout = output_queue.get()
        if is_stdout:
            lines.append(line.strip())

    # Verify order
    assert len(lines) == 5
    for i in range(5):
        assert lines[i] == f"Line {i + 1}"


def test_run_background_empty_output() -> None:
    """Test process with no output."""
    process = run_background(["true"])

    stdout, stderr = process.wait_and_read(timeout=5.0)

    assert process.returncode == 0
    assert stdout == ""
    assert stderr == ""


def test_run_background_timeout_parameter() -> None:
    """Test that the timeout parameter is passed to the underlying process."""
    # The sleep outlasts any test run, so only the process's own timeout can end it.
    process = run_background(["sleep", LONG_SLEEP_SECONDS], timeout=0.1)

    # A wait that runs out raises TimeoutExpired, so an answer at all means the process ended. The wait
    # is far longer than the process's timeout, so a loaded machine does not run it out.
    return_code = process.wait(timeout=5.0)

    assert return_code != 0


def test_run_background_interleaved_stdout_stderr() -> None:
    """Test that stdout and stderr maintain their order in the queue."""
    output_queue: Queue[tuple[str, bool]] = Queue()

    # Command that interleaves stdout and stderr
    process = run_background(
        ["sh", "-c", "echo 'out1'; echo 'err1' >&2; echo 'out2'; echo 'err2' >&2"], output_queue=output_queue
    )

    process.wait(timeout=5.0)

    # Collect all output
    output = []
    while not output_queue.empty():
        line, is_stdout = output_queue.get()
        output.append((line.strip(), is_stdout))

    assert len(output) == 4
    stdout_lines = [line for line, is_stdout in output if is_stdout]
    stderr_lines = [line for line, is_stdout in output if not is_stdout]

    # Cross-stream interleaving order is not guaranteed (stdout vs stderr may be buffered
    # independently), but order *within* a single stream is deterministic, so assert it without
    # sorting -- sorting would hide a regression that scrambled a stream's own line order.
    assert stdout_lines == ["out1", "out2"]
    assert stderr_lines == ["err1", "err2"]


def test_run_background_partial_line_handling() -> None:
    """Test handling of output without trailing newlines."""
    output_queue: Queue[tuple[str, bool]] = Queue()

    # Command that outputs without newline at the end
    process = run_background(["sh", "-c", "printf 'no newline'"], output_queue=output_queue)

    stdout, stderr = process.wait_and_read(timeout=5.0)

    assert process.returncode == 0
    assert stdout == "no newline"

    queue_items = []
    while not output_queue.empty():
        queue_items.append(output_queue.get())

    # Exactly one queue item is expected: the single partial line (no trailing newline).
    assert len(queue_items) == 1
    line, is_stdout = queue_items[0]
    assert "no newline" in line


def test_run_background_thread_safety(tmp_path: Path) -> None:
    """Test that RunningProcess is thread-safe for concurrent poll/read access while it is running."""
    release_file = tmp_path / "release"
    # The process blocks on the release file before producing any output, so it is guaranteed to be
    # *running* while the worker threads below hammer poll()/is_finished()/read_*(). Without this the
    # process would finish before the threads even started, and the concurrent code paths the test
    # claims to stress would never execute. Once released it emits known output and exits, so the
    # workers also exercise concurrent access across the running->finished transition.
    process = run_background(
        ["sh", "-c", f"while [ ! -f {release_file} ]; do sleep 0.01; done; for i in 1 2 3; do echo $i; done"]
    )

    poll_results: list[int | None] = []
    errors: list[Exception] = []
    stop_event = Event()

    def poll_thread() -> None:
        try:
            while not stop_event.is_set():
                poll_results.append(process.poll())
        except Exception as e:
            errors.append(e)

    def check_thread() -> None:
        try:
            while not stop_event.is_set():
                process.is_finished()
        except Exception as e:
            errors.append(e)

    def read_thread() -> None:
        try:
            while not stop_event.is_set():
                process.read_stdout()
                process.read_stderr()
        except Exception as e:
            errors.append(e)

    threads = [
        threading.Thread(target=poll_thread),
        threading.Thread(target=check_thread),
        threading.Thread(target=read_thread),
    ]
    for t in threads:
        t.start()

    # Confirm the worker threads observed the process while it was still running (poll() is None)
    # before releasing it -- this is the concurrent-access window the test exists to stress.
    assert poll_until(lambda: len(poll_results) > 0 and process.poll() is None, timeout=5.0)
    release_file.write_text("go")

    process.wait(timeout=5.0)
    stop_event.set()
    for t in threads:
        t.join(timeout=5.0)

    assert errors == []
    # At least one poll() observed the process while it was still running.
    assert any(result is None for result in poll_results)
    assert process.returncode == 0
    # The output produced after release is intact and correctly ordered despite the concurrent reads.
    assert process.read_stdout().strip().split("\n") == ["1", "2", "3"]


def test_run_background_shutdown_event_already_set() -> None:
    shutdown_event = ShutdownEvent.build_root()
    shutdown_event.set()
    process = run_background(["sleep", LONG_SLEEP_SECONDS], shutdown_event=shutdown_event)
    process.wait(timeout=2.0)
    assert process.is_finished()
    assert process.returncode != 0


def test_get_reader_thread_stack_names_the_running_steps_without_paths() -> None:
    process = run_background(["sleep", LONG_SLEEP_SECONDS])
    # Sample once the reader thread is parked waiting for output. Mid-setup it can be inside a
    # @contextmanager generator, and if that generator yields before the walk reaches its caller,
    # the suspended frame's f_back is None and only the generator's own frame comes back.
    assert poll_until(
        lambda: "imbue.concurrency_group.subprocess_utils._wait_for_output_or_wakeup"
        in (process.get_reader_thread_stack() or ()),
        timeout=5.0,
    )

    stack = process.get_reader_thread_stack()

    process.terminate(force_kill_seconds=5.0)
    assert stack is not None
    assert "imbue.concurrency_group.subprocess_utils.run_local_command_modern_version" in stack
    assert stack[0].startswith("threading.")
    assert not any("/" in name for name in stack)
    assert process.get_reader_thread_stack() is None
