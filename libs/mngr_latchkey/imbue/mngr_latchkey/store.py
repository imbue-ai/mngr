"""On-disk persistence for the latchkey package.

Everything the plugin writes lives under ``<latchkey_directory>/mngr_latchkey/``
(``Latchkey.plugin_data_dir``), keeping plugin metadata cleanly
segregated from upstream latchkey's own ``LATCHKEY_DIRECTORY`` files
while sharing a single root path the user has to remember.

Three kinds of state live there:

* ``LatchkeyForwardOwner`` -- the identity of the process that currently
  owns the directory's forward: the pid holding the exclusive lock at
  ``{plugin_data_dir}/latchkey_forward.lock``, plus the gateway port it
  has bound. Stored beside that lock at
  ``{plugin_data_dir}/latchkey_forward.owner``.
* ``LatchkeyPermissionsConfig`` -- the contents of latchkey's permissions
  config, in detent's rule format. Stored on disk per-host as
  ``{plugin_data_dir}/hosts/{host_id}/latchkey_permissions.json``
  (plus the deny-all default and the admin file at the data-dir root)
  so every agent running on the same host shares one permissions file.
  Only the subset of detent's file schema that we actually produce is
  modeled. :func:`save_permissions` is used by the three pre-gateway
  bootstrap paths (default file, admin file, per-agent opaque
  baseline); reads and per-host edits go through the gateway's
  ``permissions`` extension instead.

The gateway never reads the per-host file directly via its host-id
path. Instead, an opaque ``{plugin_data_dir}/permissions/<uuid>.json``
file is created at agent-creation time (with empty rules), the JWT is
minted for *that* path, and after ``mngr create`` returns the canonical
host id we replace the opaque file with a symlink pointing at the
canonical host-keyed path. This indirection lets us mint and inject the
JWT before the host id is known (no flaky post-create ``mngr
provision`` step) while keeping the canonical permissions file at the
host-id path that a grant is written to.

The owner record and the permissions files are written atomically (write
to ``.tmp``, chmod, rename). The lock file is written by nobody here: it
is a SQLite database belonging to ``filelock``, and this module does no
more than hand its path to :class:`filelock.ReadWriteLock`.

For every helper here the parameter name ``plugin_data_dir`` refers to
the ``mngr_latchkey/`` subdir under the user's latchkey directory; it
is what :attr:`Latchkey.plugin_data_dir` returns.
"""

import os
import sqlite3
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

from filelock import FileLock
from filelock import ReadWriteLock
from filelock import Timeout
from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import JsonValue
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.pure import pure
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.file_utils import atomic_write
from imbue.mngr.utils.polling import poll_for_value
from imbue.mngr_latchkey.primitives import PermissionsFormatVersion

# Sub-directory under the user's ``latchkey_directory`` that holds every
# file written by this plugin (gateway record, default permissions,
# per-agent permissions, opaque handles, log files). Kept in a separate
# subtree so the plugin's files cannot collide with anything the
# upstream ``latchkey`` CLI writes under ``LATCHKEY_DIRECTORY``.
PLUGIN_DATA_SUBDIR_NAME: Final[str] = "mngr_latchkey"

_FORWARD_LOG_FILENAME: Final[str] = "latchkey_forward.log"
# Exclusive-ownership lock for the directory's ``mngr latchkey forward``, held
# for that process's whole life. Never deleted, so the next holder locks the
# same database rather than one of its own.
_FORWARD_LOCK_FILENAME: Final[str] = "latchkey_forward.lock"
# The lock file itself belongs to ``filelock``; who holds it lives beside it.
_FORWARD_OWNER_FILENAME: Final[str] = "latchkey_forward.owner"
_LOCK_ACQUIRE_TIMEOUT_SECONDS: Final[float] = 0.5
_OWNER_PUBLISH_TIMEOUT_SECONDS: Final[float] = 0.5
_OWNER_PUBLISH_POLL_SECONDS: Final[float] = 0.01
# The forward supervisor's structured log must be named exactly ``events.jsonl``
# so the standard mngr JSONL sink prunes its rotated copies
# (``events.jsonl.<rotation_timestamp>``), whose cleanup pattern is hard-coded to
# that name. It lives directly in the plugin data dir (no extra subdirectory).
_EVENTS_LOG_FILENAME: Final[str] = "events.jsonl"
_DEFAULT_PERMISSIONS_FILENAME: Final[str] = "latchkey_default_permissions.json"
_ADMIN_PERMISSIONS_FILENAME: Final[str] = "latchkey_admin_permissions.json"
_PERMISSIONS_FILENAME: Final[str] = "latchkey_permissions.json"
# File saying which requests a remote machine's gateway sends out through the
# user's computer instead of making itself. It lives in the machine's
# ``~/.latchkey``, and this computer keeps a copy of it under the same name in
# the host's directory. One JSON object: each key is a latchkey service name,
# and its value is the route a request latchkey matched to that service
# takes. The machine's curl router reads it on every
# request, so an edit takes effect without a restart. The shape is owned by
# :mod:`imbue.mngr_latchkey.desktop_egress`.
DESKTOP_EGRESS_RULES_FILENAME: Final[str] = "proxyRules.json"
_HOSTS_DIR_NAME: Final[str] = "hosts"
_OPAQUE_PERMISSIONS_DIR_NAME: Final[str] = "permissions"


