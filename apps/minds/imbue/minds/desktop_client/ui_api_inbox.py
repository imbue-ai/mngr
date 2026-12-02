"""What the app's surfaces read of a pending permission request, and the route that answers recorded verdicts.

The titlebar badge, the notification feed and the routes that answer requests
all read the pending set through the functions here, so they always agree on
which requests can be shown and which workspace each belongs to.
"""

from collections.abc import Iterable
from collections.abc import Mapping
from enum import auto
from pathlib import Path
from typing import Final

from flask import Blueprint
from flask import Response
from flask import request
from pydantic import Field

from imbue.imbue_common.enums import LowerCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import CHAT_ID_LABEL
from imbue.minds.desktop_client.backend_resolver import resolve_workspace_display_name
from imbue.minds.desktop_client.data_types import NotificationDestination
from imbue.minds.desktop_client.latchkey.gateway_client import CustomServiceRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import PredefinedRequestPayload
from imbue.minds.desktop_client.latchkey.gateway_client import StreamedPermissionRequest
from imbue.minds.desktop_client.latchkey.machine_access import MACHINE_NEWER_FAILURE
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_requests import HeldRequest
from imbue.minds.desktop_client.latchkey.pending_requests import PendingRequestsInterface
from imbue.minds.desktop_client.latchkey.pending_requests import host_of_policy_path
from imbue.minds.desktop_client.latchkey.permission_overview import resolve_workspace_host_id
from imbue.minds.desktop_client.latchkey.response_events import RequestStatus
from imbue.minds.desktop_client.notification_feed import AgentMessageCard
from imbue.minds.desktop_client.notification_feed import PendingNotificationCard
from imbue.minds.desktop_client.request_handler import RequestEventHandler
from imbue.minds.desktop_client.request_handler import find_handler_for_event
from imbue.minds.desktop_client.responses import build_failure_notice
from imbue.minds.desktop_client.responses import make_json_error_response
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.desktop_client.ui_models import UiFailureNotice
from imbue.minds.desktop_client.workspace_color import DEFAULT_WORKSPACE_COLOR
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.custom_services import custom_service_label
from imbue.mngr_latchkey.services_catalog import ServicesCatalog

# Newest verdicts returned per lookup; mirrors
# MAX_PERMISSION_RESOLUTION_ENTRIES in static/embed_contract.js (the result is
# relayed into the workspace frame as one contract message).
_MAX_RESOLUTION_ENTRIES: Final[int] = 64


class UiPermissionResolutionVerdict(LowerCaseStrEnum):
    """A resolved request's verdict, as the embed contract spells it on the wire."""

    GRANTED = auto()
    DENIED = auto()


# The wire verdict for each recordable RequestStatus (which spells them
# GRANTED/DENIED); statuses outside this map are never sent.
_RESOLUTION_BY_STATUS: Final[dict[str, UiPermissionResolutionVerdict]] = {
    str(RequestStatus.GRANTED): UiPermissionResolutionVerdict.GRANTED,
    str(RequestStatus.DENIED): UiPermissionResolutionVerdict.DENIED,
}


class UiPermissionResolution(FrozenModel):
    """One answered permission request: its id and the user's verdict."""

    request_id: str = Field(description="The resolved request's event id (the gateway request id)")
    resolution: UiPermissionResolutionVerdict = Field(description="The verdict the user gave")


class UiPermissionResolutionsResponse(FrozenModel):
    """The workspace's recorded verdicts, newest last, capped at _MAX_RESOLUTION_ENTRIES."""

    resolutions: tuple[UiPermissionResolution, ...] = Field(description="Answered requests, oldest first")


class RequestWorkspace(FrozenModel):
    """The workspace a pending request is shown under and answered through."""

    workspace_agent_id: str = Field(description="The workspace's primary agent; empty when none is known")
    name: str = Field(description="The workspace's name")
    accent: str = Field(description="The accent of the workspace's tile")
    is_named_agent_elsewhere: bool = Field(
        description="Whether the agent the request names is not one on the request's host"
    )


def _json_response(payload: FrozenModel, status_code: int = 200) -> Response:
    return Response(payload.model_dump_json(), status=status_code, mimetype="application/json")


