"""Collect the bug report's workspace archive via the template's resident collector.

The workspace template ships a collector script inside every workspace
(``WORKSPACE_COLLECTOR_PATH``). It gathers the workspace logs and the recent
conversations the report asked for, secret-scans everything as plaintext with
the template's own scan gate, and prints exactly one line: the base64 of a zip.
Anything requested that the collector withheld is a plain-words line in the
archive's own ``collection-notes.txt`` member, so the archive explains itself
and this module has nothing to interpret -- it decodes the line and stages the
file. The exec rides ``mngr exec --format json``, whose envelope separates the
remote stdout from mngr's own output.

The workspace's latchkey gateway (remote workspaces run one on their outer
host) logs outside the container, so the resident collector cannot see it. A
second ``mngr exec --outer``, run beside the collector's, reads its tail. The
tail is staged for the report collected now, and mirrored into the latchkey
plugin data dir, where the existing latchkey attachment groups sweep it onto
later events -- see ``refresh_remote_gateway_log_mirror``.

The Electron shell's console tail is not this module's concern: it is the
shell's own output, staged app-side by ``report_collector`` without any
workspace involvement.

Everything here degrades rather than fails. A stopped host, an unreachable
container, or a slow exec resolves to a one-line ``note`` on the returned
result -- a plain-words sentence recorded on the report -- and a bug report is
never blocked by its own diagnostics, so ``collect_workspace_diagnostics``
raises nothing for a collection failure.

The staged archive is attached one-shot, by exact path, to the report it was
collected for (``submit_manual_bug_report``'s ``report_file_paths``). Each
report stages into its own fresh directory under the system temp dir, so
collections that overlap -- reports submit immediately and upload in the
background -- cannot see each other's files, nothing ever needs deleting up
front, and no Sentry attachment group can sweep a staged file onto an
unrelated event. Leftover staging is the operating system's ordinary temp
cleanup's to reclaim.

Collections of one workspace never overlap, though: ``WorkspaceCollectionQueue``
runs them one at a time, and reports that wait together for the same boxes
share one collection and its staged archive.
"""

import base64
import os
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Final

from loguru import logger
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.errors import ConcurrencyGroupError
from imbue.concurrency_group.thread_utils import ObservableThread
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.config.data_types import MNGR_BINARY
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.mngr_command import extract_exec_failure_detail
from imbue.minds.desktop_client.mngr_command import extract_exec_stdout
from imbue.minds.desktop_client.mngr_command import run_mngr_capturing
from imbue.minds.errors import MngrCommandError
from imbue.minds.errors import MngrCommandTimeoutError
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState
from imbue.mngr.utils.thread_cleanup import start_mngr_thread
from imbue.mngr_latchkey.remote.provisioning import REMOTE_GATEWAY_LOG_FILENAME
from imbue.mngr_latchkey.remote.provisioning import REMOTE_LATCHKEY_DIR_NAME
from imbue.mngr_latchkey.remote.provisioning import REMOTE_LOG_DIR
from imbue.mngr_latchkey.remote.provisioning import REMOTE_TUNNEL_LOG_FILENAME

# Where the workspace template installs the resident collector. The contract
# with default-workspace-template's ``system/scripts/collect_bug_report_diagnostics.py``
# is one line of base64 on stdout, decoding to the archive.
WORKSPACE_COLLECTOR_PATH: Final[str] = "/home/user/workspace/system/scripts/collect_bug_report_diagnostics.py"

# Whole-collection budget. Passed to ``mngr exec --timeout`` and used as the
# outer subprocess timeout, so a wedged workspace cannot hold a bug report's
# collection open beyond this. Neither stops the collector inside the
# workspace, which is why the collector is also handed most of this budget
# (``--budget-seconds``) and works to it: it stops gathering in time to scan
# and print what it has, so the exec returns a partial archive rather than
# timing out with nothing.
#
# Nobody waits on this: reports are filed immediately and collect on a
# background strand, and a workspace that is simply down is short-circuited by
# the host-stopped check rather than by this. So the budget only has to exceed a
# healthy collection, and the cost of it being too SMALL is much worse than it
# being too large. The collector's mngr calls are scoped to the local provider
# precisely to keep a healthy collection far inside this.
WORKSPACE_DIAGNOSTICS_TIMEOUT_SECONDS: Final[float] = 300.0

