"""Fast in-app ``mngr`` CLI invocation via a pre-warmed, single-use server process.

Spawning a fresh ``mngr`` subprocess pays a large fixed cost on every call: a
brand-new Python interpreter plus importing ``imbue.mngr.main`` and every
enabled plugin (measured at roughly 1.3-3.3s depending on filesystem cache
warmth).

:class:`MngrCaller` avoids paying that cost on the request path by keeping a
single "warm" ``mngr`` process running ahead of time. A warm process is a fresh
Python interpreter (started via ``python -m imbue.minds.utils.mngr_caller``)
that has already imported ``imbue.mngr.main`` and is blocked reading one request
off an anonymous socket. When :meth:`MngrCaller.call` runs it claims the waiting
warm process, hands it the argv over the socket, reads back
stdout/stderr/exit-code, and the warm process then exits. As soon as a warm
process is claimed, a replacement is spawned so the next call again finds one
ready.

Under ``minds run --profile`` the same socket carries the profiling data: the
request tells the warm process the caller's ``traceparent`` and when the request
was sent, and the result brings back the spans the warm process recorded (its
import, its wait for the request, and the command under the caller's trace),
which the parent writes into the one trace file under the child's own pid. A
warm process is told to record by its request, never by the environment.

The socket is an anonymous, connected ``socketpair`` (via
:func:`multiprocessing.connection.Pipe`): the parent keeps one end and passes
the other end's file descriptor to the child at spawn time. There is no
rendezvous file on disk and no listening/connecting handshake -- the connection
is live from the moment the child is forked, so "the warm process is not ready
yet" is handled for free: the parent's request simply buffers in the socket
until the child finishes importing ``mngr`` and serves it.

A warm process watches for parent disconnect from the moment it boots: a
dedicated receiver thread performs the single ``recv`` on the socket, started
*before* the expensive ``imbue.mngr.main`` import, and exits the process
immediately on socket EOF -- so a warm process whose parent goes away dies
within milliseconds instead of first finishing a now-useless multi-second
import. Once a request has been read the warm process stops reading the socket
to run the (possibly slow or hung) ``mngr`` command, and during that window a
socket EOF can no longer wake it. To cover that window the warm process also
runs mngr's parent-death watcher: if the parent (the Imbue Studio backend) dies while
the warm process is busy, the watcher SIGTERMs it so no orphaned warm process
lingers.

This deliberately avoids the ``multiprocessing`` forkserver's fork-without-exec
model, which is unreliable on macOS. Each warm process is a clean, freshly
execed interpreter, so there is no inherited process-global state to worry
about, and mngr's CLI-time mutations (loguru reconfiguration, ``sys.argv``,
``setproctitle``, ``sys.stdout``/``sys.stderr``) happen in a throwaway process
that never touches the long-lived backend.

The warm-server entry point lives in this same module (guarded by
``if __name__ == "__main__"``) so it stays encapsulated alongside
:class:`MngrCaller`, and so ``python -m imbue.minds.utils.mngr_caller`` warms by
importing ``imbue.mngr.main`` once, off the request path.
"""

import contextlib
import io
import itertools
import os
import re
import sys
import threading
import time
import traceback
from collections.abc import Mapping
from collections.abc import Sequence
from multiprocessing.connection import Connection
from multiprocessing.connection import Pipe
from pathlib import Path
from subprocess import TimeoutExpired
from types import FrameType
from typing import Final

import click
from loguru import logger
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.local_process import RunningProcess
from imbue.concurrency_group.thread_utils import get_frame_code_name
from imbue.concurrency_group.thread_utils import get_frame_stack_code_names
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.profiling import SpanHandle
from imbue.imbue_common.profiling import drain_events
from imbue.imbue_common.profiling import enable_collector
from imbue.imbue_common.profiling import get_profiler
from imbue.imbue_common.profiling import parse_traceparent
from imbue.imbue_common.profiling import render_traceparent
from imbue.imbue_common.pure import pure
from imbue.minds.errors import MindError
from imbue.mngr.errors import MngrError
from imbue.mngr.utils.parent_process import start_parent_death_watcher

