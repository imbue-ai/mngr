import platform
import re
import shlex
import tempfile
import threading
import time
from abc import ABC
from abc import abstractmethod
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final
from typing import assert_never

from loguru import logger
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ProcessError
from imbue.concurrency_group.local_process import RunningProcess
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.mngr.api.git import GitContextInterface
from imbue.mngr.api.git import LocalGitContext
from imbue.mngr.api.git import RemoteGitContext
from imbue.mngr.api.git import git_fetch
from imbue.mngr.api.git import git_pull
from imbue.mngr.api.git import git_push
from imbue.mngr.api.git import stash_guard
from imbue.mngr.errors import MngrError
from imbue.mngr.interfaces.agent import AgentInterface
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.primitives import ConflictMode
from imbue.mngr.primitives import SyncDirection
from imbue.mngr.primitives import UncommittedChangesMode
from imbue.mngr.utils.deps import SystemDependency
from imbue.mngr.utils.git_utils import is_ancestor
from imbue.mngr_pair.remote import SshEndpoint
from imbue.mngr_pair.remote import SshWrapper
from imbue.mngr_pair.remote import UnisonRoot
from imbue.mngr_pair.remote import check_local_unison_version
from imbue.mngr_pair.remote import ensure_remote_unison
from imbue.mngr_pair.remote import write_ssh_wrapper_script

_GIT_FETCH_TIMEOUT_SECONDS: Final[float] = 30.0

# Told True when unison starts moving bytes, False when a pass settles: always
# for the first pass, so a caller learns the replicas are level even when that
# pass had nothing to move, and on every later pass that moved something.
TransferCallback = Callable[[bool, "TransferProgress | None"], None]

# How often a path-restricted sync rescans. unison normally watches its
# replicas through unison-fsmonitor, but that helper cannot cope with a replica
# narrowed by ``-path``: it fails every event with "No path was found" and
# nothing is ever propagated. Such a sync therefore polls instead. Two seconds
# keeps it feeling immediate while the scan stays cheap -- ``-path`` restricts
# what unison walks, so it is not rescanning the whole directory.
_PATH_RESTRICTED_POLL_SECONDS: Final[int] = 2

# What unison is told to skip while the git pass is reconciling the two
# repositories itself. Not a constant of pairing -- see where it is used.
_GIT_DIRECTORY_NAME: Final[str] = ".git"

# What unison prints as it moves between scanning and actually moving bytes.
# A sync spends nearly all its life idle, so "is it transferring right now?"
# is a different question from "is it running", and only these lines answer it.
_UNISON_TRANSFER_STARTED: Final[tuple[str, ...]] = ("Propagating updates", "[BGN] ")
_UNISON_TRANSFER_FINISHED: Final[tuple[str, ...]] = ("Synchronization complete", "Nothing to do")

# What unison prints once the server end has answered, and what it prints when
# that end goes away: the host asleep, this computer off its network, ssh
# killed. The second is also what a connection that never came up says, which
# is why both are tracked -- see ``UnisonSyncer.has_ever_connected``.
_UNISON_CONNECTED: Final[str] = "Connected ["
_UNISON_LOST_CONNECTION: Final[str] = "Lost connection with the server"

# What unison prints, once per run, when it has reached both replicas and
# begins comparing them. A remote pairing prints ``Connected [`` just before
# it; a local one prints nothing else first, so this is the line that says a
# run is up on either kind of pairing.
_UNISON_SYNC_UP: Final[str] = "Looking for changes"

# What unison prints when a lock file from an earlier run is in the way, then
# exits with status 3. unison holds the lock only while it saves its archive at
# the end of a pass, and drops it when it exits or its connection closes, so a
# lock still there when the next run starts was left by a unison that was
# killed outright while saving -- the host's, by a stopped container or an
# out-of-memory kill, or this computer's, by a SIGKILL. Each lock is named on
# its own line.
_UNISON_ARCHIVES_LOCKED: Final[str] = "the archives are locked"
_UNISON_STALE_LOCK_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"The file (?P<path>.+?) on host (?P<host>.+?) should be deleted"
)

# unison's own progress narration, e.g. `` 70%  1/3  (12.0 MiB of 17.0 MiB)  --:-- ETA``.
# It rewrites one terminal line, so these arrive separated by carriage returns
# rather than newlines -- see :meth:`UnisonSyncer._on_output`.
_UNISON_PROGRESS_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\b\d+%\s+\d+/\d+\s+\(([\d.]+)\s*([KMGT]?i?B)\s+of\s+([\d.]+)\s*([KMGT]?i?B)\)"
)

# unison reports IEC sizes, so the multipliers are powers of 1024. Converted to
# bytes here rather than passed on as text, so a consumer formats them however
# it likes and can compare two of them.
_IEC_MULTIPLIER: Final[dict[str, int]] = {
    "B": 1,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
    # unison writes the short forms in some builds; same scale.
    "KB": 1024,
    "MB": 1024**2,
    "GB": 1024**3,
    "TB": 1024**4,
}

# The most often a transfer's progress is reported while it runs. unison
# rewrites its progress line many times a second; a consumer showing "12 of 17
# MB" wants it current, not every tick, and every event costs a log line.
_PROGRESS_REPORT_INTERVAL_SECONDS: Final[float] = 1.0