# The most the in-container secret scan may spend (also each mngr call's cap in
# the collector), so a slow scan degrades to withheld content instead of timing
# out the whole exec. A collector that takes ``--budget-seconds`` further bounds
# the scan by what its budget has left, so for it this is only a cap; for one
# that predates the flag it is the whole bound. A fraction rather than a
# constant, so the cap stretches when a test runs collection under a longer
# budget (a shared CI sandbox is several times slower than user machines).
_SCAN_TIMEOUT_FRACTION_OF_BUDGET: Final[float] = 0.6

# The share of the collection budget the collector leaves to ``mngr exec``
# itself: reaching the container before the collector starts, and carrying its
# archive back after it prints. The collector's ``--budget-seconds`` is the rest.
_EXEC_OVERHEAD_FRACTION_OF_BUDGET: Final[float] = 0.2

# The staged archive's filename inside a report's own staging directory (a
# fresh temp dir per report, so concurrent reports cannot collide and nothing
# needs sweeping). The ``.zip`` suffix is a contract with the upload path,
# which reads it to know the archive is already compressed.
STAGED_ZIP_FILENAME: Final[str] = "workspace.zip"

# The outer host's gateway-log tail, staged beside the archive so the report it
# was collected for carries it: a background report's event is captured before
# its collection starts, so the latchkey-dir mirror below only ever rides later
# events.
STAGED_GATEWAY_TAIL_FILENAME: Final[str] = "gateway-tail.log"

# Where collection mirrors the remote gateway tail, inside the latchkey plugin
# data dir: the existing ``latchkey_raw_logs`` Sentry attachment group sweeps
# every ``*.log`` there onto every event, so landing the tail in that dir is
# all it takes for later events to carry it.
REMOTE_GATEWAY_TAIL_MIRROR_FILENAME: Final[str] = "remote_gateway_tail.log"

# How much of each remote gateway log's end the latchkey tail reads: enough for
# the requests around the bug, small enough to never dominate the report.
LATCHKEY_LOG_TAIL_BYTES: Final[int] = 256 * 1024

# How recently a gateway log must have been written to for its tail to ride: a
# gateway nothing has touched in over a day describes some earlier session, not
# the one the bug was filed from. In minutes because it is handed to
# ``find -mmin``.
LATCHKEY_LOG_MAX_AGE_MINUTES: Final[int] = 24 * 60

# How much of a failure's quoted diagnosis the note may carry -- the remote
# command's stderr, a failed-agent error, or the exec's own stderr tail: enough
# for the verdict line, never enough to bloat the report document.
_NOTE_STDERR_MAX_CHARS: Final[int] = 300

# Host states in which the container is definitively not running, so an ``mngr
# exec --no-start`` could only wait out its timeout. All of them short-circuit
# to the same note: the user-visible fact is that there was no running
# workspace to read, not which flavour of not-running it was.
_NOT_RUNNING_HOST_STATES: Final[frozenset[HostState]] = frozenset(
    {
        HostState.STOPPING,
        HostState.STOPPED,
        HostState.PAUSED,
        HostState.CRASHED,
        HostState.FAILED,
        HostState.DESTROYED,
    }
)


class WorkspaceCollectionResult(FrozenModel):
    """What one workspace collection produced.

    Exactly one of ``staged_zip_path`` and ``note`` is set: the staged archive
    when collection landed (whatever the collector withheld is explained inside
    it, in its ``collection-notes.txt`` member), or a one-line plain-words note
    saying why there is no archive at all. The gateway tail is independent of
    both: it comes from the outer host, not the container.
    """

    staged_zip_path: Path | None = Field(
        default=None, description="The staged workspace archive, written under the report's staging dir."
    )
    note: str | None = Field(
        default=None, description="Why there is no archive, in plain words; None when one was staged."
    )
    staged_gateway_tail_path: Path | None = Field(
        default=None,
        description="The outer host's latchkey gateway-log tail, staged under the report's staging dir; None when none was observed.",
    )

    model_config = {"arbitrary_types_allowed": True, "frozen": True, "extra": "forbid"}


# What a report sharing a collection is told when that collection raised; the report that ran it logged why.
_SHARED_COLLECTION_FAILED_NOTE: Final[str] = (
    "workspace collection failed while another report filed from this workspace was running it"
)

# One collection: the workspace, and whether its logs and its chats were asked for.
_CollectionKey = tuple[str, bool, bool]


