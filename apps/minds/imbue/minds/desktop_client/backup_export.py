"""Export a workspace's latest restic snapshot as a downloadable zip.

Imbue Studio holds the canonical ``restic.env`` for each workspace, so it can build a
zip of the latest snapshot from the Imbue Studio machine -- without the workspace
being reachable -- by restoring the snapshot to a temporary directory and
zipping it. (``restic restore`` downloads in parallel and is ~50x faster than
``restic dump --archive zip``, which fetches blobs sequentially.) The zip is
written to a ``/tmp`` path keyed by host id, so repeated exports overwrite the
previous file rather than accumulating.
"""

import os
import shutil
import tempfile
import threading
import time
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from loguru import logger

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client import restic_cli
from imbue.minds.desktop_client.backup_env_store import parse_restic_env
from imbue.minds.desktop_client.backup_env_store import read_archived_env
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.errors import BackupProvisioningError
from imbue.mngr.primitives import AgentId

_EXPORT_DIR = Path("/tmp")
_EXPORT_FILENAME_PREFIX = "minds-backup-export-"
_RESTORE_DIR_PREFIX = "minds-backup-restore-"
# Fast zip: the restored files aren't pre-compressed, but download convenience
# matters more than ratio here, so use the cheapest deflate level.
_ZIP_COMPRESS_LEVEL = 1
# The zip format can't represent timestamps before 1980 (and ``ZipFile.write``
# rejects them outright). Some restored files legitimately carry such mtimes
# (e.g. epoch-0 placeholders), so clamp to this floor.
_MIN_ZIP_DATE_TIME = (1980, 1, 1, 0, 0, 0)


class BackupExportError(BackupProvisioningError):
    """Raised when a workspace's snapshot cannot be exported to a zip."""


def export_zip_path_for_host(host_id: str) -> Path:
    """Return the /tmp path the export zip is written to (keyed by host id)."""
    return _EXPORT_DIR / f"{_EXPORT_FILENAME_PREFIX}{host_id}.zip"


def _zip_date_time(mtime: float) -> tuple[int, int, int, int, int, int]:
    """Return a zip-legal (>= 1980) local date_time tuple for ``mtime``."""
    try:
        parsed = time.localtime(mtime)[:6]
    except (OSError, ValueError, OverflowError):
        return _MIN_ZIP_DATE_TIME
    return parsed if parsed >= _MIN_ZIP_DATE_TIME else _MIN_ZIP_DATE_TIME


def _zip_directory_contents(source_dir: Path, zip_path: Path) -> None:
    """Write a zip of everything under ``source_dir`` (paths relative to it).

    Builds each ``ZipInfo`` by hand (rather than ``ZipFile.write``) so pre-1980
    mtimes are clamped instead of raising, symlinks are stored as symlinks
    rather than followed, and large files stream instead of loading into memory.
    """
    with zipfile.ZipFile(
        zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=_ZIP_COMPRESS_LEVEL
    ) as archive:
        for entry in sorted(source_dir.rglob("*")):
            info = entry.lstat()
            arcname = entry.relative_to(source_dir).as_posix()
            is_symlink = entry.is_symlink()
            is_dir = entry.is_dir() and not is_symlink
            zinfo = zipfile.ZipInfo(arcname + "/" if is_dir else arcname, date_time=_zip_date_time(info.st_mtime))
            # Preserve unix mode bits (incl. the file-type, so symlinks/dirs restore correctly).
            zinfo.external_attr = (info.st_mode & 0xFFFF) << 16
            if is_dir:
                archive.writestr(zinfo, b"")
            elif is_symlink:
                archive.writestr(zinfo, os.readlink(entry))
            else:
                zinfo.compress_type = zipfile.ZIP_DEFLATED
                zinfo.file_size = info.st_size
                # ``ZipFile.open`` decides at open time whether the entry gets ZIP64
                # headers; without ``force_zip64`` a file over 2 GiB (or one that grew
                # since the lstat) raises "File size too large" when the entry closes.
                with entry.open("rb") as source_file, archive.open(zinfo, "w", force_zip64=True) as dest_file:
                    shutil.copyfileobj(source_file, dest_file)


