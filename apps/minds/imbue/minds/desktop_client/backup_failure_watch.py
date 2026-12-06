"""What is kept, between reads, of something about a workspace's backups that keeps failing.

The backend tells the user once when a workspace's backup setup has kept failing
(``backup_setup_notice``), and once when its backup runs have (``backup_run_notice``).
Both count the same way, from the reads of the backup state that the mirror of the
credentials makes of every workspace it can reach (``backup_credentials_mirror``).

The count starts at the first read of ``FAILING``. The entry is raised by such a
read once the time to wait has passed since then with no read of ``HEALTHY`` or
``OFF`` in between. ``UNDECIDED`` neither ends the count nor starts it afresh. A
read of ``HEALTHY`` or of ``OFF`` ends it, and no second entry is raised until a
read has said ``HEALTHY``.

When the count started and whether the entry was raised are kept on disk, one
file for each workspace, so restarting the app raises no second entry. The file
of a workspace destroyed from this device goes with it.

``BackupFailureNotifier`` takes each read into that count and appends the entry
to the notification feed when one is due. What a read of the setup, or of the
runs, says of its health, how long to wait and how the entry is worded are each
notifier's own.
"""

import threading
import time
from collections.abc import Callable
from enum import auto
from pathlib import Path
from typing import assert_never

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.notification_feed import NotificationFeed
from imbue.minds.desktop_client.workspace_event_card import build_workspace_system_event_card
from imbue.mngr.primitives import AgentId
from imbue.mngr.utils.file_utils import atomic_write


class BackupHealth(UpperCaseStrEnum):
    """What one read says of something about a workspace's backups that may keep failing."""

    HEALTHY = auto()
    FAILING = auto()
    # Between two attempts, or with none made yet: says nothing either way.
    UNDECIDED = auto()
    # There is nothing to fail: backups are turned off, or the workspace says nothing of it.
    OFF = auto()


class BackupFailureWatch(FrozenModel):
    """What is kept of one failing thing about one workspace's backups between reads."""

    failing_since: float | None = Field(
        default=None,
        description=(
            "When it was first read as FAILING in the count under way, seconds since the epoch; None when no "
            "count is under way"
        ),
    )
    is_notice_raised: bool = Field(
        default=False, description="Whether the entry was raised and no read has said HEALTHY since"
    )


@pure
def watch_after_health_read(
    watch: BackupFailureWatch, health: BackupHealth, now: float, notice_after_seconds: float
) -> tuple[BackupFailureWatch, bool]:
    """What is kept after a read of ``health`` at ``now``, and whether that read raises the entry."""
    match health:
        case BackupHealth.HEALTHY:
            return BackupFailureWatch(), False
        case BackupHealth.OFF:
            return BackupFailureWatch(failing_since=None, is_notice_raised=watch.is_notice_raised), False
        case BackupHealth.UNDECIDED:
            return watch, False
        case BackupHealth.FAILING:
            failing_since = watch.failing_since if watch.failing_since is not None else now
            is_raised_now = not watch.is_notice_raised and now - failing_since >= notice_after_seconds
            return (
                BackupFailureWatch(
                    failing_since=failing_since, is_notice_raised=watch.is_notice_raised or is_raised_now
                ),
                is_raised_now,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _watch_path(records_dir: Path, agent_id: AgentId) -> Path:
    return records_dir / f"{agent_id}.json"


def forget_backup_failure_watch(records_dir: Path, agent_id: AgentId) -> None:
    """Drop what is kept under ``records_dir`` of a workspace that is gone, which no read will end."""
    try:
        _watch_path(records_dir, agent_id).unlink(missing_ok=True)
    except OSError as e:
        logger.warning("Could not drop what {} keeps of the backups of {}: {}", records_dir.name, agent_id, e)


def _read_watch(records_dir: Path, agent_id: AgentId) -> BackupFailureWatch:
    try:
        return BackupFailureWatch.model_validate_json(_watch_path(records_dir, agent_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return BackupFailureWatch()
    except (OSError, ValueError) as e:
        logger.warning("Could not read what {} keeps of the backups of {}: {}", records_dir.name, agent_id, e)
        return BackupFailureWatch()


def _write_watch(records_dir: Path, agent_id: AgentId, watch: BackupFailureWatch) -> bool:
    path = _watch_path(records_dir, agent_id)
    try:
        if watch == BackupFailureWatch():
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, watch.model_dump_json())
    except OSError as e:
        logger.warning("Could not keep in {} how the backups of {} stand: {}", records_dir.name, agent_id, e)
        return False
    return True


def note_backup_health_read(
    records_dir: Path, agent_id: AgentId, health: BackupHealth, now: float, notice_after_seconds: float
) -> bool:
    """Take one read into what ``records_dir`` keeps of a workspace, and answer whether it raises the entry.

    Two reads of one workspace must not be taken at once: the caller keeps them apart.
    """
    watch = _read_watch(records_dir, agent_id)
    next_watch, is_raised_now = watch_after_health_read(watch, health, now, notice_after_seconds)
    if next_watch == watch:
        return False
    # An entry whose raising could not be kept would be raised again by the next read, so it waits.
    return _write_watch(records_dir, agent_id, next_watch) and is_raised_now


class BackupFailureNotifier(MutableModel):
    """Raises the one entry for each workspace of which one thing about its backups keeps failing."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    records_dir: Path = Field(frozen=True, description="Directory holding one <agent_id>.json per workspace")
    notification_feed: NotificationFeed = Field(frozen=True, description="The feed the entry is appended to")
    backend_resolver: BackendResolverInterface = Field(
        frozen=True, description="Resolves the workspace's display name and accent for the entry"
    )
    get_now_seconds: Callable[[], float] = Field(
        default=time.time,
        frozen=True,
        description="The wall clock the wait is measured on: the count has to carry across a restart of the app",
    )
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def note_health_read(
        self, agent_id: AgentId, health: BackupHealth, notice_after_seconds: float, title: str, body: str
    ) -> None:
        """Take one read of a workspace, and raise the entry, worded ``title`` and ``body``, when it is due."""
        with self._lock:
            is_raised_now = note_backup_health_read(
                self.records_dir, agent_id, health, self.get_now_seconds(), notice_after_seconds
            )
        if not is_raised_now:
            return
        logger.info("Telling the user what has kept failing about the backups of {}: {}", agent_id, title)
        self.notification_feed.append_system_event(
            build_workspace_system_event_card(
                agent_id=agent_id,
                title=title,
                body=body,
                # The default route of a workspace's entry is its Backup page.
                link_path="",
                backend_resolver=self.backend_resolver,
            )
        )
