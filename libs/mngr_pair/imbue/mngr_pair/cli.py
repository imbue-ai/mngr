import signal
import threading
from collections.abc import Generator
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import Final
from typing import assert_never

import click
from click_option_group import optgroup
from loguru import logger
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ConcurrencyGroupError
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.mngr.api.discover import discover_hosts_and_agents
from imbue.mngr.api.find import ensure_host_started
from imbue.mngr.api.find import filter_one_host
from imbue.mngr.api.find import resolve_to_started_host_and_agent
from imbue.mngr.api.providers import get_provider_instance
from imbue.mngr.cli.address_params import AGENT_ADDRESS
from imbue.mngr.cli.address_params import HOST_ADDRESS
from imbue.mngr.cli.address_params import HOST_LOCATION_ADDRESS
from imbue.mngr.cli.agent_utils import find_agent_by_address_or_interactively
from imbue.mngr.cli.common_opts import add_common_options
from imbue.mngr.cli.common_opts import setup_command_context
from imbue.mngr.cli.help_formatter import CommandHelpMetadata
from imbue.mngr.cli.help_formatter import add_pager_help_option
from imbue.mngr.cli.output_helpers import emit_event
from imbue.mngr.cli.output_helpers import emit_info
from imbue.mngr.cli.output_helpers import write_human_line
from imbue.mngr.config.data_types import CommonCliOptions
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.config.data_types import OutputOptions
from imbue.mngr.errors import MngrError
from imbue.mngr.errors import UserInputError
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import AgentAddress
from imbue.mngr.primitives import ConflictMode
from imbue.mngr.primitives import HostAddress
from imbue.mngr.primitives import HostLocationAddress
from imbue.mngr.primitives import OutputFormat
from imbue.mngr.primitives import SyncDirection
from imbue.mngr.primitives import UncommittedChangesMode
from imbue.mngr.utils.git_utils import find_git_worktree_root
from imbue.mngr.utils.thread_cleanup import start_mngr_thread
from imbue.mngr_pair.api import HostLockFileAgeReader
from imbue.mngr_pair.api import LockFileAge
from imbue.mngr_pair.api import LockFileAgeReader
from imbue.mngr_pair.api import StaleLockFile
from imbue.mngr_pair.api import TransferProgress
from imbue.mngr_pair.api import UnisonSyncer
from imbue.mngr_pair.api import pair_files
from imbue.mngr_pair.remote import SshEndpoint


class PairCliOptions(CommonCliOptions):
    """Options passed from the CLI to the pair command."""

    source_pos: HostLocationAddress | None
    source: HostLocationAddress | None
    source_agent: AgentAddress | None
    source_host: HostAddress | None
    source_path: str | None
    target: str | None
    require_git: bool
    ignore_archives: bool
    links: bool
    local_deletions: bool
    start: bool
    sync_direction: str
    conflict: str
    uncommitted_changes: str
    include: tuple[str, ...]
    exclude: tuple[str, ...]


def _emit_pair_started(
    source_path: Path,
    target_path: Path,
    output_opts: OutputOptions,
) -> None:
    """Emit a message when pairing starts."""
    data = {
        "source_path": str(source_path),
        "target_path": str(target_path),
    }
    match output_opts.output_format:
        case OutputFormat.JSON | OutputFormat.JSONL:
            emit_event("pair_started", data, output_opts.output_format)
        case OutputFormat.HUMAN:
            write_human_line("Pairing {} <-> {}", source_path, target_path)
        case _ as unreachable:
            assert_never(unreachable)


def _emit_pair_syncing(output_opts: OutputOptions) -> None:
    """Emit a message once unison is up and the two replicas are actually being watched.

    Distinct from ``pair_started``, which is emitted before any work happens.
    Everything between the two can still fail (resolving a compatible unison on
    a remote host, the initial git reconciliation, the SSH handshake), so a
    programmatic caller needs this second event to tell "starting" from
    "syncing". It is emitted when unison says it has reached both replicas and
    is comparing them, not when the process is spawned: a run can still die in
    its handshake, or on a lock file, before it ever watches anything.
    """
    data: dict[str, str] = {}
    match output_opts.output_format:
        case OutputFormat.JSON | OutputFormat.JSONL:
            emit_event("pair_syncing", data, output_opts.output_format)
        case OutputFormat.HUMAN:
            write_human_line("Sync started. Press Ctrl+C to stop.")
        case _ as unreachable:
            assert_never(unreachable)


