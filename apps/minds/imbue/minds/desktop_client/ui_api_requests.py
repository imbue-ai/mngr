"""/ui/api routes that answer the pending permission requests and take the verdict on one.

A pending request is kept by this computer's gateway, or by the machine its
agent runs on when that machine keeps its own
(specs/web-desktop-consolidation/phase_8_owner_operations.md, sections 4.11
and 5.2). ``GET /ui/api/requests`` answers every workspace's requests of both
kinds, and two routes under
``/ui/api/workspaces/<workspace id>/machine/requests/<request id>`` answer one
request and resolve one. Both hold a request to the workspace they name: one
that belongs to another host is unknown to them. A request its machine keeps
is resolved on the machine, by the page, so the second refuses one.

A request for a third-party service (``predefined``, ``custom-service``) is
shown and approved by the front end, as a sequence of operations it sends; the
last is ``resolve``, which records the verdict and sends the agent the notice
the front end worded. A request for a computer's own feature is answered with
the content of its dialog, and is granted or denied by the routes it has
(``/requests/<id>/grant`` and ``/deny``).
"""

from datetime import datetime
from enum import auto
from typing import Final

from flask import Blueprint
from flask import Response
from loguru import logger
from pydantic import Field
from pydantic import JsonValue

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClientError
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_CUSTOM_SERVICE
from imbue.minds.desktop_client.latchkey.gateway_client import REQUEST_TYPE_PREDEFINED
from imbue.minds.desktop_client.latchkey.gateway_client import StreamedPermissionRequest
from imbue.minds.desktop_client.latchkey.handlers.resolution import record_verdict_and_send_notice
from imbue.minds.desktop_client.latchkey.machine_latchkey import WorkspaceMachineNewerError
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.machine_requests import HeldRequest
from imbue.minds.desktop_client.latchkey.owner_operations import OperationContext
from imbue.minds.desktop_client.latchkey.owner_operations import OperationErrorCode
from imbue.minds.desktop_client.latchkey.owner_operations import OperationRefusedError
from imbue.minds.desktop_client.latchkey.pending_requests import PendingRequestWithHolder
from imbue.minds.desktop_client.latchkey.pending_requests import PendingRequestsInterface
from imbue.minds.desktop_client.latchkey.permission_overview import resolve_workspace_host_id
from imbue.minds.desktop_client.latchkey.response_events import RequestResponseEvent
from imbue.minds.desktop_client.latchkey.response_events import RequestStatus
from imbue.minds.desktop_client.request_handler import find_handler_for_event
from imbue.minds.desktop_client.responses import json_response
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_api_inbox import RequestWorkspace
from imbue.minds.desktop_client.ui_api_inbox import displayable_pending_requests
from imbue.minds.desktop_client.ui_api_inbox import host_of_request
from imbue.minds.desktop_client.ui_api_inbox import primary_agent_ids_by_host_id
from imbue.minds.desktop_client.ui_api_inbox import primary_agent_ids_by_workspace_name
from imbue.minds.desktop_client.ui_api_inbox import refusal_notice_for_request
from imbue.minds.desktop_client.ui_api_inbox import workspace_agent_id_for_request
from imbue.minds.desktop_client.ui_api_inbox import workspace_of_request
from imbue.minds.desktop_client.ui_api_machine import OperationAnswer
from imbue.minds.desktop_client.ui_api_machine import OperationBody
from imbue.minds.desktop_client.ui_api_machine import parse_operation_body
from imbue.minds.desktop_client.ui_api_machine import run_machine_route
from imbue.minds.desktop_client.ui_api_passthrough import not_authenticated_answer
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.desktop_client.ui_models import UiFailureNotice
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId

# CLEANUP: delete the resolve route in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine
# runs a doorway that keeps and answers its own requests.

# The kinds of request the front end shows and approves itself, as a sequence of operations.
_THIRD_PARTY_REQUEST_KINDS: Final[frozenset[str]] = frozenset({REQUEST_TYPE_PREDEFINED, REQUEST_TYPE_CUSTOM_SERVICE})


class RequestVerdict(UpperCaseStrEnum):
    """What the user decided about a request."""

    GRANTED = auto()
    DENIED = auto()


class UiPendingRequest(FrozenModel):
    """One pending permission request, whatever its kind."""

    request_id: str = Field(description="The request's id, which the routes that answer and resolve it key on")
    workspace_id: str = Field(description="The primary agent of the workspace it belongs to; empty when unknown")
    workspace_name: str = Field(description="The workspace's name")
    workspace_accent: str = Field(description="The workspace's accent colour")
    agent_id: str = Field(description="The agent that filed the request")
    kind: str = Field(description="The kind the agent named, such as 'predefined' or 'file-sharing'")
    payload: dict[str, JsonValue] = Field(description="What the agent sent for that kind")
    rationale: str = Field(description="The agent's reason")
    created_at: datetime | None = Field(description="When it was filed; null for one filed before that was kept")
    refusal_notice: UiFailureNotice | None = Field(
        description="Why this computer cannot answer the request, when it cannot"
    )
    is_kept_on_machine: bool = Field(
        description="Whether the workspace's machine keeps the request, and so records its verdict itself"
    )


