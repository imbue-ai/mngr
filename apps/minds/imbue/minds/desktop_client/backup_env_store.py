"""Per-workspace restic env files, kept by the Imbue Studio app on this computer.

For every workspace with backups configured, Imbue Studio keeps the whole
``restic.env`` (repository URL + backend credentials + the workspace's random
``RESTIC_PASSWORD``) here, 0600, under the minds env's data dir, as the
workspace's canonical env. Restic runs on this computer with it: to list the
snapshots behind the home page's badge, and to restore, export and trim.

A workspace that sets up its own backups makes that file itself
(``data/.secrets/restic.env`` there), and the copy here is a cache of it, which
``backup_credentials_mirror`` writes from what the workspace answers. For a
workspace on a template from before that, Imbue Studio makes the env, and the
copy inside the workspace is written from this one.

These files outlast a workspace's destroy, so a stopped or destroyed
workspace's backups stay reachable for status checks and restores. They go
when the workspace's backup is reaped: its retention has ended, or its
repository at the backup store is gone.
"""

import hashlib
import os
import re
from collections.abc import Mapping
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from typing import Final

from loguru import logger
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.errors import BackupProvisioningError
from imbue.minds.workspace_programs.backup_support import ENV_ARCHIVE_TIMESTAMP_FORMAT
from imbue.mngr.primitives import AgentId
from imbue.mngr.utils.file_utils import atomic_write

_BACKUP_ENV_DIRNAME = "backup_envs"
# An archive id is exactly one such timestamp, so a client-supplied id can
# only ever name a file inside the env directory.
_ENV_ARCHIVE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^\d{8}T\d{6}Z$")


class ArchivedBackupEnv(FrozenModel):
    """One archived canonical restic.env of a workspace (a previous backup destination)."""

    archive_id: str = Field(description="The archive timestamp suffix; names the archive in API routes")
    archived_at: datetime = Field(description="When the env was archived (parsed from the suffix, UTC)")
    path: Path = Field(description="The archive file")


def backup_env_dir(paths: InstallationPaths) -> Path:
    """Return the directory holding the canonical per-workspace restic env files."""
    return paths.data_dir / _BACKUP_ENV_DIRNAME


def canonical_env_path(paths: InstallationPaths, agent_id: AgentId) -> Path:
    """Return the path of the canonical restic.env for ``agent_id``."""
    return backup_env_dir(paths) / f"{agent_id}.env"


def has_canonical_env(paths: InstallationPaths, agent_id: AgentId) -> bool:
    """Return whether a canonical restic.env exists for ``agent_id``."""
    return canonical_env_path(paths, agent_id).is_file()


def _read_exact_text(path: Path) -> str:
    """The file's text exactly as it was written, line endings included.

    A copy's digest is compared with the one the workspace takes of its own file, so the text must not be
    changed on the way in. Bytes that are no UTF-8 are replaced, as the workspace's reader replaces them.
    """
    return path.read_bytes().decode("utf-8", errors="replace")


def _read_env_file(path: Path, description: str) -> str | None:
    if not path.is_file():
        return None
    try:
        return _read_exact_text(path)
    except OSError as e:
        raise BackupProvisioningError(f"Could not read {description} restic.env at {path}: {e}") from e