def displayable_pending_requests(
    pending_requests: PendingRequestsInterface | None,
    backend_resolver: BackendResolverInterface,
) -> list[StreamedPermissionRequest]:
    """Pending requests whose originating agent's host is currently resolvable.

    The one displayable-set derivation: the SPA inbox list, the titlebar
    badge, and the notification feed all read it, so they always agree.
    Requests from since-vanished workspaces would render as meaningless hex
    ids, so they are hidden until their host reappears.
    """
    return displayable_among(pending_requests.list_pending() if pending_requests else (), backend_resolver)


def displayable_among(
    pending: Iterable[StreamedPermissionRequest],
    backend_resolver: BackendResolverInterface,
) -> list[StreamedPermissionRequest]:
    """The requests in ``pending`` whose originating agent's host is currently resolvable."""
    displayable: list[StreamedPermissionRequest] = []
    for req in pending:
        try:
            agent_id = AgentId(req.agent_id)
        except InvalidRandomIdError:
            continue
        if backend_resolver.get_agent_display_info(agent_id) is not None:
            displayable.append(req)
    return displayable


def _resolved_workspace_accent(backend_resolver: BackendResolverInterface, agent_id: AgentId) -> str:
    stored = backend_resolver.get_workspace_color(agent_id)
    return stored if stored is not None else DEFAULT_WORKSPACE_COLOR


def _workspace_accent_for_workspace(
    # The workspace's primary agent, or the empty string for a workspace that is not known.
    workspace_agent_id: str,
    backend_resolver: BackendResolverInterface,
) -> str:
    """The accent of a workspace's tile; the default accent for a workspace that is not known."""
    if not workspace_agent_id:
        return DEFAULT_WORKSPACE_COLOR
    return _resolved_workspace_accent(backend_resolver, AgentId(workspace_agent_id))


def _workspace_name_of_agent(agent_id: str, backend_resolver: BackendResolverInterface) -> str:
    return resolve_workspace_display_name(backend_resolver, AgentId(agent_id), fallback=agent_id[:16])


def refusal_notice_for_request(
    # The agent the request's workspace is keyed by, or the empty string when none is known.
    workspace_agent_id: str,
    machine_operator: MachineOperator | None,
) -> UiFailureNotice | None:
    """Why a verdict on a request of the workspace given here would be refused, or None when one would be taken.

    A request of a workspace whose machine a newer Imbue Studio set up cannot
    be answered from this build, which leaves that machine alone. The dialog
    learns it with the card, so that Deny, which does not wait for the
    backend's answer, can say so too; the route that takes a denial refuses
    with the same notice.
    """
    if machine_operator is None or not machine_operator.access.is_workspace_machine_recorded_as_newer(
        workspace_agent_id
    ):
        return None
    return build_failure_notice(
        MACHINE_NEWER_FAILURE,
        f"The machine of workspace {workspace_agent_id} is recorded as newer than this build manages.",
    )


def primary_agent_ids_by_workspace_name(backend_resolver: BackendResolverInterface) -> dict[str, str]:
    """First-seen primary agent id per workspace name.

    Latchkey requests are filed by the workspace's system-services sibling
    agent, so card derivations resolve accent and deep-link identity through
    the user-facing primary agent that shares the workspace name.
    """
    primary_agent_id_by_ws_name: dict[str, str] = {}
    for aid in backend_resolver.list_known_workspace_ids():
        wn = backend_resolver.get_workspace_name(aid)
        if wn and wn not in primary_agent_id_by_ws_name:
            primary_agent_id_by_ws_name[wn] = str(aid)
    return primary_agent_id_by_ws_name


def primary_agent_ids_by_host_id(backend_resolver: BackendResolverInterface) -> dict[HostId, str]:
    """The primary agent of the workspace on each host.

    A workspace's name is the user's to choose and is unique per provider
    only, so what has to reach one workspace and no other -- the operations
    that answer a request -- finds it by the host its agents run on. A
    workspace on a destroyed host is named too, so that a request it left
    behind is still its own and never another workspace's.
    """
    primary_agent_id_by_host_id: dict[HostId, str] = {}
    workspace_ids = (*backend_resolver.list_active_workspace_ids(), *backend_resolver.list_known_workspace_ids())
    for aid in dict.fromkeys(workspace_ids):
        host_id = resolve_workspace_host_id(backend_resolver, str(aid))
        if host_id is not None:
            primary_agent_id_by_host_id.setdefault(host_id, str(aid))
    return primary_agent_id_by_host_id