class UiPendingRequests(FrozenModel):
    """The answer of ``GET /ui/api/requests``."""

    requests: tuple[UiPendingRequest, ...] = Field(description="Every workspace's pending requests, newest first")


class _ResolveBody(OperationBody):
    verdict: RequestVerdict = Field(description="What the user decided")
    notice: str = Field(description="What the agent is sent, with the tag its chat reads the verdict from")


def _build_pending_request(
    req: StreamedPermissionRequest,
    # The request as its machine keeps it, which the page cannot learn from a machine it cannot reach; None
    # for one this computer's gateway keeps.
    held: HeldRequest | None,
    # The workspace on the request's host, where the page sends every step of an approval.
    workspace: RequestWorkspace,
    machine_operator: MachineOperator | None,
) -> UiPendingRequest:
    return UiPendingRequest(
        request_id=req.request_id,
        workspace_id=workspace.workspace_agent_id,
        workspace_name=workspace.name,
        workspace_accent=workspace.accent,
        agent_id=req.agent_id,
        kind=req.request_type,
        payload=req.payload.model_dump(mode="json"),
        rationale=req.rationale,
        created_at=req.created_at,
        refusal_notice=refusal_notice_for_request(workspace_agent_id_for_request(req, workspace), machine_operator),
        is_kept_on_machine=held is not None,
    )


def _handle_requests_list() -> Response:
    """GET /ui/api/requests: the pending requests of every workspace."""
    if not is_ui_request_authenticated():
        return not_authenticated_answer()
    state = get_state()
    backend_resolver = state.backend_resolver
    pending = state.pending_requests
    if pending is None:
        return json_response(UiPendingRequests(requests=()))
    plugin_data_dir = None if state.latchkey_access is None else state.latchkey_access.latchkey.plugin_data_dir
    primary_agent_id_by_host_id = primary_agent_ids_by_host_id(backend_resolver)
    primary_agent_id_by_ws_name = primary_agent_ids_by_workspace_name(backend_resolver)
    requests_with_holders = tuple(
        (req, pending.held_by_machine(req.request_id))
        for req in displayable_pending_requests(pending, backend_resolver)
    )
    return json_response(
        UiPendingRequests(
            requests=tuple(
                _build_pending_request(
                    req,
                    held,
                    workspace_of_request(
                        req,
                        held,
                        backend_resolver,
                        plugin_data_dir,
                        primary_agent_id_by_host_id,
                        primary_agent_id_by_ws_name,
                    ),
                    state.machine_operator,
                )
                for req, held in requests_with_holders
            )
        )
    )


def _require_pending_requests() -> PendingRequestsInterface:
    pending = get_state().pending_requests
    if pending is None:
        raise OperationRefusedError(OperationErrorCode.STORE_UNAVAILABLE, "This app holds no permission requests.")
    return pending


def _require_pending_request_with_holder(
    pending: PendingRequestsInterface, request_id: str
) -> PendingRequestWithHolder:
    found = None if pending.is_resolved(request_id) else pending.get_pending_with_holder(request_id)
    if found is None:
        raise OperationRefusedError(OperationErrorCode.UNKNOWN_REQUEST, "No such request is pending.")
    return found


def _require_pending_request(pending: PendingRequestsInterface, request_id: str) -> StreamedPermissionRequest:
    return _require_pending_request_with_holder(pending, request_id).request


def _require_request_of_workspace(
    backend_resolver: BackendResolverInterface,
    workspace_agent_id: str,
    # The host the request belongs to, or None when this app cannot name it.
    request_host_id: HostId | None,
) -> None:
    """Refuse a request that belongs to another host than the one the route's workspace is on.

    A request is answered through its own workspace alone, and to any other it
    is one that does not exist. A request and a workspace whose hosts this app
    cannot name are not told apart.

    Raises:
        OperationRefusedError: with ``UNKNOWN_REQUEST``, when the hosts differ.
    """
    if resolve_workspace_host_id(backend_resolver, workspace_agent_id) != request_host_id:
        raise OperationRefusedError(OperationErrorCode.UNKNOWN_REQUEST, "No such request is pending.")