class PairActivityReporter(MutableModel):
    """Turns what unison says about a run into ``pair_syncing`` and ``pair_transferring`` events.

    A sync spends nearly all its life up but idle, so "running" and "moving
    bytes right now" are different facts and a consumer wants both. The edges
    always report; between them, unison's own progress numbers ride along at
    the interval ``UnisonSyncer`` throttles them to, so a consumer can say how
    far through a transfer is without measuring anything itself.
    """

    output_opts: OutputOptions = Field(frozen=True, description="Where and how to write the event")

    def on_sync_up(self) -> None:
        _emit_pair_syncing(self.output_opts)

    def on_transfer_change(self, is_transferring: bool, progress: TransferProgress | None) -> None:
        data: dict[str, object] = {"is_transferring": is_transferring}
        if progress is not None:
            data["bytes_done"] = progress.bytes_done
            data["bytes_total"] = progress.bytes_total
        match self.output_opts.output_format:
            case OutputFormat.JSON | OutputFormat.JSONL:
                emit_event("pair_transferring", data, self.output_opts.output_format)
            case OutputFormat.HUMAN:
                write_human_line(_transfer_human_line(is_transferring, progress))
            case _ as unreachable:
                assert_never(unreachable)


_BYTE_UNITS: Final[tuple[str, ...]] = ("B", "KB", "MB", "GB", "TB")

_SSH_STDERR_LINES_QUOTED: Final[int] = 20

# How long to wait before starting unison again after it lost its connection:
# the first entry after a run that had reached the host, then one step further
# along for every run since that could not. Starting unison is not cheap -- an
# ssh handshake and a full walk of both replicas -- so this is a guard against
# doing it in a tight loop against a host whose port answers but whose unison
# does not; a network that is simply gone is waited out by probing instead.
_RECONNECT_DELAYS_SECONDS: Final[tuple[float, ...]] = (1.0, 2.0, 5.0, 10.0)

# How old a lock file unison refused to run over has to be before it is taken
# as left behind rather than held. A live unison takes its archive lock two or
# three times per pass, each time for about five round trips to the host plus
# the write of the archive: measured at 0.6 to 1.4 s with the host a Modal
# sandbox 100 to 270 ms away, for archives of 1,000 to 100,000 files, and at
# 140 ms with both ends on one machine. A lock younger than this may still be
# such a unison's, so it is waited out rather than ignored; see
# ``judge_lock_files``. A whole number of seconds: the host reports a lock's
# age in whole seconds, and only then is a lock waited out until this age sure
# to read as at least this old afterwards.
STALE_LOCK_AGE_SECONDS: Final[float] = 30.0

# While the host is not answering, its ssh port is asked for a TCP connection
# this often, each attempt given this long. One SYN every two seconds costs
# nothing, and brings the sync back within seconds of the network doing so.
_HOST_PROBE_INTERVAL_SECONDS: Final[float] = 2.0
_HOST_PROBE_TIMEOUT_SECONDS: Final[float] = 3.0


@pure
def format_byte_size(byte_count: int) -> str:
    """``byte_count`` for a person to read, in the units unison measured it in.

    Powers of 1024 under decimal names, which is what a file manager shows and
    what the number came from; one decimal place above bytes, because a
    transfer that reads "1.4 GB" is more use than one that reads "1 GB".
    """
    size = float(byte_count)
    for unit in _BYTE_UNITS:
        if abs(size) < 1024.0 or unit == _BYTE_UNITS[-1]:
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    raise AssertionError("the loop above returns on its last unit")


def _transfer_human_line(is_transferring: bool, progress: TransferProgress | None) -> str:
    """What a terminal is told about a transfer, with unison's numbers when it gave any."""
    if not is_transferring:
        return "Up to date."
    if progress is None:
        return "Transferring..."
    return "Transferring... ({} of {})".format(
        format_byte_size(progress.bytes_done), format_byte_size(progress.bytes_total)
    )


def _emit_pair_reconnecting(reason: str, output_opts: OutputOptions) -> None:
    """Emit a message when unison has lost its connection and will be started again once the host answers.

    ``reason`` is what unison and ssh said about the loss, so a caller showing
    the sync as reconnecting can also say why.
    """
    data: dict[str, object] = {"reason": reason}
    match output_opts.output_format:
        case OutputFormat.JSON | OutputFormat.JSONL:
            emit_event("pair_reconnecting", data, output_opts.output_format)
        case OutputFormat.HUMAN:
            write_human_line("Lost the connection to the host; reconnecting once it answers again. {}", reason)
        case _ as unreachable:
            assert_never(unreachable)