def host_of_request(
    req: StreamedPermissionRequest,
    # The request as its machine keeps it, or None for one this computer's gateway keeps.
    held: HeldRequest | None,
    backend_resolver: BackendResolverInterface,
    # Where this computer keeps each host's policy, or None for an app with no latchkey.
    plugin_data_dir: Path | None,
) -> HostId | None:
    """The host a request belongs to, or None when this app cannot name it.

    The host whose machine keeps it. For a request this computer's gateway
    keeps, the host whose policy a grant of it is written into: the gateway
    records the file the filing agent's own token names, whatever agent the
    request names. Only a record that names no host's policy, as one filed
    through a handle that was never linked to its host does, is placed by the
    host the agent it names runs on.
    """
    if held is not None:
        return held.host_id
    granted_host_id = None if plugin_data_dir is None else host_of_policy_path(plugin_data_dir, Path(req.target))
    if granted_host_id is not None:
        return granted_host_id
    return resolve_workspace_host_id(backend_resolver, req.agent_id)


def workspace_of_request(
    req: StreamedPermissionRequest,
    # The request as its machine keeps it, or None for one this computer's gateway keeps.
    held: HeldRequest | None,
    backend_resolver: BackendResolverInterface,
    # Where this computer keeps each host's policy, or None for an app with no latchkey.
    plugin_data_dir: Path | None,
    primary_agent_id_by_host_id: Mapping[HostId, str],
    primary_agent_id_by_ws_name: Mapping[str, str],
) -> RequestWorkspace:
    """The workspace a pending request is shown under and answered through: the one on the request's host.

    Approving a request grants the workspace on its host, and nothing holds
    the agent the request names to that host. So the id, the name and the
    accent are all that workspace's: a request drawn with the name of the
    agent it names could read as another workspace's. Only a request whose
    host this app cannot name is placed by the workspace of the agent it
    names, which is then all there is to draw it with.
    """
    host_id = host_of_request(req, held, backend_resolver, plugin_data_dir)
    if host_id is None:
        name = _workspace_name_of_agent(req.agent_id, backend_resolver)
        workspace_agent_id = primary_agent_id_by_ws_name.get(name, "")
        is_named_agent_elsewhere = False
    else:
        workspace_agent_id = primary_agent_id_by_host_id.get(host_id, "")
        is_named_agent_elsewhere = resolve_workspace_host_id(backend_resolver, req.agent_id) != host_id
        if workspace_agent_id:
            name = _workspace_name_of_agent(workspace_agent_id, backend_resolver)
        elif is_named_agent_elsewhere:
            # No workspace is known on the host, and the agent the request names says nothing of it.
            name = str(host_id)
        else:
            name = _workspace_name_of_agent(req.agent_id, backend_resolver)
    return RequestWorkspace(
        workspace_agent_id=workspace_agent_id,
        name=name,
        accent=_workspace_accent_for_workspace(workspace_agent_id, backend_resolver),
        is_named_agent_elsewhere=is_named_agent_elsewhere,
    )


def workspaces_of_requests(
    requests: Iterable[StreamedPermissionRequest],
    # What says which of the requests a machine keeps, or None when this app holds no requests.
    pending_requests: PendingRequestsInterface | None,
    backend_resolver: BackendResolverInterface,
    # Where this computer keeps each host's policy, or None for an app with no latchkey.
    plugin_data_dir: Path | None,
) -> dict[str, RequestWorkspace]:
    """The workspace each of ``requests`` is shown under and answered through, by the request's id."""
    primary_agent_id_by_host_id = primary_agent_ids_by_host_id(backend_resolver)
    primary_agent_id_by_ws_name = primary_agent_ids_by_workspace_name(backend_resolver)
    return {
        req.request_id: workspace_of_request(
            req,
            None if pending_requests is None else pending_requests.held_by_machine(req.request_id),
            backend_resolver,
            plugin_data_dir,
            primary_agent_id_by_host_id,
            primary_agent_id_by_ws_name,
        )
        for req in requests
    }