# Agents with an export currently running in this process, so the backup
# reaper can skip a bucket that is mid-download rather than deleting it out
# from under the restore.
_EXPORTS_IN_FLIGHT: set[str] = set()
_EXPORTS_IN_FLIGHT_LOCK = threading.Lock()


@contextmanager
def _export_in_flight(agent_id: AgentId) -> Generator[None, None, None]:
    with _EXPORTS_IN_FLIGHT_LOCK:
        _EXPORTS_IN_FLIGHT.add(str(agent_id))
    try:
        yield
    finally:
        with _EXPORTS_IN_FLIGHT_LOCK:
            _EXPORTS_IN_FLIGHT.discard(str(agent_id))


def is_export_in_flight(agent_id: AgentId) -> bool:
    """Whether an export for this agent is currently running in this process."""
    with _EXPORTS_IN_FLIGHT_LOCK:
        return str(agent_id) in _EXPORTS_IN_FLIGHT


def list_exports_in_flight() -> tuple[AgentId, ...]:
    """The agents whose backup an export is currently reading in this process, in a stable order."""
    with _EXPORTS_IN_FLIGHT_LOCK:
        return tuple(AgentId(agent_id) for agent_id in sorted(_EXPORTS_IN_FLIGHT))


def export_snapshot_zip(
    *,
    paths: InstallationPaths,
    agent_id: AgentId,
    host_id: str,
    snapshot: str = "latest",
    parent_cg: ConcurrencyGroup | None = None,
    # None exports from the workspace's current backups; an archive id from
    # one of its previous backup destinations (an archived canonical env).
    archive_id: str | None = None,
) -> Path:
    """Restore the given snapshot (default ``latest``) and zip it; return the zip path.

    Raises ``BackupExportError`` when the workspace has no canonical restic.env
    (backups were never configured), the named archive does not exist, or the
    repository address is missing; propagates ``BackupProvisioningError`` if
    restic itself fails.
    """
    with _export_in_flight(agent_id):
        return _export_snapshot_zip_inner(
            paths=paths,
            agent_id=agent_id,
            host_id=host_id,
            snapshot=snapshot,
            parent_cg=parent_cg,
            archive_id=archive_id,
        )


def _export_snapshot_zip_inner(
    *,
    paths: InstallationPaths,
    agent_id: AgentId,
    host_id: str,
    snapshot: str,
    parent_cg: ConcurrencyGroup | None,
    archive_id: str | None,
) -> Path:
    content = (
        read_canonical_env(paths, agent_id) if archive_id is None else read_archived_env(paths, agent_id, archive_id)
    )
    if content is None and archive_id is not None:
        raise BackupExportError(f"No previous backup storage {archive_id} exists for {agent_id}")
    if content is None:
        raise BackupExportError(f"No backups are configured for {agent_id}")
    env = parse_restic_env(content)
    repository = env.get("RESTIC_REPOSITORY", "")
    if not repository:
        raise BackupExportError(f"Canonical restic.env for {agent_id} has no RESTIC_REPOSITORY")
    password = env.get("RESTIC_PASSWORD")
    backend_env = {key: value for key, value in env.items() if key not in ("RESTIC_REPOSITORY", "RESTIC_PASSWORD")}

    zip_path = export_zip_path_for_host(host_id)
    restore_dir = Path(tempfile.mkdtemp(prefix=f"{_RESTORE_DIR_PREFIX}{host_id}-", dir=_EXPORT_DIR))
    try:
        restic_cli.restore_snapshot(
            repository=repository,
            backend_env=backend_env,
            password=password,
            target_dir=restore_dir,
            snapshot=snapshot,
            parent_cg=parent_cg,
        )
        _zip_directory_contents(restore_dir, zip_path)
    finally:
        # Always clean up the (potentially large) restored tree.
        try:
            shutil.rmtree(restore_dir, ignore_errors=True)
        except OSError as e:
            logger.warning("Could not remove temp restore dir {}: {}", restore_dir, e)
    return zip_path
