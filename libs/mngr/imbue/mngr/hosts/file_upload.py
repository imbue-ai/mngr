import os
import shutil
import tempfile
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Final
from uuid import uuid4

from loguru import logger

from imbue.imbue_common.logging import log_span
from imbue.mngr.errors import MngrError
from imbue.mngr.interfaces.data_types import HarnessFileSpec
from imbue.mngr.interfaces.host import OnlineHostInterface
from imbue.mngr.interfaces.host import UploadFileSpec
from imbue.mngr.utils.file_utils import write_bytes_with_mode

# A source is either a local file to copy, or in-memory content to write.
FileSource = bytes | str | Path

# Names the local directory a batch is staged in for rsync. It is removed when the transfer ends, which a kill
# of the process skips, so whoever uploads files that hold credentials can look for what was left behind.
UPLOAD_STAGING_DIR_PREFIX: Final[str] = "mngr-upload-"


def resolve_remote_path(dest_path: Path, remote_home: str) -> Path:
    """Resolve a destination to an absolute remote path.

    ``~`` resolves to the remote home, ``~/x`` to ``<home>/x``, a relative path to
    ``<home>/<path>`` (matching ``write_file``'s relative-to-login-dir semantics on a
    remote host), and an absolute path is returned unchanged.
    """
    dest_str = str(dest_path)
    if dest_str == "~":
        return Path(remote_home)
    if dest_str.startswith("~/"):
        return Path(remote_home) / dest_str.removeprefix("~/")
    if dest_path.is_absolute():
        return dest_path
    return Path(remote_home) / dest_path


def _write_source(source: FileSource, dest: Path, mode: int | None) -> None:
    """Write a single source to an absolute local ``dest`` (creating parents), with ``mode`` when one is given."""
    if isinstance(source, Path):
        # On a local host the source can already BE the destination (e.g. a file
        # already present in the agent work_dir). copyfile would raise SameFileError,
        # so treat that as a no-op -- the file is already in place. For a remote
        # target the dest is in the staging dir, never the source, so this never
        # triggers there.
        if source.resolve() == dest.resolve():
            if mode is not None:
                dest.chmod(mode)
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        if mode is not None:
            write_bytes_with_mode(dest, source.read_bytes(), mode)
        else:
            # copyfile (not copy2) writes with default perms and does not preserve the
            # source file's mode.
            shutil.copyfile(source, dest)
    elif isinstance(source, bytes):
        dest.parent.mkdir(parents=True, exist_ok=True)
        if mode is not None:
            write_bytes_with_mode(dest, source, mode)
        else:
            dest.write_bytes(source)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if mode is not None:
            write_bytes_with_mode(dest, source.encode("utf-8"), mode)
        else:
            dest.write_text(source)


def upload_files_in_bulk(
    target_host: OnlineHostInterface,
    files: Mapping[Path, FileSource],
    remote_home: str,
    skip_missing: bool,
) -> int:
    """Transfer many files to ``target_host`` in a single rsync (remote) or copy (local).

    ``files`` maps a destination to a source (a local ``Path`` to copy, or
    ``bytes``/``str`` content to write). Returns the number of files transferred.

    A ``Path`` source that does not exist locally raises ``MngrError`` by default --
    callers that genuinely upload an optional/best-effort set (e.g. agent file
    transfers whose required files were already validated, or collected deploy files)
    pass ``skip_missing=True`` to skip them instead.

    For a remote target, destinations are interpreted as remote paths (absolute,
    ``~``/``~/...``, or relative-to-home via ``remote_home``), staged into a local
    temp dir, and transferred with one ``copy_local_directory`` (rsync) into the
    *tightest common-ancestor directory* of the destinations. Targeting the common
    ancestor (rather than "/") keeps rsync from stamping perms/mtimes on intermediate
    directories we are not writing into (the volume root, the agent-state dir, ...).
    Note that what actually protects against clobbering a symlinked directory (e.g.
    Modal's host_dir symlink into the mounted volume) is ``--keep-dirlinks`` inside
    ``copy_local_directory`` -- the common-ancestor scoping is hygiene on top of that.
    For a local target the files are written directly to the destination as given
    (preserving ``write_file``'s relative-to-cwd semantics); ``remote_home`` is unused
    and rsync is unnecessary since writes are local.
    """
    return _upload_in_bulk(target_host, files, {}, remote_home, skip_missing, is_one_transfer_per_directory=False)