def _emit_pair_clearing_stale_locks(lock_files: Sequence[LockFileAge], output_opts: OutputOptions) -> None:
    """Emit a message when unison refused to run over lock files that are older than any save could be, and is being started again past them.

    ``lock_files`` are the files unison named, each on the host it is on and
    with its age, so a caller can say what is being cleared and where.
    """
    data: dict[str, object] = {"lock_files": _lock_files_as_data(lock_files)}
    match output_opts.output_format:
        case OutputFormat.JSON | OutputFormat.JSONL:
            emit_event("pair_clearing_stale_locks", data, output_opts.output_format)
        case OutputFormat.HUMAN:
            write_human_line(
                "unison found archive lock files left by an interrupted earlier run; starting it again past them. {}",
                _describe_lock_file_ages(lock_files),
            )
        case _ as unreachable:
            assert_never(unreachable)


def _emit_pair_waiting_for_lock(
    lock_files: Sequence[LockFileAge], wait_seconds: float, output_opts: OutputOptions
) -> None:
    """Emit a message when unison refused to run over lock files young enough to be another unison's, which are being given time to go away.

    ``wait_seconds`` is how long until the youngest of them is old enough to be
    taken as left behind, which is when unison is started again.
    """
    data: dict[str, object] = {"lock_files": _lock_files_as_data(lock_files), "wait_seconds": wait_seconds}
    match output_opts.output_format:
        case OutputFormat.JSON | OutputFormat.JSONL:
            emit_event("pair_waiting_for_lock", data, output_opts.output_format)
        case OutputFormat.HUMAN:
            write_human_line(
                "unison found archive lock files that another unison may still hold; "
                "trying again in {:.1f} s unless they have gone by then. {}",
                wait_seconds,
                _describe_lock_file_ages(lock_files),
            )
        case _ as unreachable:
            assert_never(unreachable)


@pure
def _lock_files_as_data(lock_files: Sequence[LockFileAge]) -> list[dict[str, object]]:
    return [
        {"path": str(age.lock_file.path), "host": age.lock_file.host, "age_seconds": age.age_seconds}
        for age in lock_files
    ]


def _emit_pair_stopped(output_opts: OutputOptions) -> None:
    """Emit a message when pairing stops."""
    data: dict[str, str] = {}
    match output_opts.output_format:
        case OutputFormat.JSON | OutputFormat.JSONL:
            emit_event("pair_stopped", data, output_opts.output_format)
        case OutputFormat.HUMAN:
            write_human_line("Pairing stopped")
        case _ as unreachable:
            assert_never(unreachable)


@pure
def _with_ssh_report(message: str, ssh_stderr: str) -> str:
    """``message`` with ssh's side of it when there is one.

    unison reports a lost connection as just that, and the reason -- a refused
    key, a host that went away -- is in what ssh wrote. Only the end of it is
    quoted: a long-running session can accumulate plenty that is beside the point.
    """
    ssh_lines = ssh_stderr.strip().splitlines()
    if not ssh_lines:
        return message
    quoted = "\n".join(ssh_lines[-_SSH_STDERR_LINES_QUOTED:])
    return f"{message}. ssh reported:\n{quoted}"


@pure
def _describe_lock_files(lock_files: Sequence[StaleLockFile]) -> str:
    """The lock files unison named, one per line with its host."""
    return "Lock files:\n" + "\n".join(f"{lock_file.path} on host {lock_file.host}" for lock_file in lock_files)


@pure
def _describe_lock_file_ages(lock_files: Sequence[LockFileAge]) -> str:
    """The lock files unison named, one per line with its host and how old it was found to be."""
    lines = []
    for age in lock_files:
        found = "gone" if age.age_seconds is None else f"{age.age_seconds:.1f} s old"
        lines.append(f"{age.lock_file.path} on host {age.lock_file.host}, {found}")
    return "Lock files:\n" + "\n".join(lines)


def describe_unison_exit(exit_code: int, ssh_stderr: str, stale_lock_files: Sequence[StaleLockFile]) -> str:
    """The error for a unison that ended on its own.

    ``stale_lock_files`` is what unison named if it refused to run over archive
    lock files: unison explains that only on its stderr, which otherwise goes
    no further than the debug log, so the user would be left with a bare exit
    code and a sync that fails the same way every time.
    """
    if stale_lock_files:
        return _with_ssh_report(
            f"Unison exited with code {exit_code} because its archives are locked. "
            f"{_describe_lock_files(stale_lock_files)}",
            ssh_stderr,
        )
    return _with_ssh_report(f"Unison exited with code {exit_code}", ssh_stderr)


def describe_lost_connection(ssh_stderr: str) -> str:
    """The reason a sync is reconnecting: unison lost the host, and what ssh said about it."""
    return _with_ssh_report("Unison lost its connection to the host", ssh_stderr)