def plugin_data_dir(latchkey_directory: Path) -> Path:
    """Return ``<latchkey_directory>/mngr_latchkey/``.

    Centralized so callers don't have to know the subdir name; pair with
    :attr:`Latchkey.plugin_data_dir` for the in-class accessor.
    """
    return latchkey_directory / PLUGIN_DATA_SUBDIR_NAME


class LatchkeyStoreError(Exception):
    """Base exception for this package's on-disk persistence failures."""


# Forward ownership lock


class LatchkeyForwardOwner(FrozenModel):
    """Identity of the process that currently owns a latchkey directory's forward.

    Only meaningful while that process still holds the lock; the lock, not this
    record, is what says whether an owner is live.
    """

    pid: int = Field(description="PID of the ``mngr latchkey forward`` that holds the lock")
    gateway_port: int | None = Field(
        default=None,
        description=(
            "TCP port the shared ``latchkey gateway`` subprocess is listening on, or ``None`` "
            "while the gateway is still coming up. Pair with ``listen_host`` (always 127.0.0.1 "
            "today) to form the gateway URL. Consumers also need the password, which is "
            "deterministically derived from the user's latchkey encryption key via "
            ":meth:`Latchkey.derive_gateway_password` -- it is intentionally NOT stored on disk."
        ),
    )


def forward_lock_path(data_dir: Path) -> Path:
    """Return the path to the forward's exclusive-ownership lock."""
    return data_dir / _FORWARD_LOCK_FILENAME


def forward_owner_path(data_dir: Path) -> Path:
    """Return the path to the record naming the forward that holds the lock."""
    return data_dir / _FORWARD_OWNER_FILENAME


def acquire_forward_lock(data_dir: Path) -> ReadWriteLock | None:
    """Take exclusive ownership of this directory's forward, recording who took it.

    Returns the lock. **The caller must keep a reference to it** for as long as
    it wants to own the forward: the lock is released when the object is
    collected, as well as by the kernel when the holder exits, however it exits.
    Returns ``None`` when another live forward already owns this directory.

    ``is_singleton=False`` so that two locks on one path contend within a
    process exactly as they would across two, which is what makes a second
    forward impossible rather than merely unlikely.

    Contention is retried until ``_LOCK_ACQUIRE_TIMEOUT_SECONDS``, because
    :func:`probe_forward_lock` holds the lock for an instant to test it and a
    forward starting at that instant would otherwise refuse to run at all.
    """
    lock_path = forward_lock_path(data_dir)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to create the mngr latchkey data dir at {lock_path.parent}: {e}") from e
    try:
        # Constructing it already opens the backing database, so a directory
        # that cannot hold one fails here rather than at acquire.
        lock = ReadWriteLock(str(lock_path), is_singleton=False)
        lock.acquire_write(timeout=_LOCK_ACQUIRE_TIMEOUT_SECONDS)
    except Timeout:
        logger.debug("Another process already holds the mngr latchkey forward lock at {}", lock_path)
        return None
    except (OSError, sqlite3.Error) as e:
        raise LatchkeyStoreError(f"Failed to take the mngr latchkey forward lock at {lock_path}: {e}") from e
    owner_path = forward_owner_path(data_dir)
    try:
        # The departed owner's record outlives it, so clear it before stamping:
        # a probe landing in between reads no owner rather than a dead one.
        owner_path.unlink(missing_ok=True)
        atomic_write(owner_path, LatchkeyForwardOwner(pid=os.getpid()).model_dump_json())
    except OSError as e:
        lock.release()
        raise LatchkeyStoreError(f"Failed to record the mngr latchkey forward owner at {owner_path}: {e}") from e
    logger.debug("Took the mngr latchkey forward lock at {} (pid={})", lock_path, os.getpid())
    return lock