@pure
def parse_transfer_progress(segment: str) -> "TransferProgress | None":
    """The bytes done and total in one of unison's progress lines, or None.

    Returns None for every other line, which is nearly all of them.
    """
    match = _UNISON_PROGRESS_PATTERN.search(segment)
    if match is None:
        return None
    done_text, done_unit, total_text, total_unit = match.groups()
    done_scale = _IEC_MULTIPLIER.get(done_unit)
    total_scale = _IEC_MULTIPLIER.get(total_unit)
    if done_scale is None or total_scale is None:
        return None
    return TransferProgress(
        bytes_done=int(float(done_text) * done_scale),
        bytes_total=int(float(total_text) * total_scale),
    )


class TransferProgress(FrozenModel):
    """How far through the current transfer unison says it is."""

    bytes_done: int = Field(frozen=True, description="Bytes carried across so far in this transfer")
    bytes_total: int = Field(frozen=True, description="Bytes this transfer set out to carry")


class StaleLockFile(FrozenModel):
    """An archive lock file unison refused to run because of, as unison named it."""

    path: Path = Field(frozen=True, description="The lock file, on the host that holds it")
    host: str = Field(frozen=True, description="The host unison says the file is on, by its canonical name")


@pure
def parse_stale_lock_file(line: str) -> StaleLockFile | None:
    """The lock file one of unison's "should be deleted" lines names, or None for any other line."""
    match = _UNISON_STALE_LOCK_PATTERN.search(line)
    if match is None:
        return None
    return StaleLockFile(path=Path(match.group("path")), host=match.group("host"))


class LockFileAge(FrozenModel):
    """How old one of the lock files unison named is, as a :class:`LockFileAgeReader` found it."""

    lock_file: StaleLockFile = Field(description="The file as unison named it")
    age_seconds: float | None = Field(
        description=(
            "Seconds since the file was created, by the clock of the machine it is on; the "
            "youngest copy when it is found on both sides of the pairing, and None when it is "
            "gone from both, which means whatever held it has released it"
        )
    )

    @property
    def is_present(self) -> bool:
        return self.age_seconds is not None


# How long a host is given to stat its lock files: one short command on a host
# unison reached a moment ago.
_LOCK_FILE_STAT_TIMEOUT_SECONDS: Final[float] = 30.0
_LOCK_FILE_GONE: Final[str] = "gone"


def _local_lock_file_age_seconds(path: Path) -> float | None:
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except FileNotFoundError:
        return None


def _host_lock_file_ages_seconds(paths: Sequence[Path], host: OnlineHostInterface) -> list[float | None]:
    """The age of each of ``paths`` on ``host``, or None where there is no such file; one command for all of them.

    The age is computed on the host from its own clock, so a host whose clock
    is off from this computer's still reports how long ago its unison took
    the lock. It is in whole seconds, as ``date +%s`` and ``stat`` report
    them, so it can be off from the true age by up to a second either way.
    ``stat`` differs between GNU and BSD, so both spellings are tried; a file
    neither can stat is gone, which covers one deleted between two steps of
    the script. The script is handed to ``sh -c`` itself, as the user's login
    shell on the host need not be a POSIX one.
    """
    quoted_paths = " ".join(shlex.quote(str(path)) for path in paths)
    script = (
        f"now=$(date +%s); for f in {quoted_paths}; do "
        'if m=$(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f" 2>/dev/null); then echo "$((now - m))"; '
        f"else echo {_LOCK_FILE_GONE}; fi; done"
    )
    result = host.execute_idempotent_command(
        f"sh -c {shlex.quote(script)}", timeout_seconds=_LOCK_FILE_STAT_TIMEOUT_SECONDS
    )
    reports = result.stdout.split()
    if not result.success or len(reports) != len(paths):
        raise MngrError(
            f"Could not read the age of unison's lock files on host {host.get_name()}: "
            f"exit code {result.exit_code}, output {result.stdout!r}, stderr {result.stderr!r}"
        )
    return [None if report == _LOCK_FILE_GONE else max(0.0, float(report)) for report in reports]


class LockFileAgeReader(ABC):
    """How old the lock files unison named are, for the supervisor to judge; see :class:`HostLockFileAgeReader`."""

    @abstractmethod
    def read(self, lock_files: Sequence[StaleLockFile]) -> list[LockFileAge]:
        """One age per lock file, in the order given."""
        ...


class HostLockFileAgeReader(FrozenModel, LockFileAgeReader):
    """Reads lock file ages from the file system, on this computer and on the host at the far side of a pairing.

    unison says which host each file is on by that host's own idea of its name,
    which need not match anything mngr knows the host as, so each path is
    looked for both on this computer and on ``host``; a file found on both
    (a pairing of two directories on one machine) reports its youngest copy.
    """

    host: OnlineHostInterface = Field(description="The far side of the pairing")

    def read(self, lock_files: Sequence[StaleLockFile]) -> list[LockFileAge]:
        paths = [lock_file.path for lock_file in lock_files]
        host_ages = _host_lock_file_ages_seconds(paths, self.host) if paths else []
        ages: list[LockFileAge] = []
        for lock_file, host_age in zip(lock_files, host_ages, strict=True):
            found = [age for age in (_local_lock_file_age_seconds(lock_file.path), host_age) if age is not None]
            ages.append(LockFileAge(lock_file=lock_file, age_seconds=min(found) if found else None))
        return ages