def workspace_agent_id_for_request(req: StreamedPermissionRequest, workspace: RequestWorkspace) -> str:
    """The agent everything the desktop keeps for a request's workspace is keyed by, or empty when none is known.

    Requests are filed by a chat or the system-services sibling, but everything
    the desktop keeps per workspace -- the Permissions tab, the folder syncs
    drawn in it, what is on record of its machine -- is keyed by the
    user-facing primary agent, so a request has to be resolved to that agent
    before it can touch any of it. Where no primary agent is known, the agent
    the request names stands in for it, unless that agent is not one of the
    workspace's: then nothing of another workspace's is touched in its place.
    """
    if workspace.workspace_agent_id or workspace.is_named_agent_elsewhere:
        return workspace.workspace_agent_id
    return req.agent_id


def workspace_agent_id_for_agent(agent_id: str, backend_resolver: BackendResolverInterface) -> str:
    """The primary agent id of the workspace ``agent_id`` belongs to.

    Any agent of a workspace -- a chat, the system-services sibling, the
    primary itself -- resolves to the one agent the desktop keys that
    workspace's state by. Falls back to ``agent_id`` itself when nothing shares
    its workspace name.
    """
    ws_name = backend_resolver.get_workspace_name(AgentId(agent_id))
    if not ws_name:
        return agent_id
    return primary_agent_ids_by_workspace_name(backend_resolver).get(ws_name, agent_id)


def describe_request_for_notification(
    req: StreamedPermissionRequest,
    handlers: tuple[RequestEventHandler, ...],
    services_catalog: ServicesCatalog | None,
    # (the row's headline, the catalog service whose brand mark leads it or '' for none)
) -> tuple[str, str]:
    """What a feed row says a pending request is for.

    A request for a third-party service is headed by the service: its name for
    one the catalog ships, and the origin for one the request would register.
    A request for a computer's own feature is headed by its handler.
    """
    payload = req.payload
    if isinstance(payload, PredefinedRequestPayload):
        info = services_catalog.get_by_scope(payload.scope) if services_catalog is not None else None
        return (payload.scope, "") if info is None else (info.display_name, info.name)
    if isinstance(payload, CustomServiceRequestPayload):
        return custom_service_label(payload.domain, payload.scheme), ""
    handler = find_handler_for_event(handlers, req)
    if handler is None:
        return "request", ""
    return handler.display_name_for_event(req) or handler.kind_label(), ""


def build_notification_card(
    req: StreamedPermissionRequest,
    handlers: tuple[RequestEventHandler, ...],
    services_catalog: ServicesCatalog | None,
    workspace: RequestWorkspace,
) -> PendingNotificationCard:
    """Feed-input display fields for one displayable pending request."""
    title, service_name = describe_request_for_notification(req, handlers, services_catalog)
    return PendingNotificationCard(
        request_id=req.request_id,
        requested_at=None if req.created_at is None else req.created_at.isoformat(),
        title=title,
        body=req.rationale,
        workspace_agent_id=workspace.workspace_agent_id,
        workspace_name=workspace.name,
        workspace_accent=workspace.accent,
        service_name=service_name,
    )


def resolve_chat_agent_id(agent_id: AgentId, backend_resolver: BackendResolverInterface) -> str:
    """The stable chat id an agent's notifications are filed under: its chat label, else the agent id itself."""
    return backend_resolver.get_agent_label(agent_id, CHAT_ID_LABEL) or str(agent_id)


