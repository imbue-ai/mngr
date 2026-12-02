"""One notification for a workspace whose own backup setup has kept failing for about an hour.

A workspace sets up its own backups and tries a failed setup again by itself,
so most failures end without anyone doing anything. One that has lasted an
hour is unlikely to, and the user should hear of it with no window open. The
backend learns how a setup stands from the read of the backup state that its
mirror of the credentials makes of every workspace it can reach
(``backup_credentials_mirror``), and hands each read here.

The count starts at the first read of ``FAILED`` or ``AWAITING_STORAGE``. The
entry is raised by such a read once an hour has passed since then with no read
of ``READY`` or ``NONE`` in between. ``INITIALIZING``, which a setup reads
between its attempts, neither ends the count nor starts it afresh. A read of
``READY`` or of ``NONE`` (backups turned off) ends it, and no second entry is
raised until a read has said ``READY``.

When the count started and whether the entry was raised are kept on disk, one
file for each workspace, so restarting the app raises no second entry. The
file of a workspace destroyed from this device goes with it.
"""

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final
from typing import assert_never

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.notification_feed import NotificationFeed
from imbue.minds.desktop_client.workspace_event_card import build_workspace_system_event_card
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupSetupState
from imbue.mngr.primitives import AgentId
from imbue.mngr.utils.file_utils import atomic_write

# Under the data directory: one file for each workspace whose setup is failing or was told of.
BACKUP_SETUP_WATCH_DIRNAME: Final[str] = "backup_setup_watch"
# How long a setup has to have been failing before the user is told.
BACKUP_SETUP_NOTICE_AFTER_SECONDS: Final[float] = 3600.0

BACKUP_SETUP_NOTICE_TITLE: Final[str] = "Backups are not running"
BACKUP_SETUP_NOTICE_BODY: Final[str] = (
    "Setting up this workspace's backups has been failing for an hour. "
    "Open its Backup page to see what failed and when it is tried again."
)


class BackupSetupWatch(FrozenModel):
    """What is kept of one workspace's failing backup setup between reads."""

    failing_since: float | None = Field(
        default=None,
        description=(
            "When the setup was first read as FAILED or AWAITING_STORAGE in the count under way, seconds "
            "since the epoch; None when no count is under way"
        ),
    )
    is_notice_raised: bool = Field(
        default=False, description="Whether the entry was raised and no read has said READY since"
    )


@pure
def watch_after_setup_read(
    watch: BackupSetupWatch, state: WorkspaceBackupSetupState, now: float
) -> tuple[BackupSetupWatch, bool]:
    """What is kept after a read of ``state`` at ``now``, and whether that read raises the entry."""
    match state:
        case WorkspaceBackupSetupState.READY:
            return BackupSetupWatch(), False
        case WorkspaceBackupSetupState.NONE:
            return BackupSetupWatch(failing_since=None, is_notice_raised=watch.is_notice_raised), False
        case WorkspaceBackupSetupState.INITIALIZING:
            return watch, False
        case WorkspaceBackupSetupState.FAILED | WorkspaceBackupSetupState.AWAITING_STORAGE:
            failing_since = watch.failing_since if watch.failing_since is not None else now
            is_raised_now = not watch.is_notice_raised and now - failing_since >= BACKUP_SETUP_NOTICE_AFTER_SECONDS
            return (
                BackupSetupWatch(
                    failing_since=failing_since, is_notice_raised=watch.is_notice_raised or is_raised_now
                ),
                is_raised_now,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _watch_path(records_dir: Path, agent_id: AgentId) -> Path:
    return records_dir / f"{agent_id}.json"


def forget_backup_setup_watch(records_dir: Path, agent_id: AgentId) -> None:
    """Drop what is kept of the backup setup of a workspace that is gone, which no read will end."""
    try:
        _watch_path(records_dir, agent_id).unlink(missing_ok=True)
    except OSError as e:
        logger.warning("Could not drop what is kept of the backup setup of {}: {}", agent_id, e)


class BackupSetupFailureNotifier(MutableModel):
    """Raises the one entry for each workspace whose backup setup keeps failing, from the reads it is handed."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    records_dir: Path = Field(frozen=True, description="Directory holding one <agent_id>.json per workspace")
    notification_feed: NotificationFeed = Field(frozen=True, description="The feed the entry is appended to")
    backend_resolver: BackendResolverInterface = Field(
        frozen=True, description="Resolves the workspace's display name and accent for the entry"
    )
    get_now_seconds: Callable[[], float] = Field(
        default=time.time,
        frozen=True,
        description="The wall clock the hour is measured on: the count has to carry across a restart of the app",
    )
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def _read_watch(self, agent_id: AgentId) -> BackupSetupWatch:
        try:
            return BackupSetupWatch.model_validate_json(
                _watch_path(self.records_dir, agent_id).read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            return BackupSetupWatch()
        except (OSError, ValueError) as e:
            logger.warning("Could not read what is kept of the backup setup of {}: {}", agent_id, e)
            return BackupSetupWatch()

    def _write_watch(self, agent_id: AgentId, watch: BackupSetupWatch) -> bool:
        path = _watch_path(self.records_dir, agent_id)
        try:
            if watch == BackupSetupWatch():
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(path, watch.model_dump_json())
        except OSError as e:
            logger.warning("Could not keep how the backup setup of {} stands: {}", agent_id, e)
            return False
        return True

    def note_setup_read(self, agent_id: AgentId, state: WorkspaceBackupSetupState) -> None:
        """Take one read of how a workspace's backup setup stands, and raise the entry when it is due."""
        with self._lock:
            watch = self._read_watch(agent_id)
            next_watch, is_raised_now = watch_after_setup_read(watch, state, self.get_now_seconds())
            if next_watch == watch:
                return
            # An entry whose raising could not be kept would be raised again by the next read, so it waits.
            if not self._write_watch(agent_id, next_watch) or not is_raised_now:
                return
        logger.info("The backup setup of {} has kept failing; telling the user", agent_id)
        self.notification_feed.append_system_event(
            build_workspace_system_event_card(
                agent_id=agent_id,
                title=BACKUP_SETUP_NOTICE_TITLE,
                body=BACKUP_SETUP_NOTICE_BODY,
                # The default route of a workspace's entry is its Backup page.
                link_path="",
                backend_resolver=self.backend_resolver,
            )
        )