class SyncStopSignal(MutableModel):
    """What the command waits on while a sync runs: unison ending, or a SIGTERM.

    The obvious implementation -- block in ``UnisonSyncer.wait`` and have the
    SIGTERM handler raise ``KeyboardInterrupt`` -- is broken, and quietly. That
    wait blocks in ``Thread.join``, and CPython's bpo-45274 handling marks a
    joined thread *stopped* when a signal handler raises out of the join, even
    though the thread is still running. The teardown that follows then reads
    the unison-watching thread as already finished and never signals unison, so
    the command exits and leaves unison syncing the user's folders behind it.

    So nothing is ever raised into that join. A thread does the waiting, the
    signal handler only sets a flag, and the command waits on this event --
    leaving the join, and therefore the teardown, intact.
    """

    model_config = {"arbitrary_types_allowed": True}

    syncer: UnisonSyncer = Field(frozen=True, description="The sync being waited on")
    is_stop_requested: bool = Field(default=False, description="A signal asked for the sync to stop")
    exit_code: int | None = Field(default=None, description="Unison's exit code, once it has ended on its own")
    _event: threading.Event = PrivateAttr(default_factory=threading.Event)

    def on_signal(self, signal_number: int, frame: FrameType | None) -> None:
        """Signal handler: record the request and wake the command. Raises nothing."""
        self.is_stop_requested = True
        self._event.set()

    def wait_for_syncer(self) -> None:
        """Thread body: wait for unison to end on its own, then wake the command."""
        try:
            self.exit_code = self.syncer.wait()
        except ConcurrencyGroupError as e:
            logger.warning("Could not wait on the unison process: {}", e)
            self.exit_code = 1
        finally:
            self._event.set()

    def wait(self) -> None:
        """Block until unison ends or a signal asks for the sync to stop."""
        self._event.wait()

    def wait_for_stop(self, timeout: float) -> bool:
        """Block for up to ``timeout`` seconds unless a stop is asked for first, and say whether one was."""
        self._event.wait(timeout=timeout)
        return self.is_stop_requested

    def reset_for_next_run(self) -> None:
        """Forget the run of unison that just ended, ahead of starting another.

        A stop asked for before this ran is kept: the handler runs on this
        thread, so it has either run entirely before the event is cleared --
        in which case the flag it set is seen here and the event set again --
        or runs entirely after, and sets the cleared event itself.
        """
        self.exit_code = None
        self._event.clear()
        if self.is_stop_requested:
            self._event.set()


def has_stopped_at_a_lock(syncer: UnisonSyncer, was_ignoring_locks: bool) -> bool:
    """Whether a unison that ended on its own refused to run over an archive lock, and the lock is worth examining.

    Only a run that was not already told to ignore locks counts: one that was
    cannot have stopped at a lock, and the check keeps this from ever looping.
    """
    return syncer.is_archive_locked and not was_ignoring_locks


class LockFileVerdict(FrozenModel):
    """What to do about the lock files a run of unison refused to run over; see :func:`judge_lock_files`."""

    is_stale: bool = Field(
        description="Every file is older than any save could be, so unison is started again told to ignore them"
    )
    wait_seconds: float = Field(
        description=(
            "How long to wait before starting unison again plainly, when not stale: until the "
            "youngest file would be old enough to be stale, or no time at all when none is left"
        )
    )


@pure
def judge_lock_files(lock_files: Sequence[LockFileAge], stale_after_seconds: float) -> LockFileVerdict:
    """Decide between ignoring the lock files unison named and giving whatever holds them time to let go.

    A lock file is nothing but an empty file whose age says when it was taken:
    unison records nothing of its holder in it, and no process keeps it open.
    One older than ``stale_after_seconds`` has outlived any save and so has
    been left behind by a unison that died holding it, which is the case to
    get past. A younger one may be held by a unison that is saving right now
    -- another pairing of the same two directories, or a server of ours that
    the lost connection has not yet reached -- and ignoring it would let two
    unisons write one archive, so it is given until it would be that old. The
    plain run after that wait either finds it gone, or refuses again and finds
    it old. Files that are gone already were released, and need no wait.
    """
    present_ages = [age.age_seconds for age in lock_files if age.age_seconds is not None]
    if not present_ages:
        return LockFileVerdict(is_stale=False, wait_seconds=0.0)
    youngest = min(present_ages)
    if youngest >= stale_after_seconds:
        return LockFileVerdict(is_stale=True, wait_seconds=0.0)
    return LockFileVerdict(is_stale=False, wait_seconds=stale_after_seconds - youngest)