# Where a warm process's ``mngr_caller.import`` slice starts: this module's own imports are done and
# the heavy one, ``imbue.mngr.main`` inside ``_run_warm_mngr_server``, is still ahead.
_MODULE_LOADED_NS: Final[int] = time.perf_counter_ns()

# Module path of the warm-server entry point, launched as ``python -m <module>``.
_WARM_SERVER_MODULE: Final[str] = "imbue.minds.utils.mngr_caller"

# Name of the throwaway warm process's concurrency group (used for its logs).
_WARM_PROCESS_GROUP_NAME: Final[str] = "mngr-caller-warm-process"

# A request's profiling block: the caller's traceparent and its perf_counter_ns when it sent the
# request. None when profiling is off, which is how a warm process learns whether to record.
_WarmRequestProfiling = tuple[str, int]

# One warm-server request as sent over the socket: (argv, env overrides, cwd, profiling block).
_WarmRequest = tuple[tuple[str, ...], dict[str, str], Path | None, _WarmRequestProfiling | None]

# A result's profiling block: the warm process's drained trace events, how long the request waited
# before the process could serve it, and how long the command ran, both in microseconds.
_WarmResultProfiling = tuple[list[dict[str, object]], int, int]

# One warm-server result as sent back: (returncode, stdout, stderr, profiling block).
_WarmResult = tuple[int, str, str, _WarmResultProfiling | None]

# What a subcommand name looks like in argv; the first token that does not match ends the command.
_SUBCOMMAND_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

_DEFAULT_CALL_TIMEOUT_SECONDS: Final[float] = 60.0

# A warm process has nothing worth saving on exit, so one that is slow to honour
# SIGTERM loses nothing by being killed after a short grace. A long grace would
# keep such a straggler alive past the owning concurrency group's exit timeout.
_SIGTERM_GRACE_SECONDS: Final[float] = 2.0

# How long stopping a warm process may take before it counts as broken. It has to
# outlast the grace, the kill that follows it and the draining of the process's
# output, all of which run before the process is reported finished.
_STOP_TIMEOUT_SECONDS: Final[float] = 10.0

# Sentinel returncode used when a call is terminated for exceeding its timeout.
_TIMEOUT_RETURNCODE: Final[int] = -1

# Stderr of the failed result a call gets once :meth:`MngrCaller.stop` has run.
_STOPPED_CALLER_STDERR: Final[str] = "mngr caller stopped: the backend is shutting down"

_LOGURU_HANDLER_EMIT_FRAME: Final[str] = "loguru._handler.Handler.emit"


class MngrCallerNotInitializedError(MindError, RuntimeError):
    """Raised when :meth:`MngrCaller.call` is used before :meth:`MngrCaller.initialize`.

    The caller has no owned concurrency group: one must be supplied from the
    outside via :meth:`MngrCaller.initialize` (done once at startup) before any
    call can spawn a warm process.
    """


class _MngrCallerStoppedError(MindError, RuntimeError):
    """Raised inside :class:`MngrCaller` when a warm process is needed after :meth:`MngrCaller.stop`.

    :meth:`MngrCaller.call` turns it into a failed :class:`MngrCallResult`, so it
    never reaches a caller of ``call``.
    """


class MngrCallResult(MutableModel):
    """Outcome of one ``mngr`` CLI invocation run inside a warm process."""

    returncode: int = Field(description="Process-style exit code; 0 means success.")
    stdout: str = Field(default="", description="Captured stdout (mngr writes JSONL/human output here).")
    stderr: str = Field(default="", description="Captured stderr (mngr writes log lines here).")
    is_timed_out: bool = Field(
        default=False, description="True if the call exceeded its timeout and the warm process was terminated."
    )
    is_mngr_output: bool = Field(
        default=False,
        description=(
            "True when stdout/stderr are the mngr CLI's own output. False when the CLI returned none and stderr is "
            "this caller's account of why, which is not mngr's verdict and must not be shown to a user as one."
        ),
    )


def _coerce_exit_code(code: object) -> int:
    """Map a click/SystemExit code (int, ``None``, or str) to a process-style int."""
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    # A string exit message conventionally means failure.
    return 1


