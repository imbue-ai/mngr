"""One notification for a workspace whose own backup setup has kept failing for about an hour.

A workspace sets up its own backups and tries a failed setup again by itself,
so most failures end without anyone doing anything. One that has lasted an
hour is unlikely to, and the user should hear of it with no window open. The
backend learns how a setup stands from the read of the backup state that its
mirror of the credentials makes of every workspace it can reach
(``backup_credentials_mirror``), and hands each read here.

A read of ``FAILED`` or ``AWAITING_STORAGE`` is one of a setup that is failing,
``INITIALIZING``, which a setup reads between its attempts, says nothing either
way, and ``NONE`` is backups turned off. ``backup_failure_watch`` says how those
reads are counted and what is kept of them.
"""

from typing import Final
from typing import assert_never

from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.backup_failure_watch import BackupFailureNotifier
from imbue.minds.desktop_client.backup_failure_watch import BackupHealth
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupSetupState
from imbue.mngr.primitives import AgentId

# Under the data directory: one file for each workspace whose setup is failing or was told of.
BACKUP_SETUP_WATCH_DIRNAME: Final[str] = "backup_setup_watch"
# How long a setup has to have been failing before the user is told.
BACKUP_SETUP_NOTICE_AFTER_SECONDS: Final[float] = 3600.0

BACKUP_SETUP_NOTICE_TITLE: Final[str] = "Backups are not running"
BACKUP_SETUP_NOTICE_BODY: Final[str] = (
    "Setting up this workspace's backups has been failing for an hour. "
    "Open its Backup page to see what failed and when it is tried again."
)


@pure
def backup_setup_health(state: WorkspaceBackupSetupState) -> BackupHealth:
    """What a read of ``state`` says of whether the setup keeps failing."""
    match state:
        case WorkspaceBackupSetupState.READY:
            return BackupHealth.HEALTHY
        case WorkspaceBackupSetupState.NONE:
            return BackupHealth.OFF
        case WorkspaceBackupSetupState.INITIALIZING:
            return BackupHealth.UNDECIDED
        case WorkspaceBackupSetupState.FAILED | WorkspaceBackupSetupState.AWAITING_STORAGE:
            return BackupHealth.FAILING
        case _ as unreachable:
            assert_never(unreachable)


class BackupSetupFailureNotifier(BackupFailureNotifier):
    """Raises the one entry for each workspace whose backup setup keeps failing, from the reads it is handed."""

    def note_setup_read(self, agent_id: AgentId, state: WorkspaceBackupSetupState) -> None:
        """Take one read of how a workspace's backup setup stands, and raise the entry when it is due."""
        self.note_health_read(
            agent_id=agent_id,
            health=backup_setup_health(state),
            notice_after_seconds=BACKUP_SETUP_NOTICE_AFTER_SECONDS,
            title=BACKUP_SETUP_NOTICE_TITLE,
            body=BACKUP_SETUP_NOTICE_BODY,
        )