def is_worth_reconnecting(syncer: UnisonSyncer) -> bool:
    """Whether a unison that ended on its own should be started again.

    Only for a connection that worked and then went away. unison reports a
    connection that never came up in the same words, but there the cause is
    something starting again will not change -- a refused key, no unison on
    the host, a host that is not there -- and the user is better told at once.
    """
    return syncer.is_connection_lost and syncer.has_ever_connected


@pure
def reconnect_delay_seconds(failed_runs_since_connected: int) -> float:
    """How long to wait before the next run of unison.

    ``failed_runs_since_connected`` counts the runs that ended without ever
    reaching the host since one last did; the run that lost a working
    connection counts zero and is retried almost at once.
    """
    index = min(failed_runs_since_connected, len(_RECONNECT_DELAYS_SECONDS) - 1)
    return _RECONNECT_DELAYS_SECONDS[index]


def wait_until_host_answers(endpoint: SshEndpoint | None, stop_signal: SyncStopSignal, delay_seconds: float) -> bool:
    """Block until the host's ssh port accepts a connection, and say whether it did rather than a stop arriving.

    ``delay_seconds`` passes first in any case; see ``_RECONNECT_DELAYS_SECONDS``.
    A pairing with no remote host (``endpoint`` None) has nothing to probe and
    is ready once that has passed.
    """
    if stop_signal.wait_for_stop(delay_seconds):
        return False
    while endpoint is not None and not endpoint.accepts_connections(_HOST_PROBE_TIMEOUT_SECONDS):
        if stop_signal.wait_for_stop(_HOST_PROBE_INTERVAL_SECONDS):
            return False
    return True


def supervise_sync(
    syncer: UnisonSyncer,
    stop_signal: SyncStopSignal,
    output_opts: OutputOptions,
    cg: ConcurrencyGroup,
    age_reader: LockFileAgeReader,
    stale_lock_age_seconds: float = STALE_LOCK_AGE_SECONDS,
) -> int | None:
    """Keep ``syncer``'s unison running until a stop is asked for, starting it again when it loses its connection or stops at a lock file left behind.

    unison itself exits on a lost connection -- its repeat mode has code to
    start over, but upstream has it disabled "until a better retry strategy is
    devised" -- so this is where a sync survives a laptop sleeping or a
    network going away for a while. A ``pair_reconnecting`` event (and in
    human output a line) says so each time, with the reason; unison is started
    again once the host's ssh port answers, and ``pair_syncing`` is emitted
    again once it is back up.

    A unison that refuses to run over an archive lock file has its files aged
    by ``age_reader``; see ``judge_lock_files`` for the decision. Files older than
    ``stale_lock_age_seconds`` were left by a killed unison, and unison is
    started again at once told to ignore them, after a
    ``pair_clearing_stale_locks`` event naming them; the reconnect above runs
    into exactly that when the host's unison was the one killed. Younger ones
    are given until they would be that old, after a ``pair_waiting_for_lock``
    event, and unison is then started again plainly. A refusal that names no
    file cannot be judged and ends the pairing. ``pair_syncing`` itself is
    emitted by the syncer, once a run has reached both replicas, so a run that
    dies first never announces a sync that was not there.

    Returns None when a stop was asked for, and otherwise the exit code of a
    unison that ended for a reason starting again would not help with, which
    the caller reports.
    """
    failed_runs_since_connected = 0
    is_ignoring_locks = False
    while not stop_signal.is_stop_requested:
        start_mngr_thread(
            concurrency_group=cg,
            target=stop_signal.wait_for_syncer,
            name="mngr-pair-syncer-waiter",
            daemon=True,
            is_checked=False,
        )
        stop_signal.wait()
        if stop_signal.is_stop_requested:
            return None
        exit_code = stop_signal.exit_code
        if exit_code in (None, 0):
            return exit_code
        if has_stopped_at_a_lock(syncer, is_ignoring_locks):
            if not syncer.stale_lock_files:
                return exit_code
            lock_files = age_reader.read(syncer.stale_lock_files)
            verdict = judge_lock_files(lock_files, stale_lock_age_seconds)
            stop_signal.reset_for_next_run()
            if verdict.is_stale:
                _emit_pair_clearing_stale_locks(lock_files, output_opts)
                is_ignoring_locks = True
                syncer.start(is_ignoring_locks=True)
                continue
            if verdict.wait_seconds > 0:
                _emit_pair_waiting_for_lock(lock_files, verdict.wait_seconds, output_opts)
                if stop_signal.wait_for_stop(verdict.wait_seconds):
                    return None
            else:
                logger.info("The lock files unison refused to run over are gone; starting it again")
            is_ignoring_locks = False
            syncer.start(is_ignoring_locks=False)
            continue
        if not is_worth_reconnecting(syncer):
            return exit_code
        failed_runs_since_connected = 0 if syncer.is_connected_in_this_run else failed_runs_since_connected + 1
        _emit_pair_reconnecting(describe_lost_connection(syncer.read_ssh_stderr()), output_opts)
        stop_signal.reset_for_next_run()
        delay_seconds = reconnect_delay_seconds(failed_runs_since_connected)
        if wait_until_host_answers(syncer.remote_endpoint, stop_signal, delay_seconds):
            is_ignoring_locks = False
            syncer.start(is_ignoring_locks=False)
    return None