def update_forward_owner_gateway_port(data_dir: Path, gateway_port: int) -> None:
    """Stamp the bound gateway port onto the owner record.

    Called by the forward once its :class:`Latchkey` reports a successfully-bound
    gateway port. Only the process holding the lock writes this, and it writes
    the whole record atomically, so a reader sees the port either present or
    absent and never a half-updated owner.
    """
    owner = load_forward_owner(data_dir)
    if owner is None:
        raise LatchkeyStoreError(
            f"No forward owner recorded at {forward_owner_path(data_dir)} to stamp "
            f"gateway_port={gateway_port} onto; refusing to leave the gateway invisible to consumers.",
        )
    atomic_write(
        forward_owner_path(data_dir),
        owner.model_copy_update(to_update(owner.field_ref().gateway_port, gateway_port)).model_dump_json(),
    )


def _await_owner_record(data_dir: Path) -> LatchkeyForwardOwner | None:
    """Read the record of a holder that is publishing it, waiting for it to land.

    A holder clears the record and rewrites it in the instant after taking the
    lock, so a probe arriving in that gap finds a held lock and no record.
    Reading once would call that directory unowned and start a second forward
    that the holder then refuses, failing a caller whose forward is healthy.

    Returns ``None`` once ``_OWNER_PUBLISH_TIMEOUT_SECONDS`` passes with nothing
    published, which is a holder that died between taking the lock and stamping
    it.
    """
    owner, _poll_count, _elapsed = poll_for_value(
        lambda: load_forward_owner(data_dir),
        timeout=_OWNER_PUBLISH_TIMEOUT_SECONDS,
        poll_interval=_OWNER_PUBLISH_POLL_SECONDS,
    )
    return owner


def probe_forward_lock(data_dir: Path) -> LatchkeyForwardOwner | None:
    """Return the owner of this directory's forward lock, or ``None`` if free.

    Liveness comes from the lock itself: it is released when its holder exits,
    however it exits, so a lock that cannot be taken has a live owner behind it
    and one that can be taken has none. No clock decides that, so a system clock
    step cannot make a live owner read as absent. The one time budget here is how
    long a held lock waits for its owner's record, which :func:`poll_for_value`
    measures against the wall clock, so a step can cut that wait short.

    The instant is taken *shared*, which is refused by exactly the exclusive
    holder this asks about and by no other probe.
    """
    lock_path = forward_lock_path(data_dir)
    if not lock_path.is_file():
        # Nothing has ever claimed this directory, and the lock is a database
        # this must not create just to ask.
        return None
    try:
        lock = ReadWriteLock(str(lock_path), is_singleton=False)
        lock.acquire_read(blocking=False)
    except Timeout:
        return _await_owner_record(data_dir)
    except (OSError, sqlite3.Error) as e:
        logger.warning("Failed to probe the mngr latchkey forward lock at {}: {}", lock_path, e)
        return None
    lock.release()
    return None


def load_forward_owner(data_dir: Path) -> LatchkeyForwardOwner | None:
    """Read the recorded forward owner, or ``None`` if absent or unreadable.

    Reads the file only. Whether that owner is live is :func:`probe_forward_lock`'s
    question, so use that unless you specifically want the recorded value.

    The record is replaced by an atomic rename, so a reader racing a new owner's
    stamp sees either the departed previous owner's record or nothing. Anything
    else on disk reads as ``None`` rather than raising.
    """
    path = forward_owner_path(data_dir)
    if not path.is_file():
        return None
    try:
        raw = path.read_text()
    except OSError as e:
        logger.warning("Failed to read the mngr latchkey forward owner at {}: {}", path, e)
        return None
    if not raw.strip():
        return None
    try:
        return LatchkeyForwardOwner.model_validate_json(raw)
    except ValueError as e:
        logger.warning("Malformed mngr latchkey forward owner at {}: {}", path, e)
        return None


# Forward logs


def forward_log_path(data_dir: Path) -> Path:
    """Return the raw stdout/stderr capture-log path for the ``mngr latchkey forward`` subprocess.

    This file holds whatever the process writes to its real
    stdout/stderr file descriptors (human-format console log lines, plus any
    pre-logging tracebacks or Click error messages). Its fd is handed straight
    to the subprocess, so it cannot be rotated mid-write; it is instead rotated
    at spawn time, while no child holds the fd, and each spawn appends a
    timestamped marker dating the output that follows. For the process's own
    structured, timestamped, in-run-rotated log see
    :func:`forward_events_log_path`.
    """
    return data_dir / _FORWARD_LOG_FILENAME


def forward_events_log_path(data_dir: Path) -> Path:
    """Return the structured JSONL log path for the ``mngr latchkey forward`` process.

    Companion to :func:`forward_log_path`: where that file captures the raw
    stdout/stderr of that process, this one receives the process's own
    structured loguru events (nanosecond timestamps, level, message, ...) -- and
    the shared ``latchkey gateway`` subprocess's output, which the supervisor
    routes through loguru. It is the standard mngr JSONL log, size-rotated by
    :func:`imbue.imbue_common.logging.make_jsonl_file_sink` (rotated copies
    pruned), and the forward process is pointed at it via ``--log-file`` so its
    structured log is co-located with the rest of the plugin's files instead of
    mixed into the shared host-dir events stream.
    """
    return data_dir / _EVENTS_LOG_FILENAME