class GitSyncAction(FrozenModel):
    """Describes which side (agent or local) has commits the other doesn't."""

    agent_is_ahead: bool = Field(
        default=False,
        description="True if agent has commits that local doesn't have",
    )
    local_is_ahead: bool = Field(
        default=False,
        description="True if local has commits that agent doesn't have",
    )
    agent_branch: str = Field(
        description="The branch name on the agent side",
    )
    local_branch: str = Field(
        description="The branch name on the local side",
    )


class UnisonSyncer(MutableModel):
    """Manages a unison process for continuous bidirectional file synchronization."""

    cg: ConcurrencyGroup = Field(frozen=True, description="Concurrency group for managing the unison process")
    source_root: UnisonRoot = Field(frozen=True, description="Source replica to sync from (local path or ssh:// root)")
    target_root: UnisonRoot = Field(frozen=True, description="Target replica to sync to (local path or ssh:// root)")
    is_ignoring_archives: bool = Field(
        default=False,
        frozen=True,
        description=(
            "Start as though these two paths had never been paired, for a caller that just "
            "created one of them and so knows any archive describes a directory that is gone"
        ),
    )
    is_syncing_links: bool = Field(
        default=True,
        frozen=True,
        description=(
            "Whether symbolic links inside the replicas are carried across. Turned off by a "
            "caller whose two sides are different machines, where a link means different things "
            "on each: an absolute target names a path that need not exist on the other side, and "
            "a relative one can point out of the replica, where neither side agrees what it reaches"
        ),
    )
    is_target_deletion_blocked: bool = Field(
        default=False,
        frozen=True,
        description=(
            "Never delete anything in the target replica. A deletion on the source side is skipped "
            "on every pass, so the target keeps the file and a move there leaves the old name behind"
        ),
    )
    ssh_wrapper: SshWrapper | None = Field(
        frozen=True,
        default=None,
        description="The ssh wrapper passed as -sshcmd, with the file ssh's stderr goes to; None when both replicas are local",
    )
    remote_unison_path: Path | None = Field(
        frozen=True,
        default=None,
        description="Path to unison on the remote host, passed as -servercmd; None when both replicas are local",
    )
    sync_direction: SyncDirection = Field(
        frozen=True,
        default=SyncDirection.BOTH,
        description="Direction of sync: forward, reverse, or both",
    )
    conflict_mode: ConflictMode = Field(
        frozen=True,
        default=ConflictMode.NEWER,
        description="How to resolve conflicts",
    )
    exclude_patterns: tuple[str, ...] = Field(
        frozen=True,
        default=(),
        description="Glob patterns to exclude from sync",
    )
    include_patterns: tuple[str, ...] = Field(
        frozen=True,
        default=(),
        description="Paths to restrict the sync to, passed as unison's -path",
    )
    on_transfer_change: TransferCallback | None = Field(
        frozen=True,
        default=None,
        description=(
            "Called with True when unison starts moving bytes, and with False when a pass settles: "
            "always for the first pass, then whenever a transfer ends"
        ),
    )
    on_sync_up: Callable[[], None] | None = Field(
        frozen=True,
        default=None,
        description=(
            "Called once per run of unison, when it has reached both replicas and started "
            "comparing them; a run that fails before that never calls it"
        ),
    )
    _is_transferring: bool = PrivateAttr(default=False)
    _has_settled_once: bool = PrivateAttr(default=False)
    _is_sync_up_in_this_run: bool = PrivateAttr(default=False)
    _is_connected_in_this_run: bool = PrivateAttr(default=False)
    _is_connection_lost: bool = PrivateAttr(default=False)
    _is_archive_locked: bool = PrivateAttr(default=False)
    _stale_lock_files: list[StaleLockFile] = PrivateAttr(default_factory=list)
    # Across every run of unison this syncer has started, not only the current one.
    _has_ever_settled: bool = PrivateAttr(default=False)
    _has_ever_connected: bool = PrivateAttr(default=False)
    _progress: "TransferProgress | None" = PrivateAttr(default=None)
    _progress_reported_at: float = PrivateAttr(default=0.0)
    _running_process: RunningProcess | None = PrivateAttr(default=None)
    _started_event: threading.Event = PrivateAttr(default_factory=threading.Event)

    model_config = {"arbitrary_types_allowed": True}

    def _build_unison_command(self, is_ignoring_locks: bool) -> list[str]:
        """Build the unison command line arguments."""
        source_arg = self.source_root.as_root_arg()
        target_arg = self.target_root.as_root_arg()
        # A sync restricted to particular paths has to poll: unison-fsmonitor
        # cannot watch a replica narrowed by ``-path`` and fails every event it
        # sees, so watch mode would sit there propagating nothing.
        repeat_mode = "watch" if not self.include_patterns else str(_PATH_RESTRICTED_POLL_SECONDS)
        cmd = [
            "unison",
            source_arg,
            target_arg,
            "-repeat",
            repeat_mode,
            "-auto",
            "-batch",
        ]
        if not self.is_syncing_links:
            # Skipped on both sides rather than carried across. unison passes
            # them over without counting them as failures.
            cmd.extend(["-links", "false"])
        # A caller that just created one of these directories knows there is no
        # shared history to reason from, and must say so: unison would otherwise
        # load an archive from a previous pairing of the same two paths, see a
        # replica that used to hold files and now holds none, and refuse to run
        # at all rather than propagate what looks like a mass deletion. Telling
        # it to start fresh is what makes re-pairing an emptied directory work;
        # the alternative it offers -- turning off that safety check -- would
        # let it delete the other replica instead.
        #
        # Only until a first pass has settled, though. unison writes its archive
        # at the end of that pass, and from then on the archive describes these
        # two directories: a unison started again after a lost connection must
        # read it, or a file deleted on one side meanwhile comes back from the
        # other instead of being deleted there too.
        if self.is_ignoring_archives and not self._has_ever_settled:
            cmd.append("-ignorearchives")
        # Asked for by the caller that saw the previous run stop at a lock a
        # killed unison left (see ``_UNISON_ARCHIVES_LOCKED``). Per run, never
        # kept: unison deletes the stale file when it next saves, and the lock
        # is what stops two unisons from writing one archive.
        if is_ignoring_locks:
            cmd.append("-ignorelocks")
        if self.is_target_deletion_blocked:
            cmd.extend(["-nodeletion", target_arg])

        # Reaching a remote replica needs both: -sshcmd decides how the connection is
        # made (the ssh:// root syntax has nowhere to put a port or a key), and
        # -servercmd decides which unison answers, so a too-old one on the host's PATH
        # can never be picked up by accident.
        if self.ssh_wrapper is not None:
            cmd.extend(["-sshcmd", str(self.ssh_wrapper.script_path)])
        if self.remote_unison_path is not None:
            cmd.extend(["-servercmd", str(self.remote_unison_path)])

        # Add conflict preference based on mode
        match self.conflict_mode:
            case ConflictMode.SOURCE:
                cmd.extend(["-prefer", source_arg])
            case ConflictMode.TARGET:
                cmd.extend(["-prefer", target_arg])
            case ConflictMode.NEWER:
                cmd.extend(["-prefer", "newer"])
            case ConflictMode.ASK:
                raise NotImplementedError("ConflictMode.ASK is not yet implemented")
            case _ as unreachable:
                assert_never(unreachable)

        # Add sync direction constraints
        if self.sync_direction == SyncDirection.FORWARD:
            cmd.extend(["-force", source_arg])
        elif self.sync_direction == SyncDirection.REVERSE:
            cmd.extend(["-force", target_arg])
        else:
            # SyncDirection.BOTH - bidirectional sync, no force flag needed
            pass

        # Add exclude patterns
        for pattern in self.exclude_patterns:
            cmd.extend(["-ignore", f"Name {pattern}"])

        # Restrict the sync to particular paths (see repeat_mode above)
        for pattern in self.include_patterns:
            cmd.extend(["-path", pattern])

        return cmd

    def _on_output(self, line: str, is_stdout: bool) -> None:
        """Handle a line of output from the unison process.

        Sets the _started_event on first output, which signals that unison has
        actually initialized (not just that the OS process was spawned), and
        tracks whether it is currently moving bytes.
        """
        stripped = line.rstrip()
        logger.debug("unison: {}", stripped)
        self._started_event.set()
        # unison rewrites one terminal line to animate its progress, so a single
        # "line" of output can carry several states separated by carriage
        # returns. Splitting on them is what makes the newest one visible;
        # without it the whole run looks like one unparsable line.
        for segment in stripped.split("\r"):
            self._note_connection_state(segment)
            self._note_lock_state(segment)
            self._note_transfer_state(segment)

    def _note_connection_state(self, line: str) -> None:
        """Record the server end answering, the run reaching both replicas, and the connection going away."""
        if _UNISON_CONNECTED in line:
            self._has_ever_connected = True
            self._is_connected_in_this_run = True
        if _UNISON_LOST_CONNECTION in line:
            self._is_connection_lost = True
        if _UNISON_SYNC_UP in line and not self._is_sync_up_in_this_run:
            self._is_sync_up_in_this_run = True
            if self.on_sync_up is not None:
                self.on_sync_up()

    def _note_lock_state(self, line: str) -> None:
        """Record unison refusing to run over a lock file, and which files it named."""
        if _UNISON_ARCHIVES_LOCKED in line:
            self._is_archive_locked = True
        stale_lock_file = parse_stale_lock_file(line)
        if stale_lock_file is not None:
            self._stale_lock_files.append(stale_lock_file)

    def _note_transfer_state(self, line: str) -> None:
        """Flip the transferring flag on unison's own progress narration.

        Only a change is reported: unison prints a line per item copied, and a
        consumer wants the edges, not one event per file. The one exception is
        the first pass to finish, which is reported even when it moved nothing:
        "Nothing to do" is not an edge, but it is the only word that the two
        replicas have been compared and found level.
        """
        progress = parse_transfer_progress(line)
        if progress is not None:
            self._progress = progress
            # A transfer whose first news is a progress line is under way even
            # if the line that says so was swallowed by a carriage return.
            self._report_progress(is_transferring=True)
            return
        if any(marker in line for marker in _UNISON_TRANSFER_STARTED):
            is_transferring = True
        elif any(marker in line for marker in _UNISON_TRANSFER_FINISHED):
            is_transferring = False
        else:
            return
        is_first_settle = not is_transferring and not self._has_settled_once
        if is_transferring == self._is_transferring and not is_first_settle:
            return
        if not is_transferring:
            self._has_settled_once = True
            self._has_ever_settled = True
            # Nothing outstanding once it settles, and a stale "12 of 17 MB"
            # beside a finished sync reads as a transfer that stopped halfway.
            self._progress = None
        self._is_transferring = is_transferring
        self._notify(is_transferring)

    def _report_progress(self, is_transferring: bool) -> None:
        """Pass on a progress update, at most once an interval while nothing else changed.

        An edge always goes through; the ticks between are throttled, because
        unison rewrites its progress many times a second and every one of them
        would otherwise become an event and a log line.
        """
        is_edge = is_transferring != self._is_transferring
        now = time.monotonic()
        if not is_edge and now - self._progress_reported_at < _PROGRESS_REPORT_INTERVAL_SECONDS:
            return
        self._progress_reported_at = now
        self._is_transferring = is_transferring
        self._notify(is_transferring)

    def _notify(self, is_transferring: bool) -> None:
        if self.on_transfer_change is not None:
            self.on_transfer_change(is_transferring, self._progress)

    @property
    def is_transferring(self) -> bool:
        """Whether unison is moving bytes right now, rather than sitting idle."""
        return self._is_transferring

    @property
    def is_connection_lost(self) -> bool:
        """Whether the current (or last) run of unison reported losing its connection to the server end.

        unison says the same thing about a connection that never came up -- a
        refused key, a host that is not there -- as about one that dropped, so
        this alone does not say whether starting again could help.
        """
        return self._is_connection_lost

    @property
    def has_ever_connected(self) -> bool:
        """Whether any run of unison this syncer started reached the server end.

        With :attr:`is_connection_lost`, the difference between a transport
        that works and went away, and one that has never worked.
        """
        return self._has_ever_connected

    @property
    def is_connected_in_this_run(self) -> bool:
        """Whether the current (or last) run of unison reached the server end."""
        return self._is_connected_in_this_run

    @property
    def is_archive_locked(self) -> bool:
        """Whether the current (or last) run of unison refused to run over an archive lock file.

        See ``_UNISON_ARCHIVES_LOCKED`` for what leaves one, :attr:`stale_lock_files`
        for which files, and :meth:`start` for how the next run gets past it.
        """
        return self._is_archive_locked

    @property
    def stale_lock_files(self) -> list[StaleLockFile]:
        """The lock files the current (or last) run of unison named when it refused to run."""
        return list(self._stale_lock_files)

    @property
    def remote_endpoint(self) -> SshEndpoint | None:
        """How the remote replica's host is reached, or None when both replicas are local."""
        return self.source_root.ssh or self.target_root.ssh

    def start(self, is_ignoring_locks: bool) -> None:
        """Start the unison sync process.

        May be called again once a previous run has ended, which is how a sync
        comes back after unison lost its connection. What was learned from the
        earlier runs -- that the server end has answered before, that a first
        pass has settled -- carries over; what describes one run does not.

        ``is_ignoring_locks`` is for the run after one that ended with
        :attr:`is_archive_locked`: it tells unison to run despite the lock file
        an interrupted earlier unison left, and unison deletes that file when it
        next saves its archive. Nothing else should ask for it.
        """
        self._started_event.clear()
        self._has_settled_once = False
        self._is_transferring = False
        self._progress = None
        self._is_sync_up_in_this_run = False
        self._is_connected_in_this_run = False
        self._is_connection_lost = False
        self._is_archive_locked = False
        self._stale_lock_files = []
        cmd = self._build_unison_command(is_ignoring_locks)
        logger.debug("Starting unison with command: {}", " ".join(cmd))

        self._running_process = self.cg.run_process_in_background(
            cmd,
            on_output=self._on_output,
            is_checked_by_group=False,
            # Unison runs in continuous-sync mode for the whole pairing session and
            # narrates every transfer, so retaining its output would grow without
            # bound. ``_on_output`` already logs each line as it arrives, and nothing
            # reads the output back.
            is_output_accumulated=False,
        )

        logger.info(
            "Started continuous sync between {} and {}",
            self.source_root.as_root_arg(),
            self.target_root.as_root_arg(),
        )

    def stop(self) -> None:
        """Stop the unison sync process gracefully, or do nothing if none is running."""
        if self._running_process is None:
            return
        logger.debug("Stopping unison process")
        self._running_process.terminate()
        self._running_process = None
        logger.info("Stopped continuous sync")

    def wait(self) -> int:
        """Wait for the unison process to complete and return the exit code."""
        if self._running_process is None:
            return 0
        return self._running_process.wait()

    def read_ssh_stderr(self) -> str:
        """What ssh wrote to its stderr during this sync, or empty for a local pairing.

        Kept off unison's own stderr (see ``write_ssh_wrapper_script``), so it is
        the one place a failed handshake or a dropped connection explains itself.
        """
        if self.ssh_wrapper is None:
            return ""
        return self.ssh_wrapper.read_stderr()

    @property
    def is_running(self) -> bool:
        """Check if the unison process is currently running.

        Returns True only when the OS process is alive AND unison has produced
        at least one line of output (meaning it has actually initialized, not
        just that the process was spawned).
        """
        if self._running_process is None:
            return False
        if self._running_process.is_finished():
            return False
        return self._started_event.is_set()

    def wait_for_started(self, timeout: float) -> None:
        """Block until unison has produced its first output line, or until timeout elapses."""
        self._started_event.wait(timeout=timeout)


