"""Supplying a new workspace's Imbue Cloud backup storage as the last step of the create that made it.

A workspace sets up its own backups from where it is told they go, and needs the storage for that: the
repository the connector issues, with its token. A repository has one token, so nobody asks the connector for a
workspace that holds working credentials. Whoever creates a workspace asks once, and for a create this app runs
that is this module, on every provider. The connector issues nothing for a workspace with no record, and a
workspace on any provider but Imbue Cloud has none until this app writes one, after ``mngr create`` has ended.
So the initial data of a create that sends the backups to Imbue Cloud names it with no storage, the workspace
boots saying it awaits storage, and this module supplies it once the record is written.

It asks only for a workspace that says it awaits Imbue Cloud storage, and frees room on a full plan as this app
does wherever it asks for a repository.

A workspace on a template from before the initial data ignores the document and is not asked what it awaits:
this app's older setup of its backups asks the connector for it instead, once.

Nothing here fails a create. A plan with nothing left to free, a store that is not reached, and a workspace
that does not take the storage each leave the workspace awaiting storage, which a window supplies later.
"""

from collections.abc import Callable
from enum import auto

from loguru import logger

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.minds.desktop_client.backup_provisioning import create_repository_evicting_on_quota
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudQuotaExceededCliError
from imbue.minds.desktop_client.workspace_routes import READ_BACKUPS
from imbue.minds.desktop_client.workspace_routes import WRITE_BACKUP_DESTINATION
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestination
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestinationRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupSetupState
from imbue.minds.desktop_client.workspace_routes import WorkspaceImbueCloudStorage
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteReach
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_service_route import FORWARD_REQUEST_TIMEOUT_SECONDS
from imbue.minds.errors import BackupProvisioningError
from imbue.mngr.primitives import AgentId


class BackupStorageSupplyOutcome(UpperCaseStrEnum):
    """What supplying a new workspace's backup storage came to."""

    # The workspace took the storage, and sets its backups up from there.
    SUPPLIED = auto()
    # The workspace does not await Imbue Cloud storage, so the connector was asked for nothing.
    NOT_AWAITED = auto()
    # The account's plan has no room for another repository, and nothing was left to free.
    NO_ROOM = auto()
    # The connector issued no repository for another reason, the backup store not being reached among them.
    NOT_ISSUED = auto()
    # The workspace could not be asked for its backup state, or did not take the storage.
    NOT_TAKEN = auto()


def supply_awaited_backup_storage(
    *,
    agent_id: AgentId,
    account_email: str,
    workspace_routes: WorkspaceRoutesClient,
    imbue_cloud_cli: ImbueCloudCli,
    # Frees room on a full plan by deleting the backup of the account's oldest destroyed workspace; None frees
    # nothing.
    quota_evictor: Callable[[], bool] | None,
) -> BackupStorageSupplyOutcome:
    """Ask the connector for the workspace's repository and hand it to the workspace, when the workspace awaits it.

    The three steps a window takes for a workspace that awaits storage, taken once: read the workspace's backup
    state, ask the connector (freeing room where the plan is full), and write the destination with what the
    connector answered. Never raises for a step that did not work out: the outcome says how far it got.
    """
    state_call = workspace_routes.call(agent_id, READ_BACKUPS, None, FORWARD_REQUEST_TIMEOUT_SECONDS)
    state = state_call.answer
    if state is None:
        logger.warning(
            "Could not read the backup state of new workspace {} ({}); it is left awaiting storage: {}",
            agent_id,
            state_call.reach,
            state_call.failure_detail or (state_call.refusal.detail if state_call.refusal is not None else ""),
        )
        return BackupStorageSupplyOutcome.NOT_TAKEN
    if (
        state.destination is not WorkspaceBackupDestination.IMBUE_CLOUD
        or state.setup.state is not WorkspaceBackupSetupState.AWAITING_STORAGE
    ):
        return BackupStorageSupplyOutcome.NOT_AWAITED

    try:
        credentials = create_repository_evicting_on_quota(imbue_cloud_cli, account_email, str(agent_id), quota_evictor)
    except ImbueCloudQuotaExceededCliError as e:
        logger.info("The plan of {} has no room for the backups of new workspace {}: {}", account_email, agent_id, e)
        return BackupStorageSupplyOutcome.NO_ROOM
    except (ImbueCloudCliError, BackupProvisioningError, OSError) as e:
        # An OSError is the evictor's: it could not remove what this computer kept of the backup it freed.
        logger.warning("Could not get backup storage for new workspace {}; it is left awaiting it: {}", agent_id, e)
        return BackupStorageSupplyOutcome.NOT_ISSUED

    written = workspace_routes.call(
        agent_id,
        WRITE_BACKUP_DESTINATION,
        WorkspaceBackupDestinationRequest(
            destination=WorkspaceBackupDestination.IMBUE_CLOUD,
            imbue_cloud_storage=WorkspaceImbueCloudStorage(
                repository_url=credentials.repository_url,
                rest_username=credentials.rest_username,
                rest_password=credentials.rest_password.get_secret_value(),
            ),
            own_storage=None,
        ),
        FORWARD_REQUEST_TIMEOUT_SECONDS,
    )
    if written.reach is not WorkspaceRouteReach.SERVED or written.answer is None:
        logger.warning(
            "New workspace {} did not take its backup storage ({}); it is left awaiting it: {}",
            agent_id,
            written.reach,
            written.failure_detail or (written.refusal.detail if written.refusal is not None else ""),
        )
        return BackupStorageSupplyOutcome.NOT_TAKEN
    return BackupStorageSupplyOutcome.SUPPLIED