def _get_request(context: OperationContext, agent_id: str, request_id: str) -> OperationAnswer:
    state = get_state()
    backend_resolver = context.backend_resolver
    pending = _require_pending_requests()
    found = _require_pending_request_with_holder(pending, request_id)
    permission_request, held = found.request, found.held
    plugin_data_dir = context.access.latchkey.plugin_data_dir
    _require_request_of_workspace(
        backend_resolver, agent_id, host_of_request(permission_request, held, backend_resolver, plugin_data_dir)
    )
    workspace = workspace_of_request(
        permission_request,
        held,
        backend_resolver,
        plugin_data_dir,
        primary_agent_ids_by_host_id(backend_resolver),
        primary_agent_ids_by_workspace_name(backend_resolver),
    )
    answered = _build_pending_request(permission_request, held, workspace, context.machine_operator)
    handler = find_handler_for_event(state.request_event_handlers, permission_request)
    detail = (
        None
        if handler is None
        else handler.build_request_detail_payload(
            permission_request=permission_request,
            backend_resolver=context.backend_resolver,
            workspace_agent_id=workspace_agent_id_for_request(permission_request, workspace),
            workspace_name=workspace.name,
        ).model_dump(mode="json")
    )
    return 200, {"request": answered.model_dump(mode="json"), "detail": detail}


def _recorded_response(pending: PendingRequestsInterface, request_id: str) -> RequestResponseEvent | None:
    """The verdict on record for a request, or None when it has none."""
    recorded = [event for event in pending.responses() if event.request_event_id == request_id]
    return recorded[-1] if recorded else None


def _is_machine_keeping_its_own_requests(context: OperationContext, agent_id: str) -> bool:
    operator = context.machine_operator
    return operator is not None and operator.host_with_own_policy(agent_id) is not None


def _resolve_request(context: OperationContext, agent_id: str, request_id: str) -> OperationAnswer:
    """Record the verdict on a request for a third-party service, and send the agent the notice.

    The request leaves this computer's queue, the machine withdraws it from the
    user's other computers, and the open windows are told. A second delivery
    of the same verdict changes nothing and succeeds. A request of another
    host than the workspace's is unknown here, whatever is on record for it.
    """
    body = parse_operation_body(_ResolveBody)
    status = RequestStatus.GRANTED if body.verdict == RequestVerdict.GRANTED else RequestStatus.DENIED
    backend_resolver = context.backend_resolver
    pending = _require_pending_requests()
    held = pending.held_by_machine(request_id)
    if held is not None:
        _require_request_of_workspace(backend_resolver, agent_id, held.host_id)
    if held is not None or _is_machine_keeping_its_own_requests(context, agent_id):
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST,
            "The workspace's machine keeps this request: send requests/resolve to its doorway.",
        )
    recorded = _recorded_response(pending, request_id)
    if recorded is not None and recorded.status == str(status):
        _require_request_of_workspace(
            backend_resolver, agent_id, resolve_workspace_host_id(backend_resolver, recorded.agent_id)
        )
        return 200, {}
    permission_request = _require_pending_request(pending, request_id)
    _require_request_of_workspace(
        backend_resolver,
        agent_id,
        host_of_request(permission_request, None, backend_resolver, context.access.latchkey.plugin_data_dir),
    )
    if permission_request.request_type not in _THIRD_PARTY_REQUEST_KINDS:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST,
            f"A '{permission_request.request_type}' request is granted or denied by its own routes.",
        )
    # A verdict recorded here could not be carried to a machine this build leaves alone, which would
    # go on showing the request as open to the user's other computers.
    operator = context.machine_operator
    if operator is not None and operator.access.is_workspace_machine_recorded_as_newer(agent_id):
        raise WorkspaceMachineNewerError(
            f"The machine of workspace {agent_id} is recorded as newer than this build manages."
        )
    try:
        context.access.gateway_client.delete_permission_request(request_id)
    except LatchkeyGatewayClientError as e:
        # The recorded verdict outranks the gateway's record wherever pending requests are read.
        logger.warning("Could not drop permission request {} from the gateway's queue: {}", request_id, e)
    record_verdict_and_send_notice(
        context.access.mngr_message_sender,
        context.access.data_dir,
        request_event_id=request_id,
        agent_id=AgentId(permission_request.agent_id),
        status=status,
        notice=body.notice,
    )
    return 200, {}


def _handle_request_get(agent_id: str, request_id: str) -> Response:
    """GET .../machine/requests/<request id>: one pending request, and its dialog's content for a computer's kind."""
    return run_machine_route(agent_id, lambda context: _get_request(context, agent_id, request_id))


def _handle_request_resolve(agent_id: str, request_id: str) -> Response:
    """POST .../machine/requests/<request id>/resolve: the verdict on a request for a third-party service."""
    return run_machine_route(agent_id, lambda context: _resolve_request(context, agent_id, request_id))


def register_request_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    blueprint.add_url_rule(
        "/api/requests",
        endpoint=f"machine{_handle_requests_list.__name__}",
        view_func=_handle_requests_list,
        methods=["GET"],
    )
    prefix = "/api/workspaces/<agent_id>/machine/requests/<request_id>"
    blueprint.add_url_rule(
        prefix, endpoint=f"machine{_handle_request_get.__name__}", view_func=_handle_request_get, methods=["GET"]
    )
    blueprint.add_url_rule(
        f"{prefix}/resolve",
        endpoint=f"machine{_handle_request_resolve.__name__}",
        view_func=_handle_request_resolve,
        methods=["POST"],
    )