_UNISON = SystemDependency(
    binary="unison",
    purpose="pair mode",
    macos_hint="brew install unison",
    linux_hint=(
        "Take unison from a release at https://github.com/bcpierce00/unison/releases. "
        "The Debian and Ubuntu package is not enough: it ships no unison-fsmonitor, and "
        "Ubuntu 22.04's unison is 2.51, which cannot talk to a newer one."
    ),
)
_UNISON_FSMONITOR = SystemDependency(
    binary="unison-fsmonitor",
    purpose="pair mode (the helper unison watches for changes through)",
    macos_hint="brew install autozimu/formulas/unison-fsmonitor",
    linux_hint=(
        "Take unison-fsmonitor from a release at https://github.com/bcpierce00/unison/releases. "
        "No Debian or Ubuntu package provides it."
    ),
)


def require_unison() -> None:
    """Require unison, plus unison-fsmonitor on macOS.

    Continuous sync watches each replica through a unison-fsmonitor helper, on every
    platform -- unison has no built-in watcher anywhere. Only the macOS requirement is
    enforced here, so a Linux machine missing the helper still gets as far as unison's
    own "No file monitoring helper program found".
    """
    _UNISON.require()
    if platform.system() == "Darwin":
        _UNISON_FSMONITOR.require()


def git_context_for_host(host: OnlineHostInterface, cg: ConcurrencyGroup) -> GitContextInterface:
    """Git context for the agent side: local subprocesses for a local host, SSH otherwise."""
    if host.is_local:
        return LocalGitContext(cg=cg)
    return RemoteGitContext(host=host)


