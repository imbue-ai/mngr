"""Shared workspace-metadata mutation (color + account association) for the desktop client.

Extracted from ``app.py`` so the agent-facing ``PATCH /api/v1/workspaces/<id>``
route (in ``api_v1.py``) can apply the same color-label write and account
associate/disassociate the browser settings page applies, without importing
``app.py`` (which would be an import cycle). The functions take resolved
dependencies and raise typed errors carrying the HTTP status the route surfaces
as JSON; mirrors the ``workspace_lifecycle`` / ``workspace_create`` extraction
pattern.
"""

import os
from pathlib import Path

from loguru import logger

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backend_resolver import WORKSPACE_COLOR_LABEL
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.mngr_command import run_mngr_to_completion
from imbue.minds.desktop_client.session_store import AccountSession
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.share_materials_injection import clear_share_materials_from_agent
from imbue.minds.desktop_client.sharing_handler import describe_connector_failure
from imbue.minds.desktop_client.workspace_color import normalize_workspace_color
from imbue.minds.desktop_client.workspace_color_writes import WorkspaceColorWrites
from imbue.minds.desktop_client.workspace_record_store import is_account_synced_provider
from imbue.minds.errors import MngrCommandError
from imbue.minds.errors import WorkspaceRecordTooNewError
from imbue.minds.errors import WorkspaceSyncError
from imbue.mngr.primitives import AgentId


class WorkspaceColorError(RuntimeError):
    """A color write failed; ``code`` is the JSON discriminant, ``status_code`` the HTTP status.

    The route maps this to ``{"error": <code>}`` with ``status_code``. Codes:
    ``invalid_hex`` (400), ``not_primary`` (404), ``stale_provider`` (409),
    ``record_too_new`` (409), ``host_unreachable`` (502).
    """

    def __init__(self, code: str, status_code: int) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


