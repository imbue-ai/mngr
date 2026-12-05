"""/ui/api routes owned by tranche T3 (workspace options/settings).

One read endpoint serves everything a workspace's General, Sharing, Backup and
Updates pages in Settings render: ``GET /ui/api/workspaces/<agent_id>/options``.
Facts that cost a round trip of their own have their own read routes.

Writes deliberately have no /ui twin here: rename, color, account
association, timezone, destroy, and the machine-sharing document all ride the existing
cookie-authed ``/api/v1`` routes, which already carry the concurrency story
those records support (sharing writes are whole-document replaces serialized
client-side; name/color/account are pass-throughs to mngr labels guarded by
mngr's own host/agent locks, so there is no version owned by Imbue Studio to If-Match;
the timezone is set live in the running workspace, whose program replaces each file
atomically and lets the last set win).

The small context helpers here are the successors of ``app.py``'s private
``_build_workspace_context`` family, deleted with the legacy pages. The
share-target splitting and label resolution live in ``share_targets.py``,
shared with the sharing routes so every surface builds share links from one
label map.
"""

import json
import re
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from typing import Final

from flask import Blueprint
from flask import Response
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.public_email_domains import PUBLIC_EMAIL_DOMAINS
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.primitives import IMBUE_CLOUD_PROVIDER_NAME_PREFIX
from imbue.minds.desktop_client.connections.primitives import imbue_cloud_provider_name_for_user
from imbue.minds.desktop_client.host_timezone import read_host_timezone
from imbue.minds.desktop_client.imbue_cloud_cli import IMBUE_CLOUD_AUTH_ERROR_CLASS
from imbue.minds.desktop_client.imbue_cloud_cli import IMBUE_CLOUD_SESSION_EXPIRED_ERROR_CLASS
from imbue.minds.desktop_client.machine_size import is_machine_disk_resizable_provider
from imbue.minds.desktop_client.machine_size import is_machine_resizable_provider
from imbue.minds.desktop_client.responses import make_response
from imbue.minds.desktop_client.session_store import AccountSession
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.share_grant_validation import grantable_email_domain
from imbue.minds.desktop_client.share_targets import resolve_share_target_display_names
from imbue.minds.desktop_client.share_targets import resolve_share_target_labels
from imbue.minds.desktop_client.share_targets import resolve_share_targets
from imbue.minds.desktop_client.sharing_handler import PublicationUnknownReason
from imbue.minds.desktop_client.sharing_handler import SharingFailureReason
from imbue.minds.desktop_client.sharing_handler import sharing_owner_absence_of
from imbue.minds.desktop_client.sharing_handler import sharing_owner_failure_reason
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_api_lifecycle import build_ssh_command
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.desktop_client.workspace_color import DEFAULT_WORKSPACE_COLOR
from imbue.minds.desktop_client.workspace_color import WORKSPACE_PALETTE
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationKind
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationRegistryInterface
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationStatus
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_ACTIVE
from imbue.minds.desktop_client.workspace_record_store import is_account_synced_provider
from imbue.minds.desktop_client.workspace_timezone import TimezoneChoice
from imbue.minds.desktop_client.workspace_timezone import WorkspaceTimezoneFacts
from imbue.minds.desktop_client.workspace_timezone import describe_timezone
from imbue.minds.desktop_client.workspace_timezone import is_workspace_timezone_different_from_computer
from imbue.minds.desktop_client.workspace_timezone import list_timezone_choices
from imbue.minds.desktop_client.workspace_timezone import read_workspace_timezone
from imbue.minds.desktop_client.workspace_timezone import zone_to_select
from imbue.minds.desktop_client.workspace_update_state import is_workspace_readable
from imbue.minds.utils.mngr_caller import get_default_mngr_caller
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId

# App icons are SVG markup authored inside the workspace -- untrusted content
# headed for the trusted shell's DOM. This is the server-side backstop
# (mirroring the workspace registry's own ``_accepted_icon`` in
# default-workspace-template's agent_manager.py); the frontend additionally
# DOMPurify-sanitizes before inlining.
_MAX_ICON_LENGTH: Final[int] = 16384
_FORBIDDEN_ICON_SUBSTRINGS: Final[tuple[str, ...]] = ("<script", "<style", "<foreignobject", "javascript:", "<!", "<?")
# An ``on*=`` attribute anywhere in a tag, e.g. ``<svg onload="...">``.
_ICON_EVENT_HANDLER_PATTERN: Final[re.Pattern[str]] = re.compile(r"<[^>]*\son[a-z]+\s*=", re.IGNORECASE)