def upload_file_specs(target_host: OnlineHostInterface, specs: Sequence[UploadFileSpec], remote_home: str) -> int:
    """Upload the files a create names (``--upload-file``) to ``target_host``, one bulk transfer for each
    directory they land in.

    The files a create names land wherever it says, and the directory a transfer is made into takes the
    staging directory's permissions. One transfer into the common ancestor of unrelated directories
    (``/run/secrets`` and a home directory) would be one into ``/``, so no transfer is made above a file's own
    directory.

    A file that names a mode has it before it holds anything, here and on the host: it is staged with that
    mode, and rsync, which carries the permissions over, writes it under a name of its own that only the owner
    can read before it moves it into place. A source that does not exist locally raises ``MngrError`` before
    anything is transferred. Returns the number of files transferred.
    """
    return _upload_in_bulk(
        target_host,
        {spec.remote_path: spec.local_path for spec in specs},
        {spec.remote_path: int(spec.mode, 8) for spec in specs if spec.mode is not None},
        remote_home,
        skip_missing=False,
        is_one_transfer_per_directory=True,
    )


def upload_harness_files(
    target_host: OnlineHostInterface, state_dir: Path, files: Mapping[Path, HarnessFileSpec]
) -> None:
    """Write ``files``, keyed by path relative to the agent's ``state_dir``, to ``target_host`` with their modes, each replacing the file at its path whole; a remote host gets them in one transfer."""
    resolved = [
        (state_dir / relative_path, harness_file.content.encode(), int(harness_file.mode, 8))
        for relative_path, harness_file in files.items()
    ]
    if target_host.is_local:
        for path, content, mode in resolved:
            _replace_file_with_mode(path, content, mode)
    else:
        # rsync moves each file into place only once it is whole.
        _rsync_into_common_ancestor(target_host, resolved)


def _replace_file_with_mode(path: Path, content: bytes, mode: int) -> None:
    """Write ``content`` with ``mode`` to a sibling temp file and rename it over ``path``, so a reader sees the old file or the whole new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        write_bytes_with_mode(temp_path, content, mode)
        os.replace(temp_path, path)
    except OSError:
        temp_path.unlink(missing_ok=True)
        raise


def _upload_in_bulk(
    target_host: OnlineHostInterface,
    files: Mapping[Path, FileSource],
    # The mode of each destination that is written with one; any other gets the default.
    mode_by_dest: Mapping[Path, int],
    remote_home: str,
    skip_missing: bool,
    # Whether a remote host is sent one transfer for each directory a file lands in, where False is one
    # transfer into the common ancestor of them all.
    is_one_transfer_per_directory: bool,
) -> int:
    missing = [src for src in files.values() if isinstance(src, Path) and not src.exists()]
    if missing:
        if not skip_missing:
            raise MngrError("Upload source(s) do not exist locally: " + ", ".join(str(m) for m in missing))
        logger.debug("Skipping {} upload source(s) that do not exist locally", len(missing))
    present = [(dest, src) for dest, src in files.items() if not (isinstance(src, Path) and not src.exists())]
    if not present:
        return 0

    if target_host.is_local:
        for dest_path, source in present:
            _write_source(source, dest_path, mode_by_dest.get(dest_path))
        return len(present)

    resolved = [(resolve_remote_path(dest, remote_home), source, mode_by_dest.get(dest)) for dest, source in present]
    if is_one_transfer_per_directory:
        transfers_by_directory: dict[Path, list[tuple[Path, FileSource, int | None]]] = {}
        for remote_abs, source, mode in resolved:
            transfers_by_directory.setdefault(remote_abs.parent, []).append((remote_abs, source, mode))
        transfers = list(transfers_by_directory.values())
    else:
        transfers = [resolved]
    for transfer in transfers:
        _rsync_into_common_ancestor(target_host, transfer)
    return len(present)


def _rsync_into_common_ancestor(
    target_host: OnlineHostInterface, resolved: Sequence[tuple[Path, FileSource, int | None]]
) -> None:
    """Stage ``resolved`` (absolute remote path, source, mode) and rsync it into the tightest directory that
    contains every destination (commonpath of the parent dirs), so rsync never touches unrelated ancestors like
    the volume root or the agent-state directory."""
    common_ancestor = Path(os.path.commonpath([str(remote_abs.parent) for remote_abs, _, _ in resolved]))
    with tempfile.TemporaryDirectory(prefix=UPLOAD_STAGING_DIR_PREFIX) as staging:
        staging_dir = Path(staging)
        for remote_abs, source, mode in resolved:
            _write_source(source, staging_dir / remote_abs.relative_to(common_ancestor), mode)
        with log_span("Uploading {} files to remote host via rsync into {}", len(resolved), common_ancestor):
            target_host.copy_local_directory(staging_dir, common_ancestor, None)
