"""The mirror of a workspace's backup credentials: this device's copy of them, and its record's.

A workspace that sets up its own backups makes its repository's password
itself, so the workspace holds the credentials that are right, and they flow
from it to the record and never the other way. An owner's client keeps the
record current: the read of the workspace's backup state answers a digest of
the credentials it uses, the client takes the same digest of what the record
holds, and where the two differ it reads the credentials and tells the record.

On the desktop this runs in the backend's record sync, with no window open,
because this device keeps a copy of its own (``backup_env_store``): restic
runs on this computer with the whole credentials, to list snapshots, restore,
export and trim. That copy is a cache of the same thing, written here from
what the workspace answers.

For each workspace this device can reach whose status names ``backups.read``:

- The digests of the workspace, of this device's copy and of the record agree:
  no credentials are read and nothing is written.
- The workspace uses credentials this device's copy differs from: they are
  read, and the copy is replaced (one for another repository is kept as an
  archive, since it holds that repository's only password here).
- The record differs from them, or the copy was just replaced: the record
  store is told the workspace now uses the credentials this device holds
  (``SET_BACKUP_CREDENTIALS``).
- The workspace uses none: the copy here is archived, and so are the record's
  (``ARCHIVE_BACKUP_CREDENTIALS``). Under a record a newer app wrote, which
  takes no change from this app, the copy here is left: it follows the record.

A workspace that is stopped, cannot be reached, is too new for this build, or
is on a template from before the routes answers nothing, and nothing changes.
For such a workspace the copy follows the record instead (the record store's
own importer).

A workspace under no account has no record, and the record of an account with
no master password has no encrypted part, so the mirror of either is this
device's copy alone. The record store answers no digest to compare for those
(nor for a locked account), and keeps an action it was told of for a locked
account until it is unlocked.

Each read of a workspace's backup state is also handed on
(``on_backup_state_read_callbacks``), which is how the backend learns, with
no window open, of a backup setup that keeps failing (``backup_setup_notice``)
and of backups that do (``backup_run_notice``).
"""

from collections.abc import Callable

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field

from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backup_env_store import archive_canonical_env_after_earlier_archives
from imbue.minds.desktop_client.backup_env_store import env_content_sha256
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.backup_env_store import replace_canonical_env
from imbue.minds.desktop_client.backup_verification import is_workspace_online
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.workspace_routes import READ_BACKUPS
from imbue.minds.desktop_client.workspace_routes import READ_BACKUP_CREDENTIALS
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupState
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteReach
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_service_route import FORWARD_REQUEST_TIMEOUT_SECONDS
from imbue.minds.errors import BackupProvisioningError
from imbue.minds.errors import WorkspaceSyncError
from imbue.mngr.primitives import AgentId


class BackupCredentialsMirror(MutableModel):
    """Keeps this device's copy of each reachable workspace's backup credentials, and its record, current."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    paths: InstallationPaths = Field(frozen=True, description="Where this device keeps its copy of the credentials")
    session_store: MultiAccountSessionStore = Field(
        frozen=True, description="Reaches the record of a workspace under a signed-in account"
    )
    workspace_routes: WorkspaceRoutesClient = Field(frozen=True, description="Calls a workspace's own routes")
    resolver: BackendResolverInterface = Field(frozen=True, description="Names the workspaces this device knows")
    on_backup_state_read_callbacks: tuple[Callable[[AgentId, WorkspaceBackupState], None], ...] = Field(
        default=(),
        description=(
            "Each is handed every backup state a workspace answered, so what watches a workspace's own backup "
            "setup and its backup runs needs no read of its own"
        ),
    )

    def mirror_all(self) -> None:
        """Mirror every workspace this device knows that is running. A workspace that fails is logged and left."""
        for agent_id in self.resolver.list_known_workspace_ids():
            if not is_workspace_online(self.resolver, agent_id):
                continue
            try:
                self.mirror_workspace(agent_id)
            except (BackupProvisioningError, WorkspaceSyncError, ImbueCloudCliError) as e:
                logger.warning("Could not mirror the backup credentials of {}: {}", agent_id, e)

    def mirror_workspace(self, agent_id: AgentId) -> None:
        """Bring this device's copy and the record in line with the credentials one workspace says it uses."""
        state_call = self.workspace_routes.call(agent_id, READ_BACKUPS, None, FORWARD_REQUEST_TIMEOUT_SECONDS)
        state = state_call.answer
        if state_call.reach is not WorkspaceRouteReach.SERVED or state is None:
            return
        for on_backup_state_read in self.on_backup_state_read_callbacks:
            on_backup_state_read(agent_id, state)

        held_env = read_canonical_env(self.paths, agent_id)
        record_digest = self.session_store.backup_credentials_digest_in_record(str(agent_id))
        if state.credentials_digest == "":
            self._follow_backups_turned_off(agent_id, held_env, record_digest)
            return

        held_digest = env_content_sha256(held_env) if held_env is not None else ""
        if held_digest != state.credentials_digest:
            env_text = self._read_credentials(agent_id)
            if env_text is None:
                return
            replace_canonical_env(self.paths, agent_id, env_text)
            logger.info("Took the backup credentials of {} from the workspace", agent_id)
            self.session_store.set_backup_credentials_in_record(str(agent_id))
        elif record_digest is not None and record_digest != held_digest:
            self.session_store.set_backup_credentials_in_record(str(agent_id))
        else:
            pass

    def _read_credentials(self, agent_id: AgentId) -> str | None:
        """The text of the ``restic.env`` the workspace uses; None when it did not answer one this pass can use."""
        call = self.workspace_routes.call(agent_id, READ_BACKUP_CREDENTIALS, None, FORWARD_REQUEST_TIMEOUT_SECONDS)
        credentials = call.answer
        if call.reach is not WorkspaceRouteReach.SERVED or credentials is None:
            detail = call.refusal.detail if call.refusal is not None else call.failure_detail
            logger.warning("The backup credentials of {} could not be read ({}): {}", agent_id, call.reach, detail)
            return None
        # The workspace turned its backups off between the two reads: the next pass follows that.
        if credentials.env_text == "":
            return None
        if env_content_sha256(credentials.env_text) != credentials.digest:
            logger.warning("The backup credentials {} answered do not match the digest it gave for them", agent_id)
            return None
        return credentials.env_text

    def _follow_backups_turned_off(self, agent_id: AgentId, held_env: str | None, record_digest: str | None) -> None:
        """Archive this device's copy and the record's credentials for a workspace that uses none.

        A record a newer app wrote takes no such change from this app, and writes the credentials it names
        back to a device that holds none. This device's copy is then left where it is.
        """
        if held_env is not None and self.session_store.is_backup_credentials_change_refused_by_record(str(agent_id)):
            return
        if held_env is not None:
            archive_canonical_env_after_earlier_archives(self.paths, agent_id)
            logger.info("Archived the backup credentials of {}: the workspace uses none", agent_id)
        if held_env is not None or record_digest not in (None, ""):
            self.session_store.archive_backup_credentials_in_record(str(agent_id))