@pure
def accepted_service_icon(raw_icon: str) -> str:
    """Return ``raw_icon`` when it is safe to serve as an app icon, else ''."""
    icon = raw_icon.strip()
    if not icon or len(icon) > _MAX_ICON_LENGTH:
        return ""
    if not icon.startswith("<svg") or not icon.endswith(">"):
        return ""
    lowered = icon.lower()
    if any(forbidden in lowered for forbidden in _FORBIDDEN_ICON_SUBSTRINGS):
        return ""
    if _ICON_EVENT_HANDLER_PATTERN.search(icon) is not None:
        return ""
    return icon


class WorkspaceOptionsAccount(FrozenModel):
    """One signed-in account as the options surfaces show it."""

    user_id: str = Field(description="SuperTokens user id")
    email: str = Field(description="Account email address")
    display_name: str | None = Field(default=None, description="Display name from the OAuth provider")


class WorkspaceOptionsData(FrozenModel):
    """Everything a workspace's pages in Settings (bar Permissions) render for one workspace."""

    agent_id: str = Field(description="The workspace's stable identity")
    host_id: str = Field(description="The machine's host-<hex> coordinate (keys the sharing API); '' when unknown")
    name: str = Field(description="Display name, falling back to the agent id")
    workspace_name: str | None = Field(
        default=None,
        description=(
            "The name its owner gave the workspace, which an invitation and a grantee's listing name it by; "
            "None when it has none (never the agent's own name, which says nothing to a grantee)"
        ),
    )
    color: str = Field(description="Stored color hex, or the default for label-less workspaces")
    palette: dict[str, str] = Field(description="Pickable palette swatches, name -> hex")
    is_stale: bool = Field(description="Whether the owning provider's last discovery poll errored")
    is_provider_signed_out: bool = Field(
        description="Whether that error is an expired Imbue Cloud sign-in, which signing in again fixes"
    )
    is_account_owned_provider: bool = Field(
        description="Whether the workspace runs on an account-owned provider (the account's imbue_cloud instance or "
        "one of its connections), which fixes the account link"
    )
    leased_owner_email: str = Field(
        default="",
        description="The account an account-owned provider's workspace belongs to, '' when not account-owned or not known",
    )
    has_account: bool = Field(description="Whether the workspace is associated with an account")
    account_email: str = Field(description="The associated account's email, '' when unassociated")
    account_display_name: str | None = Field(
        default=None, description="The associated account's display name; None when unassociated or unset"
    )
    account_profile_picture_url: str | None = Field(
        default=None, description="Public URL of the associated account's profile picture; None when none"
    )
    current_account: WorkspaceOptionsAccount | None = Field(default=None, description="The associated account, if any")
    sharing_owner_absence: PublicationUnknownReason | None = Field(
        default=None,
        description=(
            "With no associated account to ask Imbue Cloud as, why that leaves the workspace's sharing unknown "
            "(its owner is signed out, or the accounts could not be read); None when there is such an account, "
            "and when its absence leaves the workspace plainly unshared"
        ),
    )
    sharing_owner_failure: SharingFailureReason | None = Field(
        default=None,
        description=(
            "With no associated account to share the workspace as, why there is none (nobody is signed in, "
            "its owner is signed out, it is linked to no account, the accounts could not be read, or this "
            "build keeps no accounts); None when there is such an account"
        ),
    )
    accounts: tuple[WorkspaceOptionsAccount, ...] = Field(description="Every signed-in account (Associate prompt)")
    app_services: tuple[str, ...] = Field(description="Per-app share targets: the apps the workspace offers up front")
    system_services: tuple[str, ...] = Field(
        default=(),
        description="Per-app share targets the workspace calls system apps, listed under the Share tab's System group",
    )
    service_labels: dict[str, str] = Field(description="Public origin label per share target (absent = no label yet)")
    service_icons: dict[str, str] = Field(
        default_factory=dict,
        description="Registered SVG icon markup per app share target (absent = none registered)",
    )
    service_display_names: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "What users read for each per-app share target (absent = the service registered no display "
            "name, or the workspace predates the field; show its service name instead). The whole-machine "
            "target is deliberately absent: it is named for what it grants."
        ),
    )
    whole_service: str = Field(description="The share target name that grants the whole machine")
    public_email_domains: tuple[str, ...] = Field(
        description=(
            "The mail providers a domain grant may never name, sorted, so the share panel can "
            "refuse such an entry before it becomes a row"
        )
    )
    grantable_email_domain: str = Field(
        default="",
        description=(
            "The one domain the window's account may grant as a whole (its own address's, per "
            "specs/shared-with-me S6); empty without an account, when no domain can be granted"
        ),
    )
    ssh_command: str = Field(description="Copy-pasteable SSH command for the machine's host, '' when unknown")