class WorkspaceCollectionQueue(MutableModel):
    """Runs one bug-report collection at a time per workspace.

    A report filed while its workspace is still collecting for an earlier one waits for that collection to end and
    then collects afresh, rather than running a second collection beside it on a workspace already slow to answer,
    or sharing one that started before it was filed and so may miss what it reports. Reports that wait together for
    the same boxes share the one collection that runs next.
    """

    _waiting_collection_by_key: dict[_CollectionKey, Future[WorkspaceCollectionResult]] = PrivateAttr(
        default_factory=dict
    )
    _running_lock_by_workspace_agent_id: dict[str, threading.Lock] = PrivateAttr(default_factory=dict)
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def collect_fresh(
        self,
        workspace_agent_id: str,
        include_logs: bool,
        include_transcript: bool,
        collect: Callable[[], WorkspaceCollectionResult],
    ) -> WorkspaceCollectionResult:
        """The result of a collection that starts after this call, once the workspace has no other running.

        That is ``collect``'s result, or the result of the same collection another report is already waiting to run.
        """
        key: _CollectionKey = (workspace_agent_id, include_logs, include_transcript)
        owned: Future[WorkspaceCollectionResult] = Future()
        with self._lock:
            waiting = self._waiting_collection_by_key.get(key)
            if waiting is None:
                self._waiting_collection_by_key[key] = owned
            running_lock = self._running_lock_by_workspace_agent_id.setdefault(workspace_agent_id, threading.Lock())
        if waiting is not None:
            logger.info("Joining the workspace collection already queued for {}", workspace_agent_id)
            return waiting.result()

        if not running_lock.acquire(blocking=False):
            logger.info("Queueing a workspace collection for {} behind the one running", workspace_agent_id)
            running_lock.acquire()
        try:
            # Once it starts, a collection takes no more sharers: a report filed from now on needs a later one.
            with self._lock:
                del self._waiting_collection_by_key[key]
            # A collection that raised still resolves its sharers, with a note their status documents can carry.
            result = WorkspaceCollectionResult(note=_SHARED_COLLECTION_FAILED_NOTE)
            try:
                result = collect()
            finally:
                owned.set_result(result)
        finally:
            running_lock.release()
        return result


def make_staging_dir() -> Path:
    """A fresh private staging directory for one report's files.

    Under the system temp dir, so concurrent reports cannot collide, nothing is
    ever deleted up front, and leftover staging (a crash between staging and
    upload) is the operating system's ordinary temp cleanup's to reclaim rather
    than a sweep of ours.
    """
    return Path(tempfile.mkdtemp(prefix="minds-bug-report-"))


def resolve_workspace_host_state(
    backend_resolver: BackendResolverInterface, workspace_agent_id: AgentId
) -> HostState | None:
    """Read a workspace's host state from the passive discovery snapshot.

    Passive only -- no synchronous ``mngr list`` -- so asking costs nothing. None
    means discovery has not surfaced the workspace or its host, which is not
    evidence that it is down, so collection is attempted anyway.
    """
    info = backend_resolver.get_agent_display_info(workspace_agent_id)
    if info is None:
        return None
    return backend_resolver.get_host_state(HostId(info.host_id))


def build_diagnostics_argv(
    workspace_address: str,
    include_logs: bool,
    include_transcript: bool,
    timeout_seconds: float = WORKSPACE_DIAGNOSTICS_TIMEOUT_SECONDS,
) -> list[str]:
    """The ``mngr exec`` argv that runs the resident collector inside the workspace.

    ``--format json`` wraps the remote stdout in mngr's own envelope, so the
    collector's one base64 line comes back clean of any of mngr's output.
    ``--no-start`` keeps a bug report from booting a stopped workspace just by
    asking it for logs. ``timeout_seconds`` defaults to the production budget;
    only tests pass anything else (a shared CI sandbox is several times slower
    than the user machines the budget is policy for).
    """
    flags = []
    if include_logs:
        flags.append("--logs")
    if include_transcript:
        flags.append("--transcript")
    flags.append(f"--scan-timeout={int(timeout_seconds * _SCAN_TIMEOUT_FRACTION_OF_BUDGET)}")
    # A template whose collector predates the flag ignores it and collects without a deadline.
    flags.append(f"--budget-seconds={int(timeout_seconds * (1 - _EXEC_OVERHEAD_FRACTION_OF_BUDGET))}")
    command = f"python3 {WORKSPACE_COLLECTOR_PATH} {' '.join(flags)}"
    return [
        MNGR_BINARY,
        "exec",
        workspace_address,
        command,
        "--format",
        "json",
        "--timeout",
        str(int(timeout_seconds)),
        "--no-start",
        "--quiet",
    ]