def ensure_browser_log_path(data_dir: Path) -> Path:
    """Return the log file path for the one-shot ``latchkey ensure-browser`` subprocess.

    Not agent-scoped: ``ensure-browser`` is a minds-wide one-time setup
    step that configures a shared Playwright/Chromium browser for the
    latchkey credential directory, run at most once per minds session.

    Like :func:`forward_log_path`, this is a raw stdout/stderr capture whose fd
    is handed straight to the subprocess: it is rotated at spawn time rather
    than mid-write, and each spawn appends a timestamped marker dating the
    output that follows.
    """
    return data_dir / "latchkey_ensure_browser.log"


# Permissions config (latchkey_permissions.json)


class LatchkeyPermissionsConfig(FrozenModel):
    """In-memory representation of a Latchkey/Detent permissions config file.

    Models only the subset of detent's config schema that minds itself
    produces: the top-level ``rules`` and ``schemas`` sections, with
    every rule in the plain ``{scope: [permission, ...]}`` shape (the
    ``{"schemas": [...], "hooks": [...]}`` rule-value form is not used
    by minds and is not modeled). Detent's ``include`` directive is not
    modeled either: every schema a file written here needs is inlined in
    its own ``schemas``, so no file written here depends on another file
    resolving next to it.
    """

    # Override FrozenModel's ``extra="forbid"`` so hand-edited fields
    # detent accepts but minds does not produce (notably ``include``)
    # don't make ``load_permissions`` fail; they're dropped on the next
    # save instead, matching the previous hand-rolled loader's behavior.
    model_config = ConfigDict(extra="ignore")

    rules: tuple[dict[str, list[str]], ...] = Field(
        default_factory=tuple,
        description="Ordered rules. Each rule is one scope schema -> list of permission schemas.",
    )
    schemas: dict[str, JsonValue] = Field(
        default_factory=dict,
        description=(
            "Optional inline detent request-schema definitions, keyed by schema name. "
            "Used by the per-agent baseline to grant access to specific gateway-self endpoints "
            "without depending on names from detent's built-in schema catalog."
        ),
    )


def hosts_dir(data_dir: Path) -> Path:
    """Return the directory under ``data_dir`` that holds every per-host subdirectory."""
    return data_dir / _HOSTS_DIR_NAME


def permissions_path_for_host(data_dir: Path, host_id: HostId) -> Path:
    """Return the path to the per-host permissions file.

    Every agent on the same host shares one permissions file: latchkey
    access is granted at the host level so all agents minds spawns on a
    host inherit the same gateway credentials and the same permissions.
    """
    return data_dir / _HOSTS_DIR_NAME / str(host_id) / _PERMISSIONS_FILENAME


_HOST_POLICY_LOCK_FILENAME: Final[str] = "latchkey_permissions.lock"
# Far longer than any holder keeps the lock: each reads one small file and writes it back.
_HOST_POLICY_LOCK_TIMEOUT_SECONDS: Final[float] = 30.0


def host_policy_lock_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path of the lock held while ``host_id``'s permissions file is read and written back."""
    return data_dir / _HOSTS_DIR_NAME / str(host_id) / _HOST_POLICY_LOCK_FILENAME


@contextmanager
def host_policy_lock(data_dir: Path, host_id: HostId) -> Generator[None, None, None]:
    """Hold ``host_id``'s permissions file for one change that reads it and writes back what it computed from the read.

    Every such change this package makes takes it, in whichever thread or
    process it runs. Two of them then
    never start from the same read, where the later write would undo the
    earlier one. The gateway's own writes of the file are another process's
    and do not take it.

    The thread that holds it takes it again at once, so a change may call
    another that takes it. It is never to be held across an exchange with a
    machine: every other change of the host's file waits for as long.

    Raises:
        LatchkeyStoreError: when the lock cannot be created, or is still held
            by something else when the wait for it runs out.
    """
    with _host_policy_lock_waiting_at_most(data_dir, host_id, _HOST_POLICY_LOCK_TIMEOUT_SECONDS):
        yield