def determine_git_sync_actions(
    agent_path: Path,
    local_path: Path,
    host: OnlineHostInterface,
    cg: ConcurrencyGroup,
) -> GitSyncAction | None:
    """Determine what git sync actions are needed between agent and local repos.

    Returns None if either side is not a git repository.

    Comparing ancestry needs both sides' commits reachable from one repository.
    mngr fetches the agent's branch *into the local repo*, over the same URL and
    SSH transport ``git pull`` uses. The other direction is not an option: the
    agent's repo may be on another machine, where a local filesystem path names
    nothing (or worse, names a different repository). Fetching this way also puts
    the write on the side the user owns rather than in the agent's object store.

    ``agent_path`` may be a subdirectory of the agent's repository (``mngr pair
    my-agent:/subdir``), so the fetch names that repository's worktree root: a git
    remote has to be the repository itself, unlike a working directory.
    """
    agent_git = git_context_for_host(host, cg)
    local_git = LocalGitContext(cg=cg)

    if not agent_git.is_git_repository(agent_path) or not local_git.is_git_repository(local_path):
        return None

    agent_branch = agent_git.get_current_branch(agent_path)
    local_branch = local_git.get_current_branch(local_path)

    agent_commit = agent_git.get_head_commit(agent_path)
    local_commit = local_git.get_head_commit(local_path)

    # Nothing to reconcile when either side has no commits yet, or both are on the
    # same one -- and this skips the fetch entirely in the common no-op case.
    if agent_commit is None or local_commit is None or agent_commit == local_commit:
        return GitSyncAction(
            agent_branch=agent_branch,
            local_branch=local_branch,
        )

    agent_repo_root = agent_git.get_repo_root(agent_path)
    if agent_repo_root is None:
        logger.warning("Could not find the agent's repository root for {}; skipping git sync", agent_path)
        return GitSyncAction(
            agent_branch=agent_branch,
            local_branch=local_branch,
        )

    try:
        git_fetch(
            local_path=local_path,
            remote_host=host,
            remote_path=agent_repo_root,
            extra_args=(agent_branch,),
            cg=cg,
            timeout_seconds=_GIT_FETCH_TIMEOUT_SECONDS,
        )
    except MngrError as e:
        logger.warning(
            "Failed to fetch from the agent for git sync comparison: {}",
            e,
        )
        return GitSyncAction(
            agent_branch=agent_branch,
            local_branch=local_branch,
        )

    # Check ancestry from the local repo, which now holds both sets of objects.
    agent_ahead = is_ancestor(local_path, local_commit, agent_commit, cg)
    local_ahead = is_ancestor(local_path, agent_commit, local_commit, cg)

    if agent_ahead and not local_ahead:
        return GitSyncAction(
            agent_is_ahead=True,
            agent_branch=agent_branch,
            local_branch=local_branch,
        )
    elif local_ahead and not agent_ahead:
        return GitSyncAction(
            local_is_ahead=True,
            agent_branch=agent_branch,
            local_branch=local_branch,
        )
    else:
        return GitSyncAction(
            agent_is_ahead=True,
            local_is_ahead=True,
            agent_branch=agent_branch,
            local_branch=local_branch,
        )