class WorkspaceAssociationError(RuntimeError):
    """An account associate/disassociate was rejected; carries the HTTP status to surface."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def _is_workspace_provider_errored(info: AgentDisplayInfo | None, errored_provider_names: set[str]) -> bool:
    """True when the agent's provider's most recent discovery poll errored (so the host is stale)."""
    return info is not None and info.provider_name is not None and info.provider_name in errored_provider_names


def _is_account_owned_provider_workspace(
    backend_resolver: BackendResolverInterface, connection_store: ConnectionStore | None, agent_id: AgentId
) -> bool:
    """Whether the workspace runs on an account-owned provider (the account instance or one of its connections).

    Such a workspace is bound to that account for life: the provider is offered
    only under the account, and its record is what every device's
    remove-connection gate counts.
    """
    info = backend_resolver.get_agent_display_info(agent_id)
    if info is None or info.provider_name is None:
        return False
    return is_account_synced_provider(str(info.provider_name), connection_store)


def set_workspace_color(
    agent_id: AgentId,
    raw_hex: str,
    backend_resolver: BackendResolverInterface,
    mngr_binary: str,
    mngr_host_dir: Path,
    concurrency_group: ConcurrencyGroup | None,
    color_writes: WorkspaceColorWrites,
    # Holds the workspace's record, which is the truth for its color; None for an app with no accounts.
    session_store: MultiAccountSessionStore | None,
) -> str:
    """Validate + write the per-workspace ``color`` label; return the normalized ``#rrggbb`` hex.

    Writes via ``mngr label`` (CLI merge semantics, so other labels are
    preserved). The resolver reports the new color from before the write
    starts, since the write can take many seconds, so every window repaints at
    once; a failed write of the latest pick takes it back. A pick that a newer
    one replaces before its turn to write is not written (see
    :class:`WorkspaceColorWrites`). Raises :class:`WorkspaceColorError` for
    every failure mode.

    A written pick is written to the workspace's record too, while the pick
    still holds the write slot, so the pass that makes labels follow their
    records never sees the label and the record disagree about it. A record
    a newer app wrote cannot be written, so the pick is refused for it.
    """
    normalized = normalize_workspace_color(raw_hex)
    if normalized is None:
        raise WorkspaceColorError("invalid_hex", 400)
    # Color writes only apply to primary workspace agents (the ``workspace`` +
    # ``is_primary`` label pair); the sibling system-services agent shares the
    # host but does not own workspace identity.
    if agent_id not in backend_resolver.list_known_workspace_ids():
        raise WorkspaceColorError("not_primary", 404)
    info = backend_resolver.get_agent_display_info(agent_id)
    errored_provider_names = {str(name) for name in backend_resolver.get_provider_errors()}
    if _is_workspace_provider_errored(info, errored_provider_names):
        raise WorkspaceColorError("stale_provider", 409)
    if concurrency_group is None:
        logger.warning("No concurrency group available; cannot write color label for {}", agent_id)
        raise WorkspaceColorError("host_unreachable", 502)
    if session_store is not None and session_store.is_record_written_by_a_newer_app(str(agent_id)):
        raise WorkspaceColorError("record_too_new", 409)

    env = dict(os.environ)
    env["MNGR_HOST_DIR"] = str(mngr_host_dir)
    argv = [
        mngr_binary,
        "label",
        build_agent_address(agent_id, backend_resolver),
        "-l",
        f"{WORKSPACE_COLOR_LABEL}={normalized}",
    ]
    pick = color_writes.register_pick(agent_id)
    backend_resolver.set_workspace_color_override(agent_id, normalized)
    with color_writes.turn_to_write(agent_id):
        if not color_writes.is_latest_pick(agent_id, pick):
            return normalized
        try:
            run_mngr_to_completion(concurrency_group, argv, env)
        except MngrCommandError as exc:
            # A newer pick owns the override by now; only the latest pick's failure takes it back.
            if color_writes.is_latest_pick(agent_id, pick):
                backend_resolver.clear_workspace_color_override(agent_id)
            logger.warning("mngr label failed for {}: {}", agent_id, exc)
            raise WorkspaceColorError("host_unreachable", 502) from exc
        if session_store is not None:
            try:
                session_store.set_color_in_record(str(agent_id), normalized)
            except WorkspaceRecordTooNewError as exc:
                raise WorkspaceColorError("record_too_new", 409) from exc

    if isinstance(backend_resolver, MngrCliBackendResolver):
        backend_resolver.set_workspace_color_locally(agent_id, normalized)
    return normalized


def associate_workspace_account(
    agent_id: AgentId,
    account_id: str,
    backend_resolver: BackendResolverInterface,
    session_store: MultiAccountSessionStore | None,
    connection_store: ConnectionStore | None,
) -> AccountSession:
    """Bind ``agent_id`` to a signed-in account by creating its workspace record; wake the chrome SSE.

    ``account_id`` may be either the account's user id *or* its email -- it is
    resolved against the currently signed-in accounts, and the canonical
    :class:`AccountSession` (carrying the resolved ``user_id`` + ``email``) is
    returned so the caller can echo what was actually bound.

    Raises :class:`WorkspaceAssociationError`: 403 for a workspace on an
    account-owned provider (permanently bound to that account), 409 when no session store is
    configured, 404 when no signed-in account matches the given id/email, or
    502 when the record push fails (association requires connectivity -- the
    record is the association, and it lives on the connector).
    """
    if _is_account_owned_provider_workspace(backend_resolver, connection_store, agent_id):
        raise WorkspaceAssociationError(
            "Cannot change the account link of a machine on an account-owned provider", 403
        )
    if session_store is None:
        raise WorkspaceAssociationError("Session store is not configured", 409)
    matched = next(
        (account for account in session_store.list_accounts() if account_id in (account.user_id, account.email)),
        None,
    )
    if matched is None:
        raise WorkspaceAssociationError(
            f"No signed-in account matches {account_id!r}; pass the id or email of a signed-in account.",
            404,
        )
    try:
        session_store.associate_workspace(matched.user_id, str(agent_id), backend_resolver)
    except WorkspaceSyncError as exc:
        raise WorkspaceAssociationError(
            f"Could not link this workspace to the account: {describe_connector_failure(exc)}", 502
        ) from exc
    # Wake the chrome SSE so the tile picks up its new 'account' field
    # immediately rather than at the next discovery heartbeat.
    if isinstance(backend_resolver, MngrCliBackendResolver):
        backend_resolver.notify_change()
    return matched


def disassociate_workspace_account(
    agent_id: AgentId,
    backend_resolver: BackendResolverInterface,
    session_store: MultiAccountSessionStore | None,
    connection_store: ConnectionStore | None,
    imbue_cloud_cli: ImbueCloudCli | None,
) -> None:
    """Unbind ``agent_id`` from its account and tear down its share (if any).

    A no-op if no session store is configured or the workspace has no associated
    account. Raises :class:`WorkspaceAssociationError`: 403 for a workspace on
    an account-owned provider, 502 when the record removal fails (disassociation
    requires connectivity).
    """
    if _is_account_owned_provider_workspace(backend_resolver, connection_store, agent_id):
        raise WorkspaceAssociationError("Cannot unlink a machine on an account-owned provider", 403)
    if session_store is None:
        return
    account = session_store.get_account_for_workspace(str(agent_id))
    if account is None:
        return
    # Tear down the machine share for this workspace (if any): without an
    # associated account there is nobody to make authenticated connector calls
    # for it, and nobody answerable for its grants, so neither may outlive the
    # association. The relay token dies with the connector-side delete;
    # clearing the in-workspace materials also stops its share stack.
    if imbue_cloud_cli is not None:
        display_info = backend_resolver.get_agent_display_info(agent_id)
        host_id = str(display_info.host_id) if display_info is not None else ""
        if not host_id.startswith("host-") and session_store.record_store is not None:
            # Discovery misses a stopped workspace; its workspace record still
            # carries the host coordinate, so the share can be revoked anyway.
            found = session_store.record_store.find_active_record(str(agent_id))
            if found is not None and found[1].host_id.startswith("host-"):
                host_id = found[1].host_id
        if host_id.startswith("host-"):
            # Cleared whether or not the workspace is published: unpublishing
            # keeps the grants document, and an unpublished workspace would
            # otherwise carry the previous owner's grantees through an unlink
            # into whoever links it next.
            clear_share_materials_from_agent(
                build_agent_address(agent_id, backend_resolver), imbue_cloud_cli.mngr_caller
            )
            try:
                share = imbue_cloud_cli.get_share_status(account=str(account.email), host_id=host_id)
                if share is not None and share.state == "active":
                    imbue_cloud_cli.delete_share(account=str(account.email), host_id=host_id)
            except ImbueCloudCliError as exc:
                logger.warning("Failed to delete the machine share during disassociation: {}", exc)
    try:
        session_store.disassociate_workspace(str(account.user_id), str(agent_id))
    except WorkspaceSyncError as exc:
        raise WorkspaceAssociationError(
            f"Could not unlink this workspace from the account: {describe_connector_failure(exc)}", 502
        ) from exc
    if isinstance(backend_resolver, MngrCliBackendResolver):
        backend_resolver.notify_change()