def build_agent_message_card(
    agent_id: AgentId,
    title: str | None,
    message: str,
    backend_resolver: BackendResolverInterface,
    destination: NotificationDestination | None,
) -> AgentMessageCard:
    """Feed-input display fields for a workspace agent's message.

    A chat's message is headed by the chat's name, with the title folded into
    the body as a prefix. The workspace's primary agent is not a chat and its
    name (``system-services``) means nothing to the user, so its message is
    headed by the title when one was given, with the message alone as the
    body. The sending agent names itself through the resolver; its workspace
    (the primary agent whose tile the user sees, and whose accent the row
    wears) is found by workspace name. An agent the resolver does not know
    keeps the raw id as its name and carries no workspace, so the entry still
    records the message. The click target is a chat's stable chat id, so a
    chat that moves to another agent keeps receiving its notifications in the
    same conversation; the primary agent's messages carry no chat, and a click
    only raises the workspace (or delivers the destination).
    """
    is_sender_a_chat = agent_id not in backend_resolver.list_known_workspace_ids()
    chat_id = resolve_chat_agent_id(agent_id, backend_resolver) if is_sender_a_chat else ""
    info = backend_resolver.get_agent_display_info(agent_id)
    sender_name = info.agent_name if info is not None else str(agent_id)
    if is_sender_a_chat or not title:
        chat_name = sender_name
        body = f"{title}: {message}" if title else message
    else:
        chat_name = title
        body = message
    workspace_name = backend_resolver.get_workspace_name(agent_id) or ""
    primary_agent_id_str = primary_agent_ids_by_workspace_name(backend_resolver).get(workspace_name)
    accent = (
        _resolved_workspace_accent(backend_resolver, AgentId(primary_agent_id_str))
        if primary_agent_id_str is not None
        else DEFAULT_WORKSPACE_COLOR
    )
    return AgentMessageCard(
        chat_agent_id=chat_id,
        chat_name=chat_name,
        body=body,
        workspace_agent_id=primary_agent_id_str or "",
        workspace_name=workspace_name or chat_name,
        workspace_accent=accent,
        destination=destination,
    )


def _handle_inbox_resolutions() -> Response:
    """The verdicts of one workspace's permission requests, for its frame's cards.

    Read by the shell whenever it (re)loads a workspace frame, and pushed into
    the frame as a PERMISSION_RESOLUTIONS snapshot -- so a page rebuilt after
    a verdict was given while it was not live never offers Approve/Deny for a
    decided request. The source is the inbox's response list (seeded at
    startup from the on-disk response event log, the one record of a verdict
    that is always written). ``workspace`` is the frame's agent-scoped id, and
    only that workspace's own requests are answered -- verdicts must not read
    across workspace boundaries. A verdict is its host's workspace's: the host
    whose machine keeps it, else the one the agent it records runs on, since a
    verdict records the agent that filed the request and not its workspace.
    """
    if not is_ui_request_authenticated():
        return make_json_error_response("Not authenticated", status_code=401)
    try:
        workspace_agent_id = AgentId(request.args.get("workspace", ""))
    except InvalidRandomIdError:
        return make_json_error_response("workspace must be an agent id", status_code=400)
    state = get_state()
    pending: PendingRequestsInterface | None = state.pending_requests
    asking_host_id = resolve_workspace_host_id(state.backend_resolver, str(workspace_agent_id))
    if pending is None or asking_host_id is None:
        return _json_response(UiPermissionResolutionsResponse(resolutions=()))
    keeping_host_id_by_request_id = pending.hosts_keeping_verdicts()
    # Later responses win, though a request should only ever be answered once.
    resolution_by_id: dict[str, UiPermissionResolutionVerdict] = {}
    for response_event in pending.responses():
        resolution = _RESOLUTION_BY_STATUS.get(response_event.status)
        if resolution is None:
            continue
        keeping_host_id = keeping_host_id_by_request_id.get(response_event.request_event_id)
        verdict_host_id = (
            keeping_host_id
            if keeping_host_id is not None
            else resolve_workspace_host_id(state.backend_resolver, response_event.agent_id)
        )
        if verdict_host_id != asking_host_id:
            continue
        resolution_by_id[response_event.request_event_id] = resolution
    newest_capped = list(resolution_by_id.items())[-_MAX_RESOLUTION_ENTRIES:]
    resolutions = tuple(
        UiPermissionResolution(request_id=request_id, resolution=resolution)
        for request_id, resolution in newest_capped
    )
    return _json_response(UiPermissionResolutionsResponse(resolutions=resolutions))


def register_inbox_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    blueprint.add_url_rule("/api/inbox/resolutions", view_func=_handle_inbox_resolutions, methods=["GET"])