class WorkspaceTimezoneData(FrozenModel):
    """A workspace's timezone beside this computer's, for the settings page and the titlebar's offer.

    ``is_available`` is False when the workspace could not be read (it is stopped, or offline);
    the workspace facts are then empty, and this computer's zone is still answered.
    """

    is_available: bool = Field(description="Whether the workspace's timezone could be read")
    timezone: str = Field(description="The zone the workspace runs on; '' when unknown")
    is_chosen_by_user: bool = Field(
        description="Whether the user chose the workspace's zone; when not, it was inherited from a computer"
    )
    computer_timezone: str = Field(description="This computer's zone; '' when it cannot be determined")
    is_different_from_computer: bool = Field(
        description="Whether the workspace's clock reads differently from this computer's (False when either is unknown)"
    )
    is_switch_offered: bool = Field(
        description=(
            "Whether the app offers to switch the workspace to this computer's zone: the clocks differ and "
            "the user has not chosen the workspace's zone"
        )
    )
    timezone_name: str = Field(description="What a person calls the workspace's zone; '' when unknown")
    computer_timezone_name: str = Field(description="What a person calls this computer's zone; '' when unknown")
    timezone_choices: tuple[TimezoneChoice, ...] = Field(description="The zones the settings page offers")
    selected_timezone_choice: str = Field(
        description="The choice that keeps the workspace's clock, which the list shows selected; '' when unknown"
    )


class ConnectorMachineReference(FrozenModel):
    """Where the size of an Imbue Cloud machine is read: at the connector, as the account the workspace is under."""

    account_id: str = Field(description="User id of the signed-in account to ask the connector as")
    host_id: str = Field(description="The machine's mngr host id, which the connector lists it under")


class WorkspaceMachineSizeData(FrozenModel):
    """The machine-size facts the settings page renders for a workspace whose provider this app asks.

    ``is_available`` is False when the size cannot be shown; every size fact
    is then absent/None, only ``is_restart_in_progress`` is still answered,
    and ``is_read_failed`` tells a size this app failed to read from one the
    provider does not report, so the page says which rather than rendering an
    error.

    An Imbue Cloud machine's size is not this app's to answer: the connector
    holds it, with the sizes the machine may be given, and the page reads both
    from the connector itself. ``connector_machine`` then says whom to ask as
    and for which machine, beside an unavailable size.
    """

    is_available: bool = Field(description="Whether machine-size facts could be read for this workspace")
    is_read_failed: bool = Field(
        default=False,
        description=(
            "Whether an unavailable size is one that could not be read (an Imbue Cloud machine with no "
            "signed-in account to ask the connector as) rather than one the provider does not report"
        ),
    )
    connector_machine: ConnectorMachineReference | None = Field(
        default=None,
        description="For an Imbue Cloud machine, where its size is read in place of this answer; None otherwise",
    )
    cpu_count: int | None = Field(default=None, description="CPUs the machine has; None when unknown or not shown")
    memory_gb: float | None = Field(default=None, description="Memory in GB; None when unknown")
    disk_gb: float | None = Field(default=None, description="Data-disk size in GB; None when unknown or uncapped")
    is_resizable: bool = Field(default=False, description="Whether the settings page can change the machine's size")
    is_disk_resizable: bool = Field(default=False, description="Whether the data disk can be grown from the page")
    is_restart_in_progress: bool = Field(
        default=False,
        description=(
            "Whether this app is restarting the workspace's host right now (a host recovery is running), "
            "during which the page offers no second restart"
        ),
    )