@contextmanager
def _host_policy_lock_waiting_at_most(
    data_dir: Path, host_id: HostId, timeout_seconds: float
) -> Generator[None, None, None]:
    """:func:`host_policy_lock`, giving up after ``timeout_seconds``."""
    lock_path = host_policy_lock_path(data_dir, host_id)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to create the directory of host {host_id} at {lock_path.parent}: {e}") from e
    # One lock object for each path in a process, whose state is each thread's own: that is what lets the
    # holding thread take the lock again while every other thread waits for it as another process does.
    lock = FileLock(str(lock_path), is_singleton=True)
    try:
        lock.acquire(timeout=timeout_seconds)
    except Timeout as e:
        raise LatchkeyStoreError(
            f"The permissions of host {host_id} were still being changed by something else after "
            f"{timeout_seconds:g}s (lock at {lock_path})"
        ) from e
    except OSError as e:
        raise LatchkeyStoreError(
            f"Failed to take the lock on the permissions of host {host_id} at {lock_path}: {e}"
        ) from e
    try:
        yield
    finally:
        lock.release()


def desktop_egress_rules_path_for_host(data_dir: Path, host_id: HostId) -> Path:
    """Return the path to this computer's copy of a remote host's desktop egress rules file."""
    return data_dir / _HOSTS_DIR_NAME / str(host_id) / DESKTOP_EGRESS_RULES_FILENAME


# What this computer last learned of the policy a host's machine holds (see
# :mod:`imbue.mngr_latchkey.remote.credentials`), kept beside its copies of it.
MACHINE_POLICY_RECORD_FILENAME: Final[str] = "machine-policy-record.json"


def machine_policy_record_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path to the record of what ``host_id``'s machine last said of the policy it holds."""
    return data_dir / _HOSTS_DIR_NAME / str(host_id) / MACHINE_POLICY_RECORD_FILENAME


# The owner operations a host's machine named at this computer's last read of
# it (see :mod:`imbue.mngr_latchkey.remote.credentials`). A file of its own,
# because the policy record beside it is dropped by pushes that say nothing of
# which operations the machine serves.
MACHINE_OPERATIONS_RECORD_FILENAME: Final[str] = "machine-operations-record.json"


def machine_operations_record_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path to the record of the owner operations ``host_id``'s machine last named."""
    return data_dir / _HOSTS_DIR_NAME / str(host_id) / MACHINE_OPERATIONS_RECORD_FILENAME


# Present once this computer has made its own the policy it keeps for a host
# whose machine keeps a policy of its own (see
# :mod:`imbue.mngr_latchkey.computer_policy`).
COMPUTER_POLICY_RECORD_FILENAME: Final[str] = "computer-policy-record"


def computer_policy_record_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path of the record that this computer took over its own part of ``host_id``'s policy."""
    return data_dir / _HOSTS_DIR_NAME / str(host_id) / COMPUTER_POLICY_RECORD_FILENAME


# The stamp the migrations in :mod:`imbue.mngr_latchkey.migrations.runner` keep
# in a host's directory. Named apart from upstream's ``data-format-version``,
# which sits in the same directory (a machine store is a latchkey directory)
# and stamps the credential mirror instead.
PERMISSIONS_FORMAT_VERSION_FILENAME: Final[str] = "permissions-format-version"


def permissions_format_version_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path to the stamp saying which format ``host_id``'s policy here is written in."""
    return data_dir / _HOSTS_DIR_NAME / str(host_id) / PERMISSIONS_FORMAT_VERSION_FILENAME


def read_permissions_format_version(data_dir: Path, host_id: HostId) -> PermissionsFormatVersion:
    """Return the format version ``host_id``'s policy here is stamped with, or 0 when it never was.

    Raises:
        LatchkeyStoreError: when the stamp exists but cannot be read, or is
            not the integer it should be.
    """
    path = permissions_format_version_path(data_dir, host_id)
    if not path.is_file():
        return PermissionsFormatVersion(0)
    return _read_format_version_file(path, host_id)


def _read_format_version_file(path: Path, host_id: HostId) -> PermissionsFormatVersion:
    """The format version the file at ``path`` holds for ``host_id``.

    Raises:
        LatchkeyStoreError: when the file cannot be read, or does not hold a
            non-negative integer.
    """
    try:
        raw = path.read_text().strip()
    except OSError as e:
        raise LatchkeyStoreError(
            f"Failed to read the permissions format version of host {host_id} at {path}: {e}"
        ) from e
    try:
        return PermissionsFormatVersion(int(raw))
    except ValueError as e:
        raise LatchkeyStoreError(
            f"The permissions format version of host {host_id} at {path} is not a non-negative integer: {raw!r}"
        ) from e


def write_permissions_format_version(data_dir: Path, host_id: HostId, version: PermissionsFormatVersion) -> None:
    """Stamp ``host_id``'s policy here as written in format ``version``.

    Raises:
        LatchkeyStoreError: when the stamp cannot be written.
    """
    path = permissions_format_version_path(data_dir, host_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, f"{version}\n")
    except OSError as e:
        raise LatchkeyStoreError(
            f"Failed to stamp the permissions format version of host {host_id} at {path}: {e}"
        ) from e
    logger.debug("Stamped the permissions of host {} as format version {}", host_id, version)