@contextmanager
def _sigterm_requests_stop(stop_signal: SyncStopSignal) -> Generator[None, None, None]:
    """Make SIGTERM ask the sync to stop, the way Ctrl+C does.

    Without this, SIGTERM kills the command outright: the teardown never runs
    and unison is left behind still syncing, with nothing watching it. A
    program that starts a pairing stops it that way, having no terminal to
    type Ctrl+C at.
    """
    previous_handler = signal.signal(signal.SIGTERM, stop_signal.on_signal)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous_handler)


def _resolve_started_host(
    host_address: HostAddress, is_start_desired: bool, mngr_ctx: MngrContext
) -> OnlineHostInterface:
    """Bring the host named by ``host_address`` online, naming no agent on it.

    Raises :class:`UserInputError` when the address matches no host or more than
    one, and when the host is offline and starting it was not asked for.
    """
    outcome = discover_hosts_and_agents(
        mngr_ctx,
        provider_names=None,
        agent_identifiers=None,
        include_destroyed=False,
        reset_caches=False,
    )
    host_ref = filter_one_host(host_address, list(outcome.agents_by_host.keys()))
    provider = get_provider_instance(host_ref.provider_name, mngr_ctx)
    online_host, _was_started = ensure_host_started(
        provider.get_host(host_ref.host_id), is_start_desired=is_start_desired, provider=provider
    )
    return online_host


def _resolve_source(
    source_address: AgentAddress | None,
    source_subpath: Path | None,
    opts: PairCliOptions,
    mngr_ctx: MngrContext,
) -> tuple[AgentInterface | None, OnlineHostInterface, Path]:
    """Resolve what is being paired with, and the absolute path on its side.

    Naming only a host pairs with the host itself: no agent is resolved, none
    has to exist, and ``--source-path`` must therefore be absolute, since there
    is no agent work directory for a relative one to be relative to. Naming an
    agent (or naming nothing, and picking one) keeps that agent's work directory
    as the default source.
    """
    if source_address is None and opts.source_host is not None:
        if source_subpath is None or not source_subpath.is_absolute():
            raise UserInputError(
                "Pairing with a host rather than an agent needs an absolute --source-path, "
                "because there is no agent work directory to resolve a relative one against."
            )
        if opts.require_git:
            raise UserInputError(
                "Git sync needs an agent to sync with; pass --no-require-git to pair with a host, "
                "or name an agent instead of only a host."
            )
        return None, _resolve_started_host(opts.source_host, opts.start, mngr_ctx), source_subpath

    host_ref, agent_ref = find_agent_by_address_or_interactively(
        mngr_ctx=mngr_ctx,
        address=source_address,
        host_filter=opts.source_host,
    )
    agent, host = resolve_to_started_host_and_agent(
        host_ref=host_ref,
        agent_ref=agent_ref,
        allow_auto_start=opts.start,
        mngr_ctx=mngr_ctx,
    )
    if source_subpath is None:
        return agent, host, agent.work_dir
    if source_subpath.is_absolute():
        return agent, host, source_subpath
    return agent, host, agent.work_dir / source_subpath