def _checkout(local_path: Path, branch: str, cg: ConcurrencyGroup) -> None:
    """Run ``git checkout`` in ``local_path``; raise MngrError on failure."""
    try:
        cg.run_process_to_completion(["git", "checkout", branch], cwd=local_path)
    except ProcessError as e:
        raise MngrError(f"Failed to checkout {branch}: {e.stderr}") from e


def _pull_agent_into_local(
    agent: AgentInterface,
    host: OnlineHostInterface,
    local_path: Path,
    agent_branch: str,
    local_branch: str,
    uncommitted_changes: UncommittedChangesMode,
    cg: ConcurrencyGroup,
) -> None:
    """Fetch agent_branch from the agent and merge it into local_branch.

    Stashes any uncommitted local changes (per ``uncommitted_changes``), checks
    out local_branch if it's not already current, merges, then restores the
    original branch on the way out.
    """
    local_git_ctx = LocalGitContext(cg=cg)
    with stash_guard(local_git_ctx, local_path, uncommitted_changes):
        original_branch = local_git_ctx.get_current_branch(local_path)
        did_switch = original_branch != local_branch
        if did_switch:
            _checkout(local_path, local_branch, cg)
        try:
            git_pull(
                local_path=local_path,
                remote_host=host,
                remote_path=agent.work_dir,
                extra_args=(agent_branch, "--no-edit"),
                cg=cg,
            )
        finally:
            if did_switch:
                _checkout(local_path, original_branch, cg)