def _recorded_workspace_name(session_store: MultiAccountSessionStore | None, agent_id: str) -> str:
    """The record-kept display name for a workspace discovery does not know (prefer active records)."""
    record_store = session_store.record_store if session_store else None
    if record_store is None:
        return agent_id
    fallback_name = ""
    for records in record_store.list_all_records().values():
        for record in records:
            if record.agent_id != agent_id or not record.display_name:
                continue
            if record.state == RECORD_STATE_ACTIVE:
                return record.display_name
            fallback_name = record.display_name
    return fallback_name or agent_id


def _workspace_host_coordinate_for_options(
    backend_resolver: BackendResolverInterface,
    session_store: MultiAccountSessionStore | None,
    agent_id: str,
) -> str:
    """The machine's host-<hex> coordinate, or '' when it cannot be determined."""
    info = backend_resolver.get_agent_display_info(AgentId(agent_id))
    if info is not None and str(info.host_id).startswith("host-"):
        return str(info.host_id)
    record_store = session_store.record_store if session_store else None
    if record_store is not None:
        found = record_store.find_active_record(agent_id)
        if found is not None and found[1].host_id.startswith("host-"):
            return found[1].host_id
    return ""


def _account_entry(account: AccountSession) -> WorkspaceOptionsAccount:
    return WorkspaceOptionsAccount(
        user_id=str(account.user_id),
        email=account.email,
        display_name=account.display_name,
    )


def _json_error_response(status_code: int, message: str) -> Response:
    return make_response(
        content=json.dumps({"error": message}), status_code=status_code, media_type="application/json"
    )


def _leased_owner_email(
    current_account: AccountSession | None,
    provider_name: str | None,
    accounts: Sequence[AccountSession],
    connection_store: ConnectionStore | None,
) -> str:
    """The email of the account a workspace on an account-owned provider belongs to: its linked account, else the
    signed-in account whose Imbue Cloud instance or connection hosts it. '' when none names one."""
    if current_account is not None:
        return str(current_account.email)
    if provider_name is None:
        return ""
    found = (
        connection_store.find_active_connection_by_instance_name(provider_name)
        if connection_store is not None
        else None
    )
    owner_user_id = found[0] if found is not None else None
    for account in accounts:
        if imbue_cloud_provider_name_for_user(str(account.user_id)) == provider_name:
            return str(account.email)
        if owner_user_id is not None and str(account.user_id) == owner_user_id:
            return str(account.email)
    return ""