# What this computer keeps of a policy its machine holds in a format newer than
# this build reads: the policy as the machine answered it, and the format it is
# stamped with. Such a policy is not copied over this computer's own copy,
# which its gateway enforces, so these sit beside that copy and its stamp, for
# a caller that shows what the machine holds.
# CLEANUP: drop both files, with the copying of a machine's policy that they
# stand in for, in phase 14 of specs/web-desktop-consolidation/spec.md, once
# every machine keeps a policy of its own.
NEWER_MACHINE_PERMISSIONS_FILENAME: Final[str] = "machine-permissions-in-newer-format.json"
NEWER_MACHINE_PERMISSIONS_FORMAT_VERSION_FILENAME: Final[str] = "machine-permissions-format-version"


def newer_machine_permissions_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path to what ``host_id``'s machine answered for a policy in a format newer than this build reads."""
    return data_dir / _HOSTS_DIR_NAME / str(host_id) / NEWER_MACHINE_PERMISSIONS_FILENAME


def newer_machine_permissions_format_version_path(data_dir: Path, host_id: HostId) -> Path:
    """Return the path to the record of the newer format ``host_id``'s machine holds its policy in."""
    return data_dir / _HOSTS_DIR_NAME / str(host_id) / NEWER_MACHINE_PERMISSIONS_FORMAT_VERSION_FILENAME


def read_newer_machine_permissions_format_version(data_dir: Path, host_id: HostId) -> PermissionsFormatVersion | None:
    """The newer format ``host_id``'s machine was last found holding its policy in, or ``None`` when it held no such policy.

    Raises:
        LatchkeyStoreError: when the record exists but cannot be read, or is
            not the integer it should be.
    """
    path = newer_machine_permissions_format_version_path(data_dir, host_id)
    if not path.is_file():
        return None
    return _read_format_version_file(path, host_id)


def write_newer_machine_permissions(
    data_dir: Path, host_id: HostId, permissions_json: str, version: PermissionsFormatVersion
) -> None:
    """Keep what ``host_id``'s machine holds as its policy in format ``version``, which this build does not read.

    The policy is written before the record of its format, which is what says
    there is one.

    Raises:
        LatchkeyStoreError: when either cannot be written.
    """
    permissions_path = newer_machine_permissions_path(data_dir, host_id)
    version_path = newer_machine_permissions_format_version_path(data_dir, host_id)
    try:
        atomic_write(permissions_path, permissions_json)
        atomic_write(version_path, f"{version}\n")
    except OSError as e:
        raise LatchkeyStoreError(
            f"Failed to keep the permissions the machine of host {host_id} holds in format version {version} at "
            f"{permissions_path}: {e}"
        ) from e


def forget_newer_machine_permissions(data_dir: Path, host_id: HostId) -> None:
    """Drop what was kept of a policy ``host_id``'s machine held in a format this build does not read.

    Raises:
        LatchkeyStoreError: when it cannot be removed.
    """
    try:
        newer_machine_permissions_format_version_path(data_dir, host_id).unlink(missing_ok=True)
        newer_machine_permissions_path(data_dir, host_id).unlink(missing_ok=True)
    except OSError as e:
        raise LatchkeyStoreError(
            f"Failed to remove what was kept of the permissions the machine of host {host_id} held in a newer "
            f"format: {e}"
        ) from e


def list_host_permissions_paths(data_dir: Path) -> list[Path]:
    """Return every existing per-host permissions file under ``data_dir``.

    Walks each ``<data_dir>/hosts/<host_id>/`` subdirectory and collects its
    ``latchkey_permissions.json`` when present; host directories without one
    (and stray non-directory entries) are skipped. Returns an empty list when
    the hosts directory itself does not exist yet. Sorted so callers iterate
    deterministically.
    """
    root = hosts_dir(data_dir)
    if not root.is_dir():
        return []
    paths: list[Path] = []
    for host_dir in root.iterdir():
        if not host_dir.is_dir():
            continue
        path = host_dir / _PERMISSIONS_FILENAME
        if path.is_file():
            paths.append(path)
    return sorted(paths)


def default_permissions_path(data_dir: Path) -> Path:
    """Return the path to the shared gateway's default (deny-all) permissions file.

    The shared ``latchkey gateway`` consults this file when an incoming
    request does not carry a valid ``X-Latchkey-Gateway-Permissions-Override``
    JWT. Imbue Studio materializes it with empty rules (deny-all) so an agent
    that escapes the JWT mechanism cannot reach any service.
    """
    return data_dir / _DEFAULT_PERMISSIONS_FILENAME