def build_latchkey_logs_argv(
    workspace_address: str,
    timeout_seconds: float = WORKSPACE_DIAGNOSTICS_TIMEOUT_SECONDS,
) -> list[str]:
    """The ``mngr exec --outer`` argv that tails the workspace outer host's gateway logs.

    ``--outer`` targets the machine hosting the container -- where a remote
    workspace's latchkey gateway runs and logs -- and ``--missing-outer ignore``
    skips cleanly when no outer host is reachable. ``--format json`` separates
    the remote stdout from mngr's own output. ``find -mmin`` keeps the tail to
    logs written to in the last day (a silent gateway describes some earlier
    session), and ``tail -v`` labels each file's section even for a single
    match (GNU-only, and the VPS hosts this runs against are Linux; a host
    without GNU tail has no resident gateway). The trailing ``true`` keeps a
    fruitless ``find`` from reading as a failed command: an empty stdout is the
    observation "nothing to tail", and it must arrive as a success.
    """
    # CLEANUP: drop the ``$HOME/.latchkey`` location once every remote host has
    # been provisioned by a build that ships the gateway as a package (its
    # supervisord programs log under ``REMOTE_LOG_DIR``); until then a host not
    # yet re-provisioned still logs beside its store.
    latchkey_dir = f'"$HOME"/{REMOTE_LATCHKEY_DIR_NAME}'
    command = (
        f"find {REMOTE_LOG_DIR} {latchkey_dir} -maxdepth 1 "
        f"\\( -name {REMOTE_GATEWAY_LOG_FILENAME} -o -name {REMOTE_TUNNEL_LOG_FILENAME} \\) "
        f"-mmin -{LATCHKEY_LOG_MAX_AGE_MINUTES} "
        f"-exec tail -v -c {LATCHKEY_LOG_TAIL_BYTES} {{}} + 2>/dev/null; true"
    )
    return [
        MNGR_BINARY,
        "exec",
        workspace_address,
        command,
        "--outer",
        "--missing-outer",
        "ignore",
        "--format",
        "json",
        "--timeout",
        str(int(timeout_seconds)),
        "--no-start",
        "--quiet",
    ]