def _push_local_to_agent(
    agent: AgentInterface,
    host: OnlineHostInterface,
    local_path: Path,
    local_branch: str,
    agent_branch: str,
    uncommitted_changes: UncommittedChangesMode,
    cg: ConcurrencyGroup,
) -> None:
    """Push local_branch to the agent's agent_branch, stashing the agent's uncommitted changes first."""
    remote_git_ctx = RemoteGitContext(host=host)
    with stash_guard(remote_git_ctx, agent.work_dir, uncommitted_changes):
        git_push(
            local_path=local_path,
            remote_host=host,
            remote_path=agent.work_dir,
            extra_args=(f"{local_branch}:{agent_branch}",),
            cg=cg,
        )


def sync_git_state(
    agent: AgentInterface,
    host: OnlineHostInterface,
    local_path: Path,
    git_sync_action: GitSyncAction,
    uncommitted_changes: UncommittedChangesMode,
    cg: ConcurrencyGroup,
) -> tuple[bool, bool]:
    """Synchronize git state between agent and local paths.

    Returns (did_pull, did_push) indicating which operations were performed.
    """
    did_pull = False
    did_push = False

    if git_sync_action.agent_is_ahead:
        logger.debug("Pulling git state from agent to local")
        _pull_agent_into_local(
            agent=agent,
            host=host,
            local_path=local_path,
            agent_branch=git_sync_action.agent_branch,
            local_branch=git_sync_action.local_branch,
            uncommitted_changes=uncommitted_changes,
            cg=cg,
        )
        did_pull = True

    if git_sync_action.local_is_ahead:
        logger.debug("Pushing git state from local to agent")
        _push_local_to_agent(
            agent=agent,
            host=host,
            local_path=local_path,
            local_branch=git_sync_action.local_branch,
            agent_branch=git_sync_action.agent_branch,
            uncommitted_changes=uncommitted_changes,
            cg=cg,
        )
        did_push = True

    return did_pull, did_push


@contextmanager
def _remote_unison_transport(
    endpoint: SshEndpoint | None,
    host: OnlineHostInterface,
    cg: ConcurrencyGroup,
) -> Generator[tuple[SshWrapper | None, Path | None], None, None]:
    """Yield the ``-sshcmd`` wrapper and ``-servercmd`` path for one pairing.

    Both are ``None`` for a local pairing, which runs a single unison process and
    so needs no transport and no version negotiation at all. For a remote one this
    checks the local version floor, resolves (installing if need be) a compatible
    unison on the host, and writes the ssh wrapper into a temporary directory that
    lives exactly as long as the sync.
    """
    if endpoint is None:
        yield None, None
        return

    # The version floor only applies once two unisons have to negotiate a protocol.
    check_local_unison_version(cg)
    remote_unison_path = ensure_remote_unison(host)
    with tempfile.TemporaryDirectory(prefix="mngr-pair-") as wrapper_dir:
        yield write_ssh_wrapper_script(endpoint, Path(wrapper_dir)), remote_unison_path