@pure
def _command_tokens(argv: Sequence[str]) -> tuple[str, ...]:
    """The leading argv tokens that look like subcommand names, so a trace names the command and never its arguments.

    ``imbue_cloud shares status --account ...`` yields all three names; ``exec agent@host.docker <script>``
    yields ``exec`` alone, since the address and the script carry characters a subcommand name does not.
    """
    return tuple(itertools.takewhile(lambda token: _SUBCOMMAND_TOKEN_PATTERN.match(token) is not None, argv))


@pure
def _process_name_for_command(command_tokens: Sequence[str]) -> str:
    return " ".join(("mngr", *command_tokens))


class _WarmProcessStartup(FrozenModel):
    """A warm process's timeline up to the moment it picks its request up, on the trace clock in nanoseconds."""

    module_loaded_ns: int = Field(description="When this module's imports were done and the mngr import began")
    import_done_ns: int = Field(description="When ``imbue.mngr.main`` had been imported")
    serve_start_ns: int = Field(description="When the main thread picked the received request up to serve it")


def _execute_mngr_cli(
    cli: click.Command,
    argv: tuple[str, ...],
    env_overrides: Mapping[str, str],
    cwd: Path | None,
) -> tuple[int, str, str]:
    """Run ``mngr <argv>`` in this (throwaway) warm process and capture its output.

    All of mngr's global-state mutation (loguru, ``sys.argv``, stdout/stderr,
    ``os.chdir``) is confined to this process, which exits right after, so it
    never affects the Imbue Studio backend.
    """
    stdout_buffer = io.StringIO()
    stderr_buffer = io.StringIO()
    returncode = 0
    os.environ.update(env_overrides)
    # Change directory in the throwaway process only; callers that must not
    # resolve project config from the Imbue Studio backend's cwd (e.g. the monorepo
    # root in a dev checkout) pass their own cwd, typically ``$HOME``.
    if cwd is not None:
        os.chdir(cwd)
    sys.argv = ["mngr", *argv]
    with contextlib.redirect_stdout(stdout_buffer), contextlib.redirect_stderr(stderr_buffer):
        try:
            return_value = cli.main(args=list(argv), prog_name="mngr", standalone_mode=False)
            returncode = _coerce_exit_code(return_value)
        except SystemExit as exc:
            returncode = _coerce_exit_code(exc.code)
        except click.exceptions.Abort:
            returncode = 1
        except click.ClickException as exc:
            exc.show()
            returncode = exc.exit_code
        except MngrError:
            # mngr already emitted a structured error (jsonl) / logged it to the
            # captured buffers; surface it as a failed command. Genuinely
            # unexpected exceptions are left to propagate: the process then
            # exits, and the caller observes the closed socket (EOF) and returns
            # failure.
            stderr_buffer.write(traceback.format_exc())
            returncode = 1
        # Flush any loguru records that were enqueued to async sinks so they land
        # in the captured stderr buffer before we read it.
        logger.complete()
    return returncode, stdout_buffer.getvalue(), stderr_buffer.getvalue()


def _receive_request_or_exit(
    connection: Connection, request_box: list[_WarmRequest], request_received: threading.Event
) -> None:
    """Receive the single CLI request off the socket, exiting on parent disconnect.

    Runs in a dedicated thread started *before* the warm process's expensive
    ``imbue.mngr.main`` warm-up, so a parent disconnect is observed within
    milliseconds rather than only once the warm-up completes and the main
    thread reaches its own ``recv``. On EOF -- the parent (Imbue Studio backend) went away
    without sending a request, e.g. it was killed without a chance to terminate
    us -- the whole process exits immediately via ``os._exit``: the main thread
    may be mid-import, where running cleanup would be unsafe, and there is
    nothing to clean up, since the process exists solely to serve a request
    that will now never come. Otherwise the request is handed to the main
    thread via ``request_box``.
    """
    try:
        request_box.append(connection.recv())
    except EOFError:
        # ``os._exit`` skips stack unwinding, so the ``finally`` below never runs here.
        os._exit(0)
    finally:
        request_received.set()


