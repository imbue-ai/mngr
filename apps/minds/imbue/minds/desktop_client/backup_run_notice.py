"""One notification for a workspace whose backups have kept failing for about an hour.

A workspace's backup service tries again at its next backup, so one backup
that fails often says nothing. A workspace whose backups have not been
succeeding for an hour is one whose owner should hear of it with no window
open: its card and its Backup page say so only to someone looking. The backend
learns how the runs stand from the same read of the backup state that tells it
of a failing setup (``backup_setup_notice``).

A read of ``FAILING``, ``OUT_OF_STORAGE`` or ``STALE`` is one of backups that
are not succeeding, ``UP_TO_DATE`` one of backups that are, and ``RUNNING`` and
``NONE_YET`` say nothing either way. A workspace that answers nothing of its
runs has none to fail: its backups are off or not set up, or it is on a
template from before it said. ``backup_failure_watch`` says how those reads are
counted and what is kept of them.
"""

from typing import Final
from typing import assert_never

from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.backup_failure_watch import BackupFailureNotifier
from imbue.minds.desktop_client.backup_failure_watch import BackupHealth
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupRunState
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupRuns
from imbue.mngr.primitives import AgentId

# Under the data directory: one file for each workspace whose backups are failing or were told of.
BACKUP_RUN_WATCH_DIRNAME: Final[str] = "backup_run_watch"
# How long backups have to have been failing before the user is told.
BACKUP_RUN_NOTICE_AFTER_SECONDS: Final[float] = 3600.0

BACKUP_RUN_NOTICE_TITLE: Final[str] = "Backups are failing"
BACKUP_RUN_NOTICE_BODY: Final[str] = (
    "This workspace has not backed up successfully for an hour. Open its Backup page to see what is wrong."
)
BACKUP_RUN_OUT_OF_STORAGE_NOTICE_TITLE: Final[str] = "Backups are out of storage"
BACKUP_RUN_OUT_OF_STORAGE_NOTICE_BODY: Final[str] = (
    "This workspace has not backed up for an hour because your plan has no room for its backups. "
    "Open its Backup page to see what to do."
)


@pure
def backup_run_health(runs: WorkspaceBackupRuns | None) -> BackupHealth:
    """What a read of ``runs`` says of whether the workspace's backups keep failing."""
    if runs is None:
        return BackupHealth.OFF
    match runs.state:
        case WorkspaceBackupRunState.UP_TO_DATE:
            return BackupHealth.HEALTHY
        case WorkspaceBackupRunState.RUNNING | WorkspaceBackupRunState.NONE_YET:
            return BackupHealth.UNDECIDED
        case WorkspaceBackupRunState.FAILING | WorkspaceBackupRunState.OUT_OF_STORAGE | WorkspaceBackupRunState.STALE:
            return BackupHealth.FAILING
        case _ as unreachable:
            assert_never(unreachable)


class BackupRunFailureNotifier(BackupFailureNotifier):
    """Raises the one entry for each workspace whose backups keep failing, from the reads it is handed."""

    def note_run_read(self, agent_id: AgentId, runs: WorkspaceBackupRuns | None) -> None:
        """Take one read of how a workspace's backup runs stand, and raise the entry when it is due."""
        # The entry is worded for how the runs stand at the read that raises it.
        is_out_of_storage = runs is not None and runs.state is WorkspaceBackupRunState.OUT_OF_STORAGE
        self.note_health_read(
            agent_id=agent_id,
            health=backup_run_health(runs),
            notice_after_seconds=BACKUP_RUN_NOTICE_AFTER_SECONDS,
            title=BACKUP_RUN_OUT_OF_STORAGE_NOTICE_TITLE if is_out_of_storage else BACKUP_RUN_NOTICE_TITLE,
            body=BACKUP_RUN_OUT_OF_STORAGE_NOTICE_BODY if is_out_of_storage else BACKUP_RUN_NOTICE_BODY,
        )