def admin_permissions_path(data_dir: Path) -> Path:
    """Return the path to the admin permissions file used by the management UI.

    Holds a single ``{\"any\": [\"any\"]}`` rule -- a wildcard grant that
    lets the admin client reach every service and manage every host's permissions.
    """
    return data_dir / _ADMIN_PERMISSIONS_FILENAME


def ensure_admin_permissions_file(data_dir: Path) -> Path:
    """Materialize the admin permissions file if missing and return its path.

    Idempotent: a pre-existing file is left untouched so that any
    hand-edited overrides survive across restarts. The newly-created
    file always holds the wildcard ``{\"any\": [\"any\"]}`` rule.
    """
    path = admin_permissions_path(data_dir)
    if path.is_file():
        return path
    admin_config = LatchkeyPermissionsConfig(rules=({"any": ["any"]},))
    save_permissions(path, admin_config)
    return path


def opaque_permissions_dir(data_dir: Path) -> Path:
    """Return the directory that holds opaque-named per-agent permissions handles.

    Each handle is a UUID-named file (or symlink) created at
    agent-creation time. The JWT minted for the handle path is what gets
    injected into the agent's environment, so the gateway only ever
    reads through this opaque indirection -- the canonical agent-id
    path lives behind the symlink, never directly referenced by the
    JWT.
    """
    return data_dir / _OPAQUE_PERMISSIONS_DIR_NAME


_OPAQUE_PERMISSIONS_PATH_MAX_ATTEMPTS: Final[int] = 16


def new_opaque_permissions_path(data_dir: Path) -> Path:
    """Return a fresh, unused opaque-named permissions handle path.

    The caller is responsible for materializing the file.

    UUIDv4 collisions are astronomically rare, but we bound the retry
    loop just in case the underlying directory has somehow been seeded
    with every UUID we ever generate (e.g. a misconfigured test) so the
    function cannot loop forever.
    """
    parent = opaque_permissions_dir(data_dir)
    parent.mkdir(parents=True, exist_ok=True)
    for _ in range(_OPAQUE_PERMISSIONS_PATH_MAX_ATTEMPTS):
        candidate = parent / f"{uuid.uuid4().hex}.json"
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
    raise LatchkeyStoreError(
        f"Could not allocate a fresh opaque permissions path under {parent} after "
        f"{_OPAQUE_PERMISSIONS_PATH_MAX_ATTEMPTS} attempts"
    )


def link_opaque_permissions_to_host(
    data_dir: Path,
    opaque_path: Path,
    host_id: HostId,
    # whether the canonical file was created from the handle's baseline, rather
    # than an existing one kept
) -> bool:
    """Replace ``opaque_path`` with a symlink to the host's canonical permissions file.

    Called once after ``mngr create`` returns the canonical host id.
    The opaque file was created with deny-all baseline rules at
    create time; this function moves those baseline rules into the
    canonical ``permissions_path_for_host`` location (or discards them
    if a previous incarnation of the same host already had a permissions
    file there) and replaces the opaque path with a symlink to the
    canonical path so the JWT minted for the opaque path keeps resolving.

    The symlink target is *absolute* so renaming or moving the symlink
    later doesn't break the redirection.

    Raises ``LatchkeyStoreError`` if the linking fails.
    """
    host_path = permissions_path_for_host(data_dir, host_id)
    host_path.parent.mkdir(parents=True, exist_ok=True)
    is_existing_file_kept = host_path.is_file() and not host_path.is_symlink()
    try:
        if is_existing_file_kept:
            # Re-use case: another agent on the same host already has a
            # permissions file with prior grants. Keep them and discard
            # the freshly-created baseline.
            opaque_path.unlink()
        else:
            # First creation for this host_id: promote the baseline to
            # the canonical location.
            os.replace(opaque_path, host_path)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to link opaque permissions handle {opaque_path} to {host_path}: {e}") from e
    point_opaque_handle_at_host(data_dir, opaque_path, host_id)
    logger.debug("Linked opaque latchkey permissions handle {} -> {}", opaque_path, host_path)
    return not is_existing_file_kept