def _handle_workspace_options_data(agent_id: str) -> Response:
    if not is_ui_request_authenticated():
        return _json_error_response(401, "Not authenticated")
    try:
        parsed_agent_id = AgentId(agent_id)
    except InvalidRandomIdError:
        return _json_error_response(404, "Unknown workspace")

    backend_resolver = get_state().backend_resolver
    session_store = get_state().session_store
    current_account = session_store.get_account_for_workspace(agent_id) if session_store else None
    accounts = session_store.list_accounts() if session_store else []

    info = backend_resolver.get_agent_display_info(parsed_agent_id)
    workspace_name = backend_resolver.get_workspace_name(parsed_agent_id) or None
    name = workspace_name or ""
    if not name and info is not None:
        name = info.agent_name
    if not name:
        name = _recorded_workspace_name(session_store, agent_id)

    error_by_provider_name = {
        str(provider): error for provider, error in backend_resolver.get_provider_errors().items()
    }
    provider_error = (
        error_by_provider_name.get(info.provider_name) if info is not None and info.provider_name is not None else None
    )
    is_account_owned_provider = info is not None and is_account_synced_provider(
        str(info.provider_name or ""), get_state().connection_store
    )
    stored_color = backend_resolver.get_workspace_color(parsed_agent_id)

    icons = {
        str(service): icon for service, icon in backend_resolver.list_service_icons_for_agent(parsed_agent_id).items()
    }
    share_targets = resolve_share_targets(backend_resolver, parsed_agent_id)
    sharing_owner_failure = sharing_owner_failure_reason(session_store, parsed_agent_id)
    service_icons = {
        service: accepted
        for service in share_targets.per_app_services
        if (accepted := accepted_service_icon(icons.get(service, "")))
    }

    data = WorkspaceOptionsData(
        agent_id=agent_id,
        host_id=_workspace_host_coordinate_for_options(backend_resolver, session_store, agent_id),
        name=name,
        workspace_name=workspace_name,
        color=stored_color if stored_color is not None else DEFAULT_WORKSPACE_COLOR,
        palette=dict(WORKSPACE_PALETTE),
        is_stale=provider_error is not None,
        is_provider_signed_out=provider_error is not None
        and provider_error.type_name in (IMBUE_CLOUD_SESSION_EXPIRED_ERROR_CLASS, IMBUE_CLOUD_AUTH_ERROR_CLASS),
        is_account_owned_provider=is_account_owned_provider,
        leased_owner_email=_leased_owner_email(
            current_account, info.provider_name, accounts, get_state().connection_store
        )
        if is_account_owned_provider and info is not None
        else "",
        has_account=current_account is not None,
        account_email=current_account.email if current_account else "",
        account_display_name=current_account.display_name if current_account else None,
        account_profile_picture_url=current_account.profile_picture_url if current_account else None,
        current_account=_account_entry(current_account) if current_account else None,
        sharing_owner_absence=sharing_owner_absence_of(sharing_owner_failure),
        sharing_owner_failure=sharing_owner_failure,
        accounts=tuple(_account_entry(account) for account in accounts),
        app_services=share_targets.app_services,
        system_services=share_targets.system_services,
        service_labels=resolve_share_target_labels(backend_resolver, parsed_agent_id),
        service_icons=service_icons,
        service_display_names=resolve_share_target_display_names(backend_resolver, parsed_agent_id),
        whole_service=share_targets.whole_service,
        public_email_domains=tuple(sorted(PUBLIC_EMAIL_DOMAINS)),
        grantable_email_domain=grantable_email_domain(current_account.email) if current_account else "",
        ssh_command=build_ssh_command(backend_resolver, parsed_agent_id),
    )
    return make_response(content=data.model_dump_json(), status_code=200, media_type="application/json")


def _handle_workspace_machine_size(agent_id: str) -> Response:
    """The machine-size facts for a workspace on any provider.

    Served separately from the options data so the settings page renders
    immediately and the size loads lazily. A local or cloud-VM machine's size
    is what its provider recorded, as discovery carries it. An Imbue Cloud
    machine's is the connector's to answer, so this names the account and the
    machine the page asks the connector about.
    """
    if not is_ui_request_authenticated():
        return _json_error_response(401, "Not authenticated")
    try:
        parsed_agent_id = AgentId(agent_id)
    except InvalidRandomIdError:
        return _json_error_response(404, "Unknown workspace")

    state = get_state()
    backend_resolver = state.backend_resolver
    info = backend_resolver.get_agent_display_info(parsed_agent_id)
    host_id = _workspace_host_coordinate_for_options(backend_resolver, state.session_store, agent_id)
    provider_name = "" if info is None else (info.provider_name or "")
    if info is None or not host_id:
        size = WorkspaceMachineSizeData(is_available=False)
    elif provider_name.startswith(IMBUE_CLOUD_PROVIDER_NAME_PREFIX):
        size = _imbue_cloud_machine_reference(state.session_store, agent_id, host_id)
    else:
        size = _recorded_machine_size(backend_resolver, HostId(host_id), provider_name)
    # Answered on every path, an unavailable size included: the page follows it
    # to know when a restart it dispatched is over.
    data = size.model_copy_update(
        to_update(
            size.field_ref().is_restart_in_progress,
            _is_host_recovery_running(state.workspace_operation_registry, parsed_agent_id),
        ),
    )
    return make_response(content=data.model_dump_json(), status_code=200, media_type="application/json")


def _is_host_recovery_running(registry: WorkspaceOperationRegistryInterface, agent_id: AgentId) -> bool:
    """Whether this app is restarting (or starting) the workspace's host right now."""
    operation = registry.get(agent_id)
    return (
        operation is not None
        and operation.kind == WorkspaceOperationKind.RECOVERY
        and operation.status == WorkspaceOperationStatus.RUNNING
    )