def _execute_profiled_mngr_cli(
    cli: click.Command,
    argv: tuple[str, ...],
    env_overrides: Mapping[str, str],
    cwd: Path | None,
    profiling: _WarmRequestProfiling,
    startup: _WarmProcessStartup,
) -> _WarmResult:
    """Run the CLI under a collector, with the startup slices and a root span under the caller's trace, then drain it.

    The root span is the flow target of the caller's ``mngr_caller.call`` span: the
    traceparent's parent span id is the per-hop bind_id that span set as its source.
    """
    traceparent, sent_at_ns = profiling
    command_tokens = _command_tokens(argv)
    enable_collector(process_name=_process_name_for_command(command_tokens))
    profiler = get_profiler()
    profiler.complete("mngr_caller.import", startup.module_loaded_ns // 1000, startup.import_done_ns // 1000)
    profiler.complete("mngr_caller.wait_for_request", startup.import_done_ns // 1000, startup.serve_start_ns // 1000)
    parent = parse_traceparent(traceparent)
    run_started_ns = time.perf_counter_ns()
    with profiler.span(
        _process_name_for_command(command_tokens),
        traceparent=traceparent,
        flow_in=parent.span_id if parent is not None else None,
    ) as root:
        root.add_args(trace_id=root.context.trace_id, span_id=root.context.span_id)
        if parent is not None:
            root.add_args(parent_span_id=parent.span_id)
        returncode, stdout, stderr = _execute_mngr_cli(cli, argv, env_overrides, cwd)
    run_us = (time.perf_counter_ns() - run_started_ns) // 1000
    startup_wait_us = (startup.serve_start_ns - sent_at_ns) // 1000
    return returncode, stdout, stderr, (drain_events(), startup_wait_us, run_us)


def _run_request(cli: click.Command, request: _WarmRequest, startup: _WarmProcessStartup) -> _WarmResult:
    argv, env_overrides, cwd, profiling = request
    if profiling is None:
        returncode, stdout, stderr = _execute_mngr_cli(cli, argv, env_overrides, cwd)
        return returncode, stdout, stderr, None
    return _execute_profiled_mngr_cli(cli, argv, env_overrides, cwd, profiling, startup)


def _serve_request(
    connection: Connection,
    cli: click.Command,
    concurrency_group: ConcurrencyGroup,
    request: _WarmRequest,
    startup: _WarmProcessStartup,
) -> None:
    """Run one already-received CLI request and send its result back.

    Split out from :func:`_run_warm_mngr_server` (which owns the concurrency
    group and supplies the real ``mngr`` CLI) so the watcher wiring can be
    exercised in tests with an inspectable concurrency group and a lightweight
    stand-in command.

    The parent-death watcher is armed *before* the (possibly slow or hung) mngr
    command runs: once the request has been read off the socket, a socket EOF
    can no longer wake this process, so only the watcher can dismiss it if the
    parent dies mid-command.
    """
    start_parent_death_watcher(concurrency_group)
    try:
        connection.send(_run_request(cli, request, startup))
    finally:
        connection.close()


def _run_warm_mngr_server(connection_fd: int) -> None:
    """Warm-process entry point: receive one CLI request, import mngr, serve it.

    A dedicated receiver thread starts reading the single request off the
    inherited socket file descriptor *before* the expensive ``imbue.mngr.main``
    warm-up begins: if the parent disconnects during the warm-up (or before
    ever sending a request), the receiver exits the process immediately instead
    of letting it finish a now-useless warm-up. After the warm-up, the main
    thread picks up the received request and serves it under an armed
    parent-death watcher. Serves a single request and then returns, so each
    warm process is single-use.
    """
    connection = Connection(connection_fd)
    # The concurrency group owns the receiver and parent-death watcher threads;
    # it is a fresh, throwaway interpreter so a process-lifetime group is
    # appropriate here.
    with ConcurrencyGroup(name=_WARM_PROCESS_GROUP_NAME) as concurrency_group:
        request_box: list[_WarmRequest] = []
        request_received = threading.Event()
        concurrency_group.start_new_thread(
            target=_receive_request_or_exit,
            args=(connection, request_box, request_received),
            name="warm-server-request-receiver",
            is_checked=False,
        )
        # This inline import is the whole point of the warm process: it pays mngr's
        # multi-second import cost here (in a throwaway interpreter), off the Imbue Studio
        # backend's request path. It is intentionally allow-listed by the
        # inline-imports ratchet.
        from imbue.mngr.main import cli

        import_done_ns = time.perf_counter_ns()
        request_received.wait()
        if not request_box:
            # The receiver exits the process itself on a clean parent
            # disconnect, so an empty box means the recv failed unexpectedly
            # (already logged by the thread); there is no request to serve.
            return
        # Taken once the import is over: on a cold call the request was in the socket
        # long before, and the time it waited there is part of what the caller sees.
        startup = _WarmProcessStartup(
            module_loaded_ns=_MODULE_LOADED_NS, import_done_ns=import_done_ns, serve_start_ns=time.perf_counter_ns()
        )
        _serve_request(connection, cli, concurrency_group, request_box[0], startup)


def _describe_live_thread_stacks() -> tuple[str, ...]:
    """One ``<thread name>: <outermost > ... > innermost>`` line per live thread, those inside a loguru handler first.

    A stop that times out with its reader thread stuck logging is waiting on a loguru handler's
    lock, which is held across the sink's write. Every thread inside ``Handler.emit`` is tagged
    with that handler's repr, which names its sink; the holder is the one whose stack runs past
    ``Handler._protected_lock`` into the sink, showing where the write is stuck. Only code names,
    thread names and handler reprs are recorded, never locals or arguments.
    """
    thread_name_by_ident = {thread.ident: thread.name for thread in threading.enumerate()}
    in_handler_lines: list[str] = []
    other_lines: list[str] = []
    for ident, frame in sys._current_frames().items():
        stack = get_frame_stack_code_names(frame)
        line = f"{thread_name_by_ident.get(ident, f'<unregistered thread {ident}>')}: {' > '.join(stack)}"
        handler_repr = _find_loguru_handler_repr(frame)
        if handler_repr is None:
            other_lines.append(line)
        else:
            in_handler_lines.append(f"{line} [loguru handler {handler_repr}]")
    return tuple(in_handler_lines + other_lines)


def _find_loguru_handler_repr(frame: FrameType) -> str | None:
    """The repr of the innermost loguru handler whose ``emit`` is on ``frame``'s stack, if any."""
    current: FrameType | None = frame
    while current is not None:
        if get_frame_code_name(current) == _LOGURU_HANDLER_EMIT_FRAME:
            return repr(current.f_locals.get("self"))
        current = current.f_back
    return None


class _WarmMngrProcess(MutableModel):
    """A single, pre-warmed, single-use ``mngr`` process and its (parent-side) socket."""

    connection: Connection = Field(description="Parent end of the anonymous socketpair to the warm process.")
    running_process: RunningProcess = Field(description="The spawned warm-server subprocess.")
    concurrency_group: ConcurrencyGroup = Field(description="The group that spawned and tracks this process.")

    model_config = {"arbitrary_types_allowed": True, "frozen": False, "extra": "forbid"}

    def terminate(self, is_after_call_timeout: bool) -> None:
        """Close the parent socket and terminate the warm process (no-op if already exited).

        ``is_after_call_timeout`` says whether the process is being stopped because the
        call it was serving ran out of time; it is only reported if the stop times out.
        """
        self.connection.close()
        wall_start = time.time()
        monotonic_start = time.monotonic()
        try:
            self.running_process.terminate(force_kill_seconds=_STOP_TIMEOUT_SECONDS)
        except TimeoutExpired as exc:
            # The join is timed on the wall clock on macOS, so wall time well ahead of
            # monotonic time means the machine slept during the stop; the reader
            # thread's stack shows which shutdown step it was still in. If that step is a
            # log call, the live thread stacks show which thread holds the loguru handler
            # lock it is waiting on, and what that thread is stuck doing.
            reader_thread_stack = self.running_process.get_reader_thread_stack()
            logger.bind(live_thread_stacks=_describe_live_thread_stacks()).opt(exception=exc).error(
                "Timed out stopping a warm mngr process (after_call_timeout={}, join_wall_seconds={:.1f}, "
                "join_monotonic_seconds={:.1f}, reader_thread_stack={})",
                is_after_call_timeout,
                time.time() - wall_start,
                time.monotonic() - monotonic_start,
                " > ".join(reader_thread_stack) if reader_thread_stack is not None else None,
            )


class MngrCaller(MutableModel):
    """Runs ``mngr`` CLI commands by handing them to pre-warmed, single-use processes.

    A single instance should be shared process-wide; use
    :func:`get_default_mngr_caller` to obtain the shared instance.

    :meth:`initialize` must be called (with an externally-owned concurrency
    group) once at startup before any :meth:`call`; a call on a caller that was
    never initialized raises :class:`MngrCallerNotInitializedError`. A call after
    :meth:`stop` (shutdown teardown, which can overlap a request still in
    flight) instead returns a failed :class:`MngrCallResult`.
    """

    default_timeout_seconds: float = Field(
        default=_DEFAULT_CALL_TIMEOUT_SECONDS,
        description="Timeout applied to a call when none is passed explicitly.",
    )

    # ``ConcurrencyGroup``/``RunningProcess``/locks are not pydantic-native; hold
    # them as private runtime state and allow arbitrary types through.
    _concurrency_group: ConcurrencyGroup | None = PrivateAttr(default=None)
    _warm_process: _WarmMngrProcess | None = PrivateAttr(default=None)
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _is_initialized: bool = PrivateAttr(default=False)
    _is_stopped: bool = PrivateAttr(default=False)

    model_config = {"arbitrary_types_allowed": True, "frozen": False, "extra": "forbid"}

    def initialize(self, concurrency_group: ConcurrencyGroup) -> None:
        """Adopt an externally-owned concurrency group and pre-warm the first process.

        Must be called once, at startup, before any :meth:`call` (a call before
        this raises :class:`MngrCallerNotInitializedError`). The concurrency group
        is supplied from the outside and owns the lifetime of every warm process.

        Non-blocking and idempotent: records the group and dispatches a tracked
        thread that spawns the first warm process (which pays mngr's import cost
        off the request path).
        """
        with self._lock:
            if self._is_initialized:
                return
            self._is_initialized = True
            self._is_stopped = False
            self._concurrency_group = concurrency_group
        concurrency_group.start_new_thread(
            self._ensure_warm_process_exists,
            name="mngr-caller-prewarm",
            is_checked=False,
            # Best-effort warmup: if spawning fails, the first real call will
            # simply spawn (and wait for) its own warm process.
            on_failure=lambda exc: logger.opt(exception=True).error("mngr warm-process pre-warm failed: {}", exc),
        )

    def _get_concurrency_group(self) -> ConcurrencyGroup:
        """Return the externally-owned concurrency group recorded by :meth:`initialize`.

        Raises :class:`MngrCallerNotInitializedError` when :meth:`initialize` has
        not been called: the caller never creates its own group, so calls are
        refused until one is supplied from the outside. Raises
        :class:`_MngrCallerStoppedError` once :meth:`stop` has run.
        """
        with self._lock:
            if self._is_stopped:
                raise _MngrCallerStoppedError("MngrCaller was stopped")
            if self._concurrency_group is None:
                raise MngrCallerNotInitializedError(
                    "MngrCaller.call() requires initialize(concurrency_group) to be called first"
                )
            return self._concurrency_group

    def _spawn_warm_process(self) -> _WarmMngrProcess:
        """Launch a fresh warm ``mngr`` process connected by an anonymous socketpair.

        Creates a connected ``socketpair``, passes the child's end (by fd) into the
        spawned process, and keeps the parent's end. The connection is live from
        the moment the child is forked, so there is nothing to wait for: a request
        sent now simply buffers until the child finishes importing ``mngr``.
        """
        concurrency_group = self._get_concurrency_group()
        parent_connection, child_connection = Pipe(duplex=True)
        is_spawn_successful = False
        try:
            child_fd = child_connection.fileno()
            os.set_inheritable(child_fd, True)
            command = [sys.executable, "-m", _WARM_SERVER_MODULE, str(child_fd)]
            # The warm process exits on its own (after one request) or is
            # terminated; its non-zero exit on termination is expected, so it is
            # not group-checked. ``run_process_in_background`` returns only after
            # the child has been forked (and thus has inherited ``child_fd``), so
            # closing the parent's copy below is race-free.
            running_process = concurrency_group.run_process_in_background(
                command,
                is_checked_by_group=False,
                pass_fds=(child_fd,),
                shutdown_timeout_sec=_SIGTERM_GRACE_SECONDS,
            )
            warm_process = _WarmMngrProcess(
                connection=parent_connection, running_process=running_process, concurrency_group=concurrency_group
            )
            is_spawn_successful = True
            return warm_process
        finally:
            # Always drop the parent's copy of the child's end so that, when the
            # child dies, the parent's ``recv`` sees EOF rather than hanging. On
            # failure also close the parent's end, which no warm process owns.
            child_connection.close()
            if not is_spawn_successful:
                parent_connection.close()

    def _store_or_terminate_warm_process(self, warm_process: _WarmMngrProcess) -> None:
        """Keep ``warm_process`` as the idle one, or terminate it if it is not wanted.

        It is not wanted when an idle one already exists, or when the caller is no
        longer attached to the group that spawned it: a spawn that was in flight
        when :meth:`stop` ran would otherwise be stored after ``stop`` cleared the
        idle slot, and nothing would ever terminate it.
        """
        process_to_terminate: _WarmMngrProcess | None = None
        with self._lock:
            if self._warm_process is None and self._concurrency_group is warm_process.concurrency_group:
                self._warm_process = warm_process
            else:
                process_to_terminate = warm_process
        if process_to_terminate is not None:
            process_to_terminate.terminate(is_after_call_timeout=False)

    def _ensure_warm_process_exists(self) -> None:
        """Spawn an idle warm process if none is currently waiting."""
        with self._lock:
            if self._warm_process is not None:
                return
        self._store_or_terminate_warm_process(self._spawn_warm_process())

    def _claim_warm_process(self) -> _WarmMngrProcess:
        """Take the idle warm process for use, then spawn its replacement.

        If no warm process is waiting yet (a cold call), spawn one to use now. In
        both cases a fresh replacement is spawned so the next call finds one ready.
        """
        with self._lock:
            claimed_process = self._warm_process
            self._warm_process = None
        if claimed_process is None:
            claimed_process = self._spawn_warm_process()
        try:
            replacement_process = self._spawn_warm_process()
        except _MngrCallerStoppedError:
            # ``stop`` ran between the claim and the replacement spawn; the call will
            # not use the claimed process, so nothing else would terminate it.
            claimed_process.terminate(is_after_call_timeout=False)
            raise
        self._store_or_terminate_warm_process(replacement_process)
        return claimed_process

    def call(
        self,
        argv: Sequence[str],
        timeout: float | None = None,
        env_overrides: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> MngrCallResult:
        """Run ``mngr <argv>`` in a pre-warmed process and return its result.

        ``argv`` is the argument vector *after* the ``mngr`` program name (e.g.
        ``["message", "-m", "hi", "--", "agent"]``). ``env_overrides`` are applied
        to the warm process's ``os.environ`` before the CLI runs. ``cwd``, when
        given, is the directory the warm process ``chdir``s into before running
        the CLI (used by callers whose config resolution must not depend on the
        Imbue Studio backend's cwd). On timeout the warm process is terminated and a
        result with ``is_timed_out=True`` and a non-zero ``returncode`` is
        returned. After :meth:`stop` no process is spawned and a failed result
        is returned.

        Only the branch below that hands back what the CLI printed sets
        ``is_mngr_output``; the ones that write their own stderr because no
        result came back leave it false, and so must any added later.

        Under profiling the call is one span, the source of a per-hop flow the
        warm process's root span is the target of, and the events the process
        hands back are written into the trace under its own pid.
        """
        resolved_timeout = self.default_timeout_seconds if timeout is None else timeout
        profiler = get_profiler()
        with profiler.span("mngr_caller.call", command=" ".join(_command_tokens(argv))) as span:
            if profiler.is_enabled:
                span.set_flow_out(span.context.span_id)
                profiling: _WarmRequestProfiling | None = (render_traceparent(span.context), time.perf_counter_ns())
            else:
                profiling = None
            try:
                warm_process = self._claim_warm_process()
            except _MngrCallerStoppedError:
                logger.debug("Refused mngr {} because the mngr caller was stopped", " ".join(_command_tokens(argv)))
                span.add_args(is_caller_stopped=True)
                return MngrCallResult(returncode=1, stderr=_STOPPED_CALLER_STDERR)
            connection = warm_process.connection
            request: _WarmRequest = (tuple(argv), dict(env_overrides or {}), cwd, profiling)
            # Always reap the claimed warm process (normally it exits on its own after
            # responding; on an exec failure or a hang it must be terminated). On a
            # cold call the warm process may still be importing ``mngr`` -- the request
            # buffers in the socket and ``poll`` simply waits for the response.
            is_timed_out = False
            try:
                connection.send(request)
                if connection.poll(resolved_timeout):
                    try:
                        returncode, stdout, stderr, child_profiling = connection.recv()
                    except EOFError:
                        return MngrCallResult(
                            returncode=1,
                            stderr="mngr warm process exited without returning a result",
                        )
                    if child_profiling is not None:
                        _record_child_profiling(span, child_profiling)
                    return MngrCallResult(returncode=returncode, stdout=stdout, stderr=stderr, is_mngr_output=True)
                is_timed_out = True
                span.add_args(is_timed_out=True)
                return MngrCallResult(
                    returncode=_TIMEOUT_RETURNCODE,
                    is_timed_out=True,
                    stderr=f"mngr {' '.join(argv)} timed out after {resolved_timeout:.0f}s",
                )
            finally:
                warm_process.terminate(is_after_call_timeout=is_timed_out)

    def stop(self) -> None:
        """Terminate the idle warm process and refuse further calls until :meth:`initialize`.

        Safe to call when nothing was started. The concurrency group is owned by
        the caller of :meth:`initialize`, so this only terminates the idle warm
        process (the group's own teardown reaps anything still tracked) and
        clears the recorded group. It runs during shutdown while requests may
        still be in flight, so a later :meth:`call` returns a failed result
        rather than raising :class:`MngrCallerNotInitializedError`, until
        :meth:`initialize` is called again.
        """
        with self._lock:
            idle_process = self._warm_process
            self._warm_process = None
            self._concurrency_group = None
            self._is_initialized = False
            self._is_stopped = True
        if idle_process is not None:
            idle_process.terminate(is_after_call_timeout=False)


def _record_child_profiling(span: SpanHandle, child_profiling: _WarmResultProfiling) -> None:
    """Put the warm process's timings on the call's span and its events into the trace, under the process's own pid."""
    events, startup_wait_us, run_us = child_profiling
    child_pid = next((event["pid"] for event in events if "pid" in event), None)
    span.add_args(child_pid=child_pid, startup_wait_us=startup_wait_us, run_us=run_us)
    get_profiler().write_foreign_events(events)


_DEFAULT_CALLER_HOLDER: dict[str, MngrCaller | None] = {"caller": None}
_DEFAULT_CALLER_LOCK = threading.Lock()


def get_default_mngr_caller() -> MngrCaller:
    """Return the shared, process-wide :class:`MngrCaller` singleton.

    Constructing it is cheap and does not spawn any warm process; call
    :meth:`MngrCaller.initialize` (once, at startup) to adopt a concurrency group
    and spawn the first warm process ahead of the first real invocation.
    """
    with _DEFAULT_CALLER_LOCK:
        if _DEFAULT_CALLER_HOLDER["caller"] is None:
            _DEFAULT_CALLER_HOLDER["caller"] = MngrCaller()
        return _DEFAULT_CALLER_HOLDER["caller"]


def _main() -> None:
    connection_fd = int(sys.argv[1])
    _run_warm_mngr_server(connection_fd)


if __name__ == "__main__":
    _main()