def point_opaque_handle_at_host(
    data_dir: Path,
    opaque_path: Path,
    host_id: HostId,
) -> None:
    """(Re)create ``opaque_path`` as a symlink to the host's canonical permissions file.

    Unlike :func:`link_opaque_permissions_to_host`, this moves nothing: it
    only ensures the opaque handle is a symlink pointing at
    ``permissions_path_for_host``. Use it when the canonical file already
    exists (or was materialized directly) and the handle needs to point at
    it -- e.g. when recovering an agent whose opaque handle went missing.

    Idempotent: an existing handle (regular file, wrong-target symlink, or
    already-correct symlink) is atomically replaced by a fresh symlink. The
    target is *absolute* so moving the symlink later doesn't break it.

    Raises ``LatchkeyStoreError`` if the symlink cannot be (re)created.
    """
    host_path = permissions_path_for_host(data_dir, host_id)
    try:
        opaque_path.parent.mkdir(parents=True, exist_ok=True)
        absolute_target = host_path.resolve()
        # ``os.replace`` requires both paths on the same filesystem, which is
        # guaranteed here: the temp link and the handle both live under
        # ``data_dir``.
        tmp_link = opaque_path.with_name(opaque_path.name + ".linktmp")
        if tmp_link.exists() or tmp_link.is_symlink():
            tmp_link.unlink()
        tmp_link.symlink_to(absolute_target)
        os.replace(tmp_link, opaque_path)
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to point opaque permissions handle {opaque_path} at {host_path}: {e}") from e
    logger.debug("Pointed opaque latchkey permissions handle {} -> {}", opaque_path, host_path)


def dump_permissions_text(config: LatchkeyPermissionsConfig) -> str:
    """Serialize a permissions config the way every file this plugin writes is serialized.

    An empty ``schemas`` dict is omitted from the output (detent accepts
    both shapes); ``rules`` is always emitted, even when empty.
    """
    return config.model_dump_json(indent=2, exclude=_excluded_permissions_fields(config))


def dump_compact_permissions_text(config: LatchkeyPermissionsConfig) -> str:
    """Serialize a permissions config with no whitespace between its tokens, for a wire that charges per byte.

    The same document as :func:`dump_permissions_text`, which is what a copy
    read back from such a wire is written out as here.
    """
    return config.model_dump_json(exclude=_excluded_permissions_fields(config))


@pure
def _excluded_permissions_fields(config: LatchkeyPermissionsConfig) -> set[str]:
    # Pydantic's ``exclude=`` drops the field entirely; we drop ``schemas``
    # when empty so existing on-disk files (and the gateway's own writers)
    # keep emitting the same ``{"rules": ...}`` shape they always have.
    return {"schemas"} if not config.schemas else set()


def save_permissions(path: Path, config: LatchkeyPermissionsConfig) -> None:
    """Atomically write the permissions config to disk with mode 0o600.

    Used by the pre-gateway-startup write paths (deny-all default,
    admin file, per-agent opaque baseline) and by the host-allowed-agent
    editors in :mod:`imbue.mngr_latchkey.agent_setup`.
    User-driven per-service grants still go through the gateway's
    ``permissions`` extension instead.
    """
    atomic_write(path, dump_permissions_text(config))
    logger.debug("Wrote permissions config to {} ({} rule(s))", path, len(config.rules))


def load_permissions_from_text(raw: str) -> LatchkeyPermissionsConfig:
    """Parse a permissions config that is not (yet) a file on this machine.

    What :func:`load_permissions` does once the bytes are in hand, exposed on
    its own so a config arriving from somewhere else -- a machine handing over
    the policy it is enforcing -- can be checked before it is stored.

    Raises:
        LatchkeyStoreError: when the text is not valid JSON, or does not match
            the documented schema.
    """
    try:
        return LatchkeyPermissionsConfig.model_validate_json(raw)
    except ValidationError as e:
        raise LatchkeyStoreError(f"Permissions config is malformed: {e}") from e


def load_permissions(path: Path) -> LatchkeyPermissionsConfig:
    """Read a permissions config from disk.

    Used by the host-allowed-agent editors in
    :mod:`imbue.mngr_latchkey.agent_setup` (and tests) to read an existing
    permissions file before editing it. The reverse of :func:`save_permissions`:
    parses the JSON file via Pydantic, which enforces the documented
    shape (``rules`` is a list of ``{scope: [perm, ...]}`` objects,
    ``schemas`` is an object of JSON values) and silently drops any
    other top-level keys (e.g. detent's ``include``, which older builds
    wrote) per the model's ``extra="ignore"`` config.

    Raises:
        LatchkeyStoreError: if the file is missing, unreadable, not
            valid JSON, or doesn't match the documented schema.
    """
    if not path.is_file():
        raise LatchkeyStoreError(f"Permissions file does not exist: {path}")
    try:
        raw = path.read_text()
    except OSError as e:
        raise LatchkeyStoreError(f"Failed to read permissions file {path}: {e}") from e
    try:
        return load_permissions_from_text(raw)
    except LatchkeyStoreError as e:
        raise LatchkeyStoreError(f"Permissions file {path} is malformed: {e}") from e