def refresh_remote_gateway_log_mirror(
    workspace_address: str,
    *,
    latchkey_plugin_data_dir: Path,
    concurrency_group: ConcurrencyGroup,
    env: dict[str, str],
    timeout_seconds: float,
) -> str | None:
    """Mirror the outer host's latchkey gateway tail into the latchkey plugin data dir, and return it.

    The existing ``latchkey_raw_logs`` Sentry attachment group sweeps every
    ``*.log`` in that dir onto every event, so writing the tail there carries
    it onto later events -- the same standing as the desktop gateway's own
    logs, which already ride every report unscanned. A fresh observation of
    "nothing to tail" removes the mirror (a stale tail must not impersonate a
    current one); an exec that could not observe anything -- no reachable outer
    host, a failed run -- leaves whatever mirror exists. Never raises: the
    mirror is best-effort diagnostics.

    Returns the tail it observed, or None when there was none to observe, so the
    caller can attach it to the report it was collected for as well.
    """
    mirror_path = latchkey_plugin_data_dir / REMOTE_GATEWAY_TAIL_MIRROR_FILENAME
    argv = build_latchkey_logs_argv(workspace_address, timeout_seconds)
    try:
        stdout, _returncode, _stderr = run_mngr_capturing(
            concurrency_group, argv, env, timeout_seconds=timeout_seconds
        )
    except MngrCommandError as exc:
        logger.info("The latchkey gateway tail for {} could not be refreshed: {}", workspace_address, exc)
        return None
    # ``--missing-outer ignore`` leaves the envelope's outer_results empty when
    # the workspace has no reachable outer host: nothing was observed.
    tail_text = extract_exec_stdout(stdout, results_key="outer_results")
    if tail_text is None:
        return None
    tail_text = tail_text.strip()
    try:
        if not tail_text:
            mirror_path.unlink(missing_ok=True)
            return None
        latchkey_plugin_data_dir.mkdir(parents=True, exist_ok=True)
        mirror_path.write_text(tail_text + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not write the latchkey gateway tail mirror at {}: {}", mirror_path, exc)
    return tail_text


def collect_workspace_diagnostics(
    workspace_address: str,
    *,
    include_logs: bool,
    include_transcript: bool,
    staging_dir: Path,
    host_state: HostState | None,
    concurrency_group: ConcurrencyGroup,
    timeout_seconds: float = WORKSPACE_DIAGNOSTICS_TIMEOUT_SECONDS,
    latchkey_plugin_data_dir: Path | None = None,
) -> WorkspaceCollectionResult:
    """Stage the workspace archive for one report, or say in one line why not.

    Runs the template's resident collector over ``mngr exec`` with the flags
    for the boxes the user ticked and stages the archive it prints back under
    ``staging_dir`` -- the report's own private directory (see
    ``make_staging_dir``). Whatever the collector withheld is explained inside
    the archive itself; this function only reports the outcomes where there is
    no archive at all.

    ``latchkey_plugin_data_dir`` (when latchkey is configured) receives a
    mirror of the outer host's gateway-log tail via a second ``mngr exec
    --outer`` -- see ``refresh_remote_gateway_log_mirror``; the existing
    latchkey attachment groups sweep it from there onto later events. The same
    tail is also staged as the result's ``staged_gateway_tail_path``, for the
    report collected now. It runs beside the collector exec rather than ahead
    of it, since the two are independent and a slow mirror would otherwise
    spend the collector's time.

    The ``mngr`` subprocesses inherit this process's environment -- bootstrap
    owns ``MNGR_HOST_DIR`` -- exactly like every other desktop-client exec path
    (backups, share materials, recovery).

    ``host_state`` is the workspace host's lifecycle state from the passive
    discovery resolver (see ``resolve_workspace_host_state``); a not-running
    state short-circuits everything without spawning anything, so a report
    filed from a stopped workspace resolves immediately instead of waiting out
    the exec budget.

    Never raises for a collection failure: every way this can go wrong resolves
    to the returned note.
    """
    if host_state is not None and host_state in _NOT_RUNNING_HOST_STATES:
        logger.info("Skipping bug-report diagnostics for {}: its host is {}", workspace_address, host_state.value)
        return WorkspaceCollectionResult(
            note=f"the workspace host is {host_state.value.lower()}, so its logs and chats were not collected"
        )

    env = dict(os.environ)
    tail_future: Future[str | None] = Future()
    mirror_thread = _start_gateway_log_mirror_refresh(
        workspace_address,
        tail_future=tail_future,
        latchkey_plugin_data_dir=latchkey_plugin_data_dir,
        concurrency_group=concurrency_group,
        env=env,
        timeout_seconds=timeout_seconds,
    )
    try:
        result = _run_collector_exec(
            workspace_address,
            include_logs=include_logs,
            include_transcript=include_transcript,
            staging_dir=staging_dir,
            concurrency_group=concurrency_group,
            env=env,
            timeout_seconds=timeout_seconds,
        )
    finally:
        if mirror_thread is not None:
            mirror_thread.join_without_raising(timeout_seconds)
    tail_text = tail_future.result() if tail_future.done() else None
    return WorkspaceCollectionResult(
        staged_zip_path=result.staged_zip_path,
        note=result.note,
        staged_gateway_tail_path=_stage_gateway_tail(tail_text, staging_dir) if tail_text else None,
    )


def _stage_gateway_tail(tail_text: str, staging_dir: Path) -> Path | None:
    """Stage the gateway tail under the report's own staging dir; None when it could not be written."""
    path = staging_dir / STAGED_GATEWAY_TAIL_FILENAME
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(tail_text + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not stage the latchkey gateway tail at {}: {}", path, exc)
        return None
    return path


def _refresh_gateway_tail_into(
    tail_future: Future[str | None],
    workspace_address: str,
    *,
    latchkey_plugin_data_dir: Path,
    concurrency_group: ConcurrencyGroup,
    env: dict[str, str],
    timeout_seconds: float,
) -> None:
    tail_future.set_result(
        refresh_remote_gateway_log_mirror(
            workspace_address,
            latchkey_plugin_data_dir=latchkey_plugin_data_dir,
            concurrency_group=concurrency_group,
            env=env,
            timeout_seconds=timeout_seconds,
        )
    )


def _start_gateway_log_mirror_refresh(
    workspace_address: str,
    *,
    tail_future: Future[str | None],
    latchkey_plugin_data_dir: Path | None,
    concurrency_group: ConcurrencyGroup,
    env: dict[str, str],
    timeout_seconds: float,
) -> ObservableThread | None:
    """Start ``refresh_remote_gateway_log_mirror`` on its own strand, its tail landing in ``tail_future``.

    None when there is nothing to refresh. A group that refuses the strand costs
    the tail only, which is best-effort.
    """
    if latchkey_plugin_data_dir is None:
        return None
    try:
        return start_mngr_thread(
            concurrency_group,
            target=_refresh_gateway_tail_into,
            args=(tail_future, workspace_address),
            kwargs={
                "latchkey_plugin_data_dir": latchkey_plugin_data_dir,
                "concurrency_group": concurrency_group,
                "env": env,
                "timeout_seconds": timeout_seconds,
            },
            name=f"bug-report-gateway-mirror-{workspace_address}",
            is_checked=False,
        )
    except (OSError, RuntimeError, ConcurrencyGroupError, ConcurrencyExceptionGroup) as exc:
        logger.info("The latchkey gateway tail for {} could not be refreshed: {}", workspace_address, exc)
        return None


def _run_collector_exec(
    workspace_address: str,
    *,
    include_logs: bool,
    include_transcript: bool,
    staging_dir: Path,
    concurrency_group: ConcurrencyGroup,
    env: dict[str, str],
    timeout_seconds: float,
) -> WorkspaceCollectionResult:
    """Run the resident collector over ``mngr exec`` and stage its archive, or say in one line why not."""
    argv = build_diagnostics_argv(workspace_address, include_logs, include_transcript, timeout_seconds)
    try:
        stdout, _returncode, stderr = run_mngr_capturing(concurrency_group, argv, env, timeout_seconds=timeout_seconds)
    except MngrCommandTimeoutError:
        # Ordered before MngrCommandError, which it subclasses. A timeout
        # observed nothing, which is worth telling apart from a run that failed.
        logger.warning("Bug-report diagnostics for {} timed out", workspace_address)
        return WorkspaceCollectionResult(note=f"workspace collection timed out after {int(timeout_seconds)}s")
    except MngrCommandError as exc:
        logger.warning("Bug-report diagnostics for {} could not run: {}", workspace_address, exc)
        return WorkspaceCollectionResult(note=f"workspace collection could not run: {exc}")

    encoded = extract_exec_stdout(stdout)
    if encoded is None:
        # The envelope reported the remote command as failed (a workspace whose
        # template has no collector lands here) or was unreadable. In json mode
        # mngr's own stderr says nothing, so the diagnosis is read out of the
        # envelope itself -- the remote command's stderr, or the failed-agent
        # error of an exec that never landed -- with the process stderr tail as
        # the fallback for an envelope that could not even be parsed.
        logger.warning("Bug-report diagnostics for {} failed inside the workspace", workspace_address)
        detail = (extract_exec_failure_detail(stdout) or stderr.strip())[-_NOTE_STDERR_MAX_CHARS:] or "no error output"
        return WorkspaceCollectionResult(note=f"workspace collection failed: {detail}")
    encoded = encoded.strip()
    if not encoded:
        return WorkspaceCollectionResult(note="the workspace collected nothing")
    try:
        # ``validate=True`` because the lenient default discards non-alphabet
        # characters silently, which would stage a truncated archive as if it
        # were whole. A value that will not decode raises ``ValueError``
        # (``binascii.Error`` is one) -- including the JSON line an older
        # template's collector prints.
        zip_bytes = base64.b64decode(encoded, validate=True)
        staged_path = staging_dir / STAGED_ZIP_FILENAME
        staging_dir.mkdir(parents=True, exist_ok=True)
        staged_path.write_bytes(zip_bytes)
    except ValueError:
        logger.warning("The workspace {} sent an unreadable payload", workspace_address)
        return WorkspaceCollectionResult(
            note="the workspace sent an unreadable payload (its template may predate this app)"
        )
    except OSError as exc:
        logger.warning("Could not stage the bug-report workspace zip for {}: {}", workspace_address, exc)
        return WorkspaceCollectionResult(note="the workspace archive could not be written to disk")
    logger.info("Bug-report diagnostics for {}: staged {}", workspace_address, staged_path)
    return WorkspaceCollectionResult(staged_zip_path=staged_path)
