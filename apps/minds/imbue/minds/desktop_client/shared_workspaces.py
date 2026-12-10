"""What this device does about the shares an account holds, for the workspaces it runs.

A share lives at the connector and counts against ``max_shared_workspaces``
until it is retired, which the workspace's destroy normally does. The
shared-workspaces page lists an account's shares, and removes one, at the
connector itself (``frontend/src/platform/connector/shares.ts``). What stays
here is what needs the workspace's machine: saying which of an account's
workspaces this device runs, stopping the share of one of those (its share
materials are cleared before the share is deleted), and clearing the materials
of a share that another device or the connector retired while this device
still hosted its workspace.
"""

from collections.abc import Mapping
from collections.abc import Sequence
from typing import Final

from loguru import logger

from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.forward_identity import ForwardIdentityPublisher
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.share_materials_injection import ShareStateReader
from imbue.minds.desktop_client.share_materials_injection import clear_share_publication_from_agent
from imbue.minds.desktop_client.sharing_handler import LISTED_SHARE_STATES
from imbue.minds.desktop_client.sharing_handler import describe_connector_failure
from imbue.minds.desktop_client.sharing_handler import unpublish_workspace
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_routes import is_workspace_too_new
from imbue.mngr.primitives import AgentId

SHARED_WORKSPACES_PAGE_PATH: Final[str] = "/workspaces/shared"


def hosted_host_ids_by_agent_id(backend_resolver: BackendResolverInterface) -> dict[str, str]:
    """The workspaces this device currently discovers on a ``host-`` coordinate, each with its host id."""
    hosted: dict[str, str] = {}
    for agent_id in backend_resolver.list_active_workspace_ids():
        display_info = backend_resolver.get_agent_display_info(agent_id)
        if display_info is not None and str(display_info.host_id).startswith("host-"):
            hosted[str(agent_id)] = str(display_info.host_id)
    return hosted


def hosted_workspace_ids_of_account(
    account_email: str, session_store: MultiAccountSessionStore, backend_resolver: BackendResolverInterface
) -> list[str]:
    """The workspaces this device runs for the account ``account_email``: the ones whose share it can stop."""
    hosted_ids: list[str] = []
    for agent_id in hosted_host_ids_by_agent_id(backend_resolver):
        owner = session_store.get_account_for_workspace(agent_id)
        if owner is not None and str(owner.email) == account_email:
            hosted_ids.append(agent_id)
    return hosted_ids


def stop_sharing_hosted_workspace(
    account_email: str,
    host_id: str,
    cli: ImbueCloudCli,
    session_store: MultiAccountSessionStore,
    backend_resolver: BackendResolverInterface,
    forward_identity: ForwardIdentityPublisher | None,
    machine_operator: MachineOperator | None,
    workspace_routes: WorkspaceRoutesClient | None,
    share_state_reader: ShareStateReader,
) -> bool:
    """Unpublish the workspace this device runs on ``host_id`` for the account; False when it runs none there.

    Only a hosted workspace this account owns is unpublished: an unpublish
    acts for the workspace's own account, so for any other hosted workspace it
    would leave this account's share holding the slot. Such a share, like one
    of a workspace that is elsewhere or gone, is the caller's to remove at the
    connector.

    Raises :class:`SharingError` when the connector refuses or cannot be
    reached. Idempotent: a workspace already unpublished is a success.
    """
    if not _is_hosted_here_by_account(host_id, account_email, session_store, backend_resolver):
        return False
    unpublish_workspace(
        host_id,
        backend_resolver,
        cli,
        session_store,
        forward_identity,
        machine_operator,
        workspace_routes,
        share_state_reader,
    )
    return True


def _is_hosted_here_by_account(
    host_id: str,
    account_email: str,
    session_store: MultiAccountSessionStore,
    backend_resolver: BackendResolverInterface,
) -> bool:
    """Whether this device runs the workspace on ``host_id`` and it belongs to the account ``account_email``."""
    for agent_id, hosted_host_id in hosted_host_ids_by_agent_id(backend_resolver).items():
        if hosted_host_id == host_id:
            owner = session_store.get_account_for_workspace(agent_id)
            return owner is not None and str(owner.email) == account_email
    return False


def clear_materials_of_shares_retired_elsewhere(
    no_longer_shared_by_user_id: Mapping[str, Sequence[str]],
    cli: ImbueCloudCli,
    session_store: MultiAccountSessionStore,
    backend_resolver: BackendResolverInterface,
    workspace_routes: WorkspaceRoutesClient | None = None,
) -> list[str]:
    """Take the share materials out of the workspaces this device hosts whose share was retired elsewhere.

    A share removed from another device, or retired by the connector, leaves
    the hosting workspace with a ``share.env`` whose relay token is dead: its
    gateway would retry the tunnel forever and the relay would refuse every
    attempt. The input is what one sync pass found no longer shared since the
    pass before it, so only a retirement that lands while the app runs reaches
    here (the comparison starts from an empty set at launch). The connector
    is asked before anything is removed, so a sync pass that listed the
    shares before a publish here landed cannot strip a share that does exist.
    Returns the agent ids whose materials were cleared. Never raises: this
    runs inside the sync pass.
    """
    hosted = hosted_host_ids_by_agent_id(backend_resolver)
    cleared: list[str] = []
    for user_id, agent_ids in no_longer_shared_by_user_id.items():
        account_email = session_store.get_account_email(user_id)
        if account_email is None:
            continue
        for agent_id in agent_ids:
            if agent_id not in hosted:
                continue
            if _clear_if_connector_confirms_unshared(
                agent_id, hosted[agent_id], account_email, cli, backend_resolver, workspace_routes
            ):
                cleared.append(agent_id)
    return cleared


def _clear_if_connector_confirms_unshared(
    agent_id: str,
    host_id: str,
    account_email: str,
    cli: ImbueCloudCli,
    backend_resolver: BackendResolverInterface,
    workspace_routes: WorkspaceRoutesClient | None,
) -> bool:
    try:
        parsed_agent_id = AgentId(agent_id)
    except InvalidRandomIdError:
        logger.warning(
            "Leaving the share materials of {} in place: not a workspace id this device can address", agent_id
        )
        return False
    try:
        share = cli.get_share_status(account=account_email, host_id=host_id)
    except ImbueCloudCliError as exc:
        logger.warning("Leaving the share materials of {} in place: {}", agent_id, describe_connector_failure(exc))
        return False
    if share is not None and share.state in LISTED_SHARE_STATES:
        return False
    if is_workspace_too_new(workspace_routes, parsed_agent_id):
        logger.debug("Leaving the share materials of {} in place: {}", agent_id, NEWER_WORKSPACE_SENTENCE)
        return False
    if not clear_share_publication_from_agent(build_agent_address(parsed_agent_id, backend_resolver), cli.mngr_caller):
        return False
    logger.info("Cleared the share materials of {}: its share was retired elsewhere", agent_id)
    return True