def _write_env_file(path: Path, content: str, description: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # atomic_write goes through a uniquely named 0600 temp file in the
        # same directory, so concurrent writers of one workspace's env (request
        # threads and the sync scheduler both materialize it) never share a
        # temp file, and a reader never sees a partial secret. It keeps an
        # existing file's mode, so pin 0600 explicitly.
        atomic_write(path, content)
        path.chmod(0o600)
    except OSError as e:
        raise BackupProvisioningError(f"Could not write {description} restic.env at {path}: {e}") from e


def _archive_env_file(path: Path, agent_id: AgentId, now: datetime, description: str) -> Path | None:
    if not path.is_file():
        return None
    archive_path = path.with_name(f"{agent_id}.env.{now.strftime(ENV_ARCHIVE_TIMESTAMP_FORMAT)}")
    try:
        path.rename(archive_path)
    except OSError as e:
        raise BackupProvisioningError(f"Could not archive {description} restic.env at {path}: {e}") from e
    return archive_path


def read_canonical_env(paths: InstallationPaths, agent_id: AgentId) -> str | None:
    """Return the canonical restic.env contents for ``agent_id``, or None if absent."""
    return _read_env_file(canonical_env_path(paths, agent_id), "canonical")


def write_canonical_env(paths: InstallationPaths, agent_id: AgentId, content: str) -> None:
    """Write (overwriting) the canonical restic.env for ``agent_id``, mode 0600."""
    _write_env_file(canonical_env_path(paths, agent_id), content, "canonical")


def env_content_sha256(content: str) -> str:
    """Hex sha256 of an env file's exact bytes (the drift-comparison currency)."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def archive_canonical_env(paths: InstallationPaths, agent_id: AgentId, *, now: datetime) -> Path | None:
    """Move the canonical restic.env aside to ``<agent_id>.env.<timestamp>``.

    Used before re-provisioning a workspace against a new destination so the
    old repository stays reachable through the archived copy. Returns the
    archive path, or None when no canonical env exists.
    """
    return _archive_env_file(canonical_env_path(paths, agent_id), agent_id, now, "canonical")


def _time_after_earlier_archives(paths: InstallationPaths, agent_id: AgentId) -> datetime:
    """Now, or one second past the workspace's newest archive.

    An archive is named by the second it was made in, so one made within a
    second of the newest would otherwise take its name.
    """
    earlier_archives = list_archived_envs(paths, agent_id)
    now = datetime.now(timezone.utc)
    if earlier_archives:
        now = max(now, earlier_archives[0].archived_at + timedelta(seconds=1))
    return now


def archive_canonical_env_after_earlier_archives(paths: InstallationPaths, agent_id: AgentId) -> Path | None:
    """Archive the canonical restic.env now, under a name later than every archive the workspace has."""
    return archive_canonical_env(paths, agent_id, now=_time_after_earlier_archives(paths, agent_id))


def write_archived_env(paths: InstallationPaths, agent_id: AgentId, content: str) -> Path:
    """Keep ``content`` as an archived env of the workspace, under a name later than every archive it has.

    For credentials that are not the canonical env's to move aside: a copy of
    the env about to be replaced by another repository's.
    """
    now = _time_after_earlier_archives(paths, agent_id)
    canonical_path = canonical_env_path(paths, agent_id)
    archive_path = canonical_path.with_name(f"{canonical_path.name}.{now.strftime(ENV_ARCHIVE_TIMESTAMP_FORMAT)}")
    try:
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(archive_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, content.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError as e:
        raise BackupProvisioningError(f"Could not write archived restic.env at {archive_path}: {e}") from e
    return archive_path


def replace_canonical_env(paths: InstallationPaths, agent_id: AgentId, content: str) -> bool:
    """Make ``content`` the canonical env, keeping the one it replaces when that opens another repository.

    The env in use may hold the only copy of its repository's password here, so it is kept as an archive
    (unless an archive already holds it) before the new one is written whole over it. One for the same
    repository is replaced outright: the new one holds the same password. Returns whether there was a
    canonical env that was kept aside.
    """
    held = read_canonical_env(paths, agent_id)
    if held == content:
        return False
    is_kept_aside = False
    if held is not None and repository_of_env(held) != repository_of_env(content):
        if read_archived_envs_by_repository(paths, agent_id).get(repository_of_env(held)) != held:
            write_archived_env(paths, agent_id, held)
            is_kept_aside = True
    write_canonical_env(paths, agent_id, content)
    return is_kept_aside


def list_archived_envs(paths: InstallationPaths, agent_id: AgentId) -> list[ArchivedBackupEnv]:
    """The workspace's archived canonical envs, newest first (previous backup destinations)."""
    env_dir = backup_env_dir(paths)
    if not env_dir.is_dir():
        return []
    archives: list[ArchivedBackupEnv] = []
    for archive_path in env_dir.glob(f"{agent_id}.env.*"):
        archive_id = archive_path.name.rsplit(".", 1)[-1]
        if not _ENV_ARCHIVE_ID_RE.match(archive_id):
            continue
        archived_at = datetime.strptime(archive_id, ENV_ARCHIVE_TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)
        archives.append(ArchivedBackupEnv(archive_id=archive_id, archived_at=archived_at, path=archive_path))
    return sorted(archives, key=lambda archive: archive.archived_at, reverse=True)


def remove_canonical_env_and_archives(paths: InstallationPaths, agent_id: AgentId) -> None:
    """Delete the workspace's canonical env and every archived one.

    For a workspace whose backups are gone (reaped, evicted, or cleaned up as
    an orphan): the archives name previous destinations that are no longer
    worth listing, and hold the credentials of a storage nobody restores from.
    """
    canonical_env_path(paths, agent_id).unlink(missing_ok=True)
    for archive in list_archived_envs(paths, agent_id):
        archive.path.unlink(missing_ok=True)


def read_archived_env(paths: InstallationPaths, agent_id: AgentId, archive_id: str) -> str | None:
    """The contents of one archived canonical env, or None when no such archive exists.

    ``archive_id`` must be a bare archive timestamp; anything else (a path, a
    malformed id) answers None rather than reaching outside the env directory.
    """
    if not _ENV_ARCHIVE_ID_RE.match(archive_id):
        return None
    archive_path = canonical_env_path(paths, agent_id).with_name(f"{agent_id}.env.{archive_id}")
    if not archive_path.is_file():
        return None
    try:
        return _read_exact_text(archive_path)
    except OSError as e:
        raise BackupProvisioningError(f"Could not read archived restic.env at {archive_path}: {e}") from e


def list_previous_destination_envs(paths: InstallationPaths, agent_id: AgentId) -> list[ArchivedBackupEnv]:
    """The archived envs naming a repository other than the current canonical env's, newest first.

    An archive of the current repository (backups turned off and on again, a
    destination change rolled back after ``restic init``) is not a previous
    destination: its token is gone and its snapshots are the current ones.
    """
    canonical = read_canonical_env(paths, agent_id)
    current_repository = _repository_key(parse_restic_env(canonical)) if canonical is not None else None
    previous: list[ArchivedBackupEnv] = []
    for archive in list_archived_envs(paths, agent_id):
        try:
            archived_repository = _repository_key(parse_restic_env(_read_exact_text(archive.path)))
        except OSError as e:
            logger.warning("Skipping unreadable archived restic.env {} for {}: {}", archive.path.name, agent_id, e)
            continue
        if archived_repository != current_repository:
            previous.append(archive)
    return previous


@pure
def _repository_key(env: dict[str, str]) -> str:
    """A ``RESTIC_REPOSITORY`` value normalized for equality (restic treats the trailing slash as optional)."""
    return env.get("RESTIC_REPOSITORY", "").strip().rstrip("/")


@pure
def repository_of_env(env_content: str) -> str:
    """The address of the repository an env's credentials open, normalized for equality; ``""`` when it names none."""
    return _repository_key(parse_restic_env(env_content))


def read_archived_envs_by_repository(paths: InstallationPaths, agent_id: AgentId) -> dict[str, str]:
    """The workspace's archived envs by the repository each opens, keeping the newest one of a repository."""
    by_repository: dict[str, str] = {}
    for archive in list_archived_envs(paths, agent_id):
        try:
            content = _read_exact_text(archive.path)
        except OSError as e:
            logger.warning("Skipping unreadable archived restic.env {} for {}: {}", archive.path.name, agent_id, e)
            continue
        by_repository.setdefault(repository_of_env(content), content)
    return by_repository


def archived_password_for_repository(paths: InstallationPaths, agent_id: AgentId, repository: str) -> str | None:
    """The ``RESTIC_PASSWORD`` the newest archived env naming ``repository`` holds, or None.

    A repository is keyed once, by the password of the env that initialized
    it; an archived env naming the same repository (a destination change
    rolled back after ``restic init``, or backups turned off and on again)
    is the only place that password survives, so re-provisioning the same
    repository must reuse it rather than key a new one it cannot open.
    """
    wanted = _repository_key({"RESTIC_REPOSITORY": repository})
    for archive in list_archived_envs(paths, agent_id):
        try:
            env = parse_restic_env(_read_exact_text(archive.path))
        except OSError as e:
            logger.warning("Skipping unreadable archived restic.env {} for {}: {}", archive.path.name, agent_id, e)
            continue
        if _repository_key(env) == wanted and env.get("RESTIC_PASSWORD"):
            return env["RESTIC_PASSWORD"]
    return None


# The R2 endpoint marker identifying a legacy (per-bucket S3) imbue_cloud repository.
# CLEANUP: remove the legacy bucket parsing once the backup-store migration's
# legacy reap has run on production and no env names an S3 bucket Imbue Cloud
# made: no canonical env, and no archived env a workspace's record keeps, which
# ``is_own_storage_env`` would otherwise take for storage of the user's own.
_R2_ENDPOINT_MARKER: Final[str] = ".r2.cloudflarestorage.com"
# A backup-store repository: restic's REST backend on the per-environment
# Worker, at ``<hyphen-stripped user id>/<workspace id>/``. The two trailing
# path segments are what distinguish it from a user's own rest-server.
_BACKUP_STORE_REPOSITORY_RE: Final[re.Pattern[str]] = re.compile(
    r"^rest:https?://[^/]+/(?P<user>[0-9a-f]{32})/(?P<workspace>agent-[0-9a-f]+)/?$"
)


class BackupStoreRepository(FrozenModel):
    """The coordinates of a backup-store repository parsed from its restic REST URL."""

    user_segment: str = Field(description="The owner's SuperTokens user id with hyphens stripped")
    workspace_id: str = Field(description="The workspace id the repository belongs to")

    @property
    def path(self) -> str:
        """The ``<user>/<workspace>`` repository path (the record's backup_bucket value)."""
        return f"{self.user_segment}/{self.workspace_id}"


@pure
def parse_backup_store_repository(repository: str) -> BackupStoreRepository | None:
    """Parse a ``RESTIC_REPOSITORY`` value into backup-store coordinates, or None for any other backend."""
    match = _BACKUP_STORE_REPOSITORY_RE.match(repository.strip())
    if match is None:
        return None
    return BackupStoreRepository(user_segment=match.group("user"), workspace_id=match.group("workspace"))


@pure
def backup_store_repository_from_env(env_content: str) -> BackupStoreRepository | None:
    """The backup-store coordinates of a canonical env, or None for a legacy bucket or BYO backend."""
    return parse_backup_store_repository(parse_restic_env(env_content).get("RESTIC_REPOSITORY", ""))


@pure
def is_legacy_bucket_repository(repository: str) -> bool:
    """Whether a ``RESTIC_REPOSITORY`` value is a legacy per-workspace R2 bucket over S3."""
    return repository.startswith("s3:") and _R2_ENDPOINT_MARKER in repository


@pure
def split_backup_bucket_name_from_env(env_content: str) -> tuple[str, str] | None:
    """``(owner_prefix, short_name)`` of a legacy backup bucket from a canonical env, else None.

    Legacy imbue_cloud repositories look like
    ``s3:https://<acct>.r2.cloudflarestorage.com/<owner-prefix>--<short-name>``;
    a backup-store repository or a bring-your-own backend answers None.
    """
    repository = parse_restic_env(env_content).get("RESTIC_REPOSITORY", "")
    if not is_legacy_bucket_repository(repository):
        return None
    bucket_name = repository.rstrip("/").rsplit("/", 1)[-1]
    if "--" not in bucket_name:
        return None
    owner_prefix, _, short_name = bucket_name.partition("--")
    return owner_prefix, short_name


@pure
def full_backup_bucket_name_from_env(env_content: str) -> str | None:
    """The full R2 bucket name of a legacy backup bucket from a canonical env, else None."""
    parsed = split_backup_bucket_name_from_env(env_content)
    if parsed is None:
        return None
    owner_prefix, short_name = parsed
    return f"{owner_prefix}--{short_name}"


@pure
def backup_location_from_env(env_content: str) -> str | None:
    """The workspace record's ``backup_bucket`` value for a canonical env, or None for BYO backends.

    A backup-store repository is recorded as its ``<user>/<workspace>`` path;
    a legacy bucket as its full R2 name. Both reapers accept either shape.
    """
    store = backup_store_repository_from_env(env_content)
    if store is not None:
        return store.path
    return full_backup_bucket_name_from_env(env_content)


@pure
def is_own_storage_env(env_content: str) -> bool:
    """Whether an env's credentials are for storage of the user's own: any repository that is not one Imbue Cloud made.

    The web client makes the same judgment (``isOwnStorageEnv`` in
    ``platform/workspace/resticEnv.ts``), and ``frontend/own-storage-env-cases.json``
    holds the two to it.
    """
    return backup_location_from_env(env_content) is None


@pure
def holds_own_storage_credentials(
    env_in_use: str | None, archived_env_by_repository: Mapping[str, str] | None
) -> bool:
    """Whether a workspace's backup credentials, those in use and those it keeps of repositories it left, include
    any for storage of the user's own."""
    envs = ([env_in_use] if env_in_use is not None else []) + list((archived_env_by_repository or {}).values())
    return any(is_own_storage_env(env) for env in envs)


def parse_restic_env(content: str) -> dict[str, str]:
    """Parse a KEY=value restic env block into a dict.

    Mirrors the host_backup ``parse_restic_env_file`` envelope: supports a
    leading ``export``, strips one layer of matched surrounding quotes,
    ignores comments / blanks / keyless lines, and performs no shell
    expansion.
    """
    result: dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        result[key] = value
    return result