@click.command()
@click.argument("source_pos", type=HOST_LOCATION_ADDRESS, default=None, required=False, metavar="SOURCE")
@optgroup.group("Source Selection")
@optgroup.option(
    "--source",
    "source",
    type=HOST_LOCATION_ADDRESS,
    help="Source specification: AGENT[@HOST[.PROVIDER]][:PATH]",
)
@optgroup.option("--source-agent", type=AGENT_ADDRESS, help="Source agent address (NAME[@HOST[.PROVIDER]])")
@optgroup.option("--source-host", type=HOST_ADDRESS, help="Source host address (HOST[.PROVIDER])")
@optgroup.option(
    "--source-path",
    help="Path within the agent's work directory, or an absolute path when pairing with a host",
)
@optgroup.group("Target")
@optgroup.option(
    "--target",
    "target",
    type=click.Path(),
    help="Local target directory [default: nearest git root or current directory]",
)
@optgroup.group("General")
@optgroup.option(
    "--links/--no-links",
    "links",
    default=True,
    show_default=True,
    help=(
        "Carry symbolic links inside the directories across. Turn off when the two sides are "
        "different machines, where a link's target need not mean the same thing on both."
    ),
)
@optgroup.option(
    "--local-deletions/--no-local-deletions",
    "local_deletions",
    default=True,
    show_default=True,
    help=(
        "Carry deletions into the local target. With --no-local-deletions nothing in the local "
        "target is ever deleted: a file deleted on the agent's side stays here, and a file moved "
        "there leaves its old name here too."
    ),
)
@optgroup.option(
    "--ignore-archives/--no-ignore-archives",
    "ignore_archives",
    default=False,
    show_default=True,
    help=(
        "Pair as though these two paths had never been paired before. For a caller that just "
        "created one of the directories, where any archive from a previous pairing describes "
        "a directory that no longer exists."
    ),
)
@optgroup.option(
    "--start/--no-start",
    "start",
    default=True,
    show_default=True,
    help="Automatically start the host if offline",
)
@optgroup.group("Git Handling")
@optgroup.option(
    "--require-git/--no-require-git",
    default=True,
    help="Require that both source and target are git repositories [default: require git]",
)
@optgroup.option(
    "--uncommitted-changes",
    type=click.Choice(["stash", "clobber", "merge", "fail"], case_sensitive=False),
    default="fail",
    show_default=True,
    help="How to handle uncommitted changes during initial git sync. The initial sync aborts immediately if unresolved conflicts exist, regardless of this setting.",
)
@optgroup.group("Sync Behavior")
@optgroup.option(
    "--sync-direction",
    type=click.Choice(["both", "forward", "reverse"], case_sensitive=False),
    default="both",
    show_default=True,
    help="Sync direction: both (bidirectional), forward (source->target), reverse (target->source)",
)
@optgroup.option(
    "--conflict",
    type=click.Choice(["newer", "source", "target", "ask"], case_sensitive=False),
    default="newer",
    show_default=True,
    help="Conflict resolution mode (only matters for bidirectional sync). 'newer' prefers the file with the more recent modification time (uses unison's -prefer newer; note that clock skew between machines can cause incorrect results). 'source' and 'target' always prefer that side. 'ask' prompts interactively [future].",
)
@optgroup.group("File Filtering")
@optgroup.option(
    "--include",
    multiple=True,
    help="Include files matching glob pattern [repeatable]",
)
@optgroup.option(
    "--exclude",
    multiple=True,
    help="Exclude files matching glob pattern [repeatable]",
)
@add_common_options
@click.pass_context
def pair(ctx: click.Context, **kwargs) -> None:
    mngr_ctx, output_opts, opts = setup_command_context(
        ctx=ctx,
        command_name="pair",
        command_class=PairCliOptions,
    )

    # Merge positional and named arguments (named option takes precedence)
    effective_source_loc: HostLocationAddress | None = opts.source if opts.source is not None else opts.source_pos

    # Build source agent address and sub-path
    source_address: AgentAddress | None = None
    source_subpath: Path | None = None
    if effective_source_loc is not None:
        if effective_source_loc.agent is not None:
            source_address = AgentAddress(agent=effective_source_loc.agent, host=effective_source_loc.host)
        source_subpath = effective_source_loc.path
    if opts.source_agent is not None:
        if source_address is not None and source_address != opts.source_agent:
            raise UserInputError("Cannot specify both --source and --source-agent with different values")
        source_address = opts.source_agent
    if opts.source_path is not None:
        explicit_source_path = Path(opts.source_path)
        if source_subpath is not None and source_subpath != explicit_source_path:
            raise UserInputError("Cannot specify both a subpath in source and --source-path")
        source_subpath = explicit_source_path

    # Determine target path
    if opts.target is not None:
        target_path = Path(opts.target)
    else:
        # Default to nearest git root, or current directory
        git_root = find_git_worktree_root(None, mngr_ctx.concurrency_group)
        target_path = git_root if git_root is not None else Path.cwd()

    # Find the agent, or the host on its own when only a host was named. A sync
    # is between two directories on two machines, and the agent is consulted for
    # nothing but git state -- so naming one is required only when git state is
    # in play, and pairing with a whole host needs no agent to exist at all.
    agent, host, source_path = _resolve_source(
        source_address=source_address,
        source_subpath=source_subpath,
        opts=opts,
        mngr_ctx=mngr_ctx,
    )

    if agent is None:
        emit_info(f"Pairing with host: {host.get_name()}", output_opts.output_format)
    else:
        emit_info(f"Pairing with agent: {agent.name}", output_opts.output_format)

    # Parse enum options
    sync_direction = SyncDirection(opts.sync_direction.upper())
    conflict_mode = ConflictMode(opts.conflict.upper())
    uncommitted_changes_mode = UncommittedChangesMode(opts.uncommitted_changes.upper())

    _emit_pair_started(source_path, target_path, output_opts)

    # Start the pair sync
    reporter = PairActivityReporter(output_opts=output_opts)
    try:
        with pair_files(
            agent=agent,
            host=host,
            agent_path=source_path,
            local_path=target_path,
            sync_direction=sync_direction,
            conflict_mode=conflict_mode,
            is_require_git=opts.require_git,
            uncommitted_changes=uncommitted_changes_mode,
            exclude_patterns=opts.exclude,
            include_patterns=opts.include,
            cg=mngr_ctx.concurrency_group,
            is_ignoring_archives=opts.ignore_archives,
            is_syncing_links=opts.links,
            is_local_deletion_blocked=not opts.local_deletions,
            on_transfer_change=reporter.on_transfer_change,
            on_sync_up=reporter.on_sync_up,
        ) as syncer:
            stop_signal = SyncStopSignal(syncer=syncer)
            with _sigterm_requests_stop(stop_signal):
                exit_code = supervise_sync(
                    syncer, stop_signal, output_opts, mngr_ctx.concurrency_group, HostLockFileAgeReader(host=host)
                )

            if exit_code not in (None, 0):
                raise MngrError(describe_unison_exit(exit_code, syncer.read_ssh_stderr(), syncer.stale_lock_files))
    except KeyboardInterrupt:
        logger.debug("Received keyboard interrupt")
    finally:
        _emit_pair_stopped(output_opts)