def _recorded_machine_size(
    backend_resolver: BackendResolverInterface, host_id: HostId, provider_name: str
) -> WorkspaceMachineSizeData:
    """The size discovery carries for the machine's host, with whether this page can change it."""
    size = backend_resolver.get_host_size(host_id)
    if size is None:
        return WorkspaceMachineSizeData(is_available=False)
    return WorkspaceMachineSizeData(
        is_available=True,
        cpu_count=size.cpu_count,
        memory_gb=size.memory_gb,
        disk_gb=size.disk_gb,
        is_resizable=is_machine_resizable_provider(provider_name),
        is_disk_resizable=is_machine_disk_resizable_provider(provider_name),
    )


def _imbue_cloud_machine_reference(
    session_store: MultiAccountSessionStore | None, agent_id: str, host_id: str
) -> WorkspaceMachineSizeData:
    """Whom the page asks the connector as for the size of the leased machine at ``host_id``."""
    account = session_store.get_account_for_workspace(agent_id) if session_store else None
    if account is None:
        # Every leased machine has a size, so one with nobody to ask the connector as is one that could not be read.
        return WorkspaceMachineSizeData(is_available=False, is_read_failed=True)
    return WorkspaceMachineSizeData(
        is_available=False,
        connector_machine=ConnectorMachineReference(account_id=str(account.user_id), host_id=host_id),
    )


def build_workspace_timezone_data(
    facts: WorkspaceTimezoneFacts | None, computer_timezone: str, now: datetime
) -> WorkspaceTimezoneData:
    workspace_timezone = facts.effective_timezone if facts is not None else ""
    is_chosen_by_user = facts is not None and facts.is_chosen_by_user
    is_different = is_workspace_timezone_different_from_computer(workspace_timezone, computer_timezone, now)
    return WorkspaceTimezoneData(
        is_available=facts is not None,
        timezone=workspace_timezone,
        is_chosen_by_user=is_chosen_by_user,
        computer_timezone=computer_timezone,
        is_different_from_computer=is_different,
        is_switch_offered=is_different and not is_chosen_by_user,
        timezone_name=describe_timezone(workspace_timezone, now),
        computer_timezone_name=describe_timezone(computer_timezone, now),
        timezone_choices=list_timezone_choices((workspace_timezone, computer_timezone), now),
        selected_timezone_choice=zone_to_select(workspace_timezone, now),
    )


def _handle_workspace_timezone(agent_id: str) -> Response:
    """The workspace's timezone and this computer's, read from the workspace over ``mngr exec``.

    Served on its own so the settings page and the titlebar can ask for it lazily: the read is a
    round trip into the workspace. A workspace whose host is known not to be running is not
    exec'd into at all.
    """
    if not is_ui_request_authenticated():
        return _json_error_response(401, "Not authenticated")
    try:
        parsed_agent_id = AgentId(agent_id)
    except InvalidRandomIdError:
        return _json_error_response(404, "Unknown workspace")
    state = get_state()
    backend_resolver = state.backend_resolver
    if parsed_agent_id not in backend_resolver.list_known_workspace_ids():
        return _json_error_response(404, "Unknown workspace")
    host_state_by_agent = backend_resolver.list_active_workspace_host_states()
    is_readable = parsed_agent_id in host_state_by_agent and is_workspace_readable(
        host_state_by_agent[parsed_agent_id]
    )
    facts = (
        read_workspace_timezone(parsed_agent_id, state.mngr_caller or get_default_mngr_caller(), backend_resolver)
        if is_readable
        else None
    )
    data = build_workspace_timezone_data(facts, read_host_timezone(), datetime.now(timezone.utc))
    return make_response(content=data.model_dump_json(), status_code=200, media_type="application/json")


def register_options_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    blueprint.add_url_rule(
        "/api/workspaces/<agent_id>/options",
        view_func=_handle_workspace_options_data,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/api/workspaces/<agent_id>/machine-size",
        view_func=_handle_workspace_machine_size,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/api/workspaces/<agent_id>/timezone",
        view_func=_handle_workspace_timezone,
        methods=["GET"],
    )