@contextmanager
def pair_files(
    agent: AgentInterface | None,
    host: OnlineHostInterface,
    agent_path: Path,
    local_path: Path,
    sync_direction: SyncDirection,
    conflict_mode: ConflictMode,
    is_require_git: bool,
    uncommitted_changes: UncommittedChangesMode,
    exclude_patterns: tuple[str, ...],
    include_patterns: tuple[str, ...],
    cg: ConcurrencyGroup,
    is_ignoring_archives: bool = False,
    is_syncing_links: bool = True,
    is_local_deletion_blocked: bool = False,
    on_transfer_change: TransferCallback | None = None,
    on_sync_up: Callable[[], None] | None = None,
) -> Generator[UnisonSyncer, None, None]:
    """Start continuous file synchronization between an agent and a local directory.

    This function first synchronizes git state if both paths are git repositories,
    then starts a unison process for continuous file synchronization.

    The agent may be on a remote host. Because unison is a client/server protocol,
    that case additionally resolves a compatible unison on the host and builds an
    SSH transport for it; see ``mngr_pair.remote``.

    The returned context manager yields a UnisonSyncer that can be used to
    programmatically stop the sync. The sync is automatically stopped when
    the context manager exits.

    ``agent`` is needed only to synchronize git state, so it may be None when
    ``is_require_git`` is False -- which is what lets a caller pair with a
    directory on a host without naming an agent that lives on it.
    """
    require_unison()

    # A remote agent means unison must start a second unison on the far side over
    # SSH; a local agent is just two paths on this machine.
    endpoint = SshEndpoint.from_host(host)

    # Validate directories exist
    if not host.is_directory(agent_path):
        raise MngrError(f"Agent directory does not exist: {agent_path}")
    if not local_path.is_dir():
        raise MngrError(f"Local directory does not exist: {local_path}")

    # Validate agent and local are different directories. Only meaningful when
    # the agent is on this machine -- an identical path on another host is a
    # different directory.
    if host.is_local and agent_path.resolve() == local_path.resolve():
        raise MngrError(
            f"Agent and local are the same directory: {agent_path.resolve()}. "
            "Pair requires two different directories to sync between."
        )

    # Check git requirements
    agent_git = git_context_for_host(host, cg)
    local_git = LocalGitContext(cg=cg)
    agent_is_git = agent_git.is_git_repository(agent_path)
    local_is_git = local_git.is_git_repository(local_path)

    if is_require_git and agent is None:
        raise MngrError("Git sync needs an agent to sync with, and none was given.")
    if is_require_git and not (agent_is_git and local_is_git):
        missing = []
        if not agent_is_git:
            missing.append(f"agent ({agent_path})")
        if not local_is_git:
            missing.append(f"local ({local_path})")
        raise MngrError(
            f"Git repositories required but not found in: {', '.join(missing)}. "
            "Use --no-require-git to sync without git."
        )

    # Resolve the transport before touching either repository. On a host mngr cannot
    # serve -- unison too old on this end, or an architecture upstream publishes no
    # build for -- pairing is impossible, and discovering that after the git
    # reconciliation would leave both repositories written to with no sync to show
    # for it.
    with _remote_unison_transport(endpoint, host, cg) as (ssh_wrapper, remote_unison_path):
        # Determine and perform git sync (skip when --no-require-git is set,
        # since the user explicitly opted out of git-based behavior)
        if is_require_git and agent is not None and agent_is_git and local_is_git:
            git_action = determine_git_sync_actions(agent_path, local_path, host, cg)
            if git_action is not None and (git_action.agent_is_ahead or git_action.local_is_ahead):
                logger.info(
                    "Synchronizing git state (agent_ahead={}, local_ahead={})",
                    git_action.agent_is_ahead,
                    git_action.local_is_ahead,
                )
                sync_git_state(
                    agent=agent,
                    host=host,
                    local_path=local_path,
                    git_sync_action=git_action,
                    uncommitted_changes=uncommitted_changes,
                    cg=cg,
                )

        # Git-reconciling mode owns ``.git`` through the pass above, so unison
        # must keep out of it: the two writing to one repository would undo each
        # other. A caller that opted out of that pass decides for itself, and
        # asks with ``--exclude .git`` if it wants the same thing -- which is
        # not a foregone conclusion, since a folder that is not a repository has
        # no ``.git`` to argue about.
        git_exclusions = (_GIT_DIRECTORY_NAME,) if is_require_git else ()
        syncer = UnisonSyncer(
            source_root=UnisonRoot(path=agent_path, ssh=endpoint),
            target_root=UnisonRoot(path=local_path),
            is_ignoring_archives=is_ignoring_archives,
            is_syncing_links=is_syncing_links,
            is_target_deletion_blocked=is_local_deletion_blocked,
            ssh_wrapper=ssh_wrapper,
            remote_unison_path=remote_unison_path,
            sync_direction=sync_direction,
            conflict_mode=conflict_mode,
            exclude_patterns=(*git_exclusions, *exclude_patterns),
            include_patterns=include_patterns,
            on_transfer_change=on_transfer_change,
            on_sync_up=on_sync_up,
            cg=cg,
        )

        try:
            syncer.start(is_ignoring_locks=False)
            yield syncer
        finally:
            # Stop unconditionally rather than on ``is_running``: that property is
            # False until unison has spoken, so a unison still in the SSH handshake
            # (and the ssh it spawned) would otherwise be left behind. ``stop`` is a
            # no-op when nothing was started.
            syncer.stop()