# Register help metadata for git-style help formatting
CommandHelpMetadata(
    key="pair",
    one_line_description="Continuously sync files between an agent and local directory [experimental]",
    synopsis="mngr pair [SOURCE] [--source <SOURCE>] [--target <DIR>] [--sync-direction <DIR>] [--conflict <MODE>] [--include PATTERN] [--exclude PATTERN] [--[no-]start] [--[no-]ignore-archives] [--[no-]links] [--[no-]local-deletions]",
    description="""This command establishes a bidirectional file sync between an agent's working
directory and a local directory. Changes are watched and synced in real-time.

If git repositories exist on both sides, the command first synchronizes git
state (branches and commits) before starting the continuous file sync.

Remote agents are supported. unison is a client/server protocol, so pairing
with a remote agent runs a second unison on the host over mngr's own SSH
transport. mngr uses whatever usable unison is already installed there, and
otherwise installs a pinned static build into ~/.mngr/bin on the host. Both
ends need unison 2.54 or newer -- older versions start over by themselves
after a lost connection, which mngr handles instead -- along with the
unison-fsmonitor helper that unison watches for changes
through. The unison packaged by Debian and Ubuntu has no such helper, so it
does not count as usable. mngr only installs that build for Linux x86_64
(upstream publishes no Linux arm64 binary at all), so on any other platform
both binaries have to be installed by hand.

A sync survives losing its connection to a remote host -- a laptop that
slept, a network that went away -- as long as the host had answered once: unison
is started again as soon as the host answers, and the sync picks up where it was.
A unison killed outright while saving its archive (the host's, by a stopped
container or an out-of-memory kill; this computer's, by a kill) leaves a lock
file that would otherwise stop every later pairing of the same two directories.
mngr reads the age of the lock files unison names: one older than 30 seconds
has outlived any save, and unison is started again past it; a younger one may
be held by a unison that is saving right now, so mngr waits until it would be
that old and tries again plainly.

Press Ctrl+C to stop the sync.

During rapid concurrent edits, changes will be debounced to avoid partial writes [future].""",
    examples=(
        ("Pair with an agent", "mngr pair my-agent"),
        ("Pair to specific local directory", "mngr pair my-agent --target ./local-dir"),
        ("One-way sync (source to target)", "mngr pair my-agent --sync-direction=forward"),
        ("Prefer source on conflicts", "mngr pair my-agent --conflict=source"),
        ("Never delete local files", "mngr pair my-agent --no-local-deletions"),
        ("Filter to specific host", "mngr pair my-agent --source-host localhost"),
        ("Pair with an agent on a remote host", "mngr pair my-agent@my-vps"),
        ("Use --source-agent flag", "mngr pair --source-agent my-agent --target ./local-copy"),
    ),
    see_also=(
        ("rsync", "One-shot file sync between local and a remote host or agent"),
        ("git", "Push or pull git commits between local and a remote agent or host"),
        ("create", "Create a new agent"),
        ("list", "List agents to find one to pair with"),
    ),
).register()

add_pager_help_option(pair)
