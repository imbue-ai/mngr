"""/ui/api routes for what a workspace may use of this computer, and where a service's requests leave from.

Routes under ``/ui/api/workspaces/<workspace id>/machine`` that have no route
in a doorway (specs/web-desktop-consolidation/phase_8_owner_operations.md,
sections 4.9, 4.10 and 5.1). Three under ``device-grants/`` share a path of
this computer, stop sharing one, and turn one permission for a computer's own
feature or for the Studio API on or off. Each changes what this computer lets
a machine do.

For a machine that keeps a policy of its own, those grants are this
computer's: they live in the file this computer keeps for the machine's host,
which its own gateway checks a forwarded request against, and nothing is read
from the machine or pushed to it. ``GET device-grants`` answers them, the
three writes answer ``{"snapshot": null, "own_permissions": [..]}``, and
``device-grants/route-agreement`` writes or removes the grants that let this
computer send one service's requests out. The route itself is the machine's
to set, through its doorway.

For every other machine the grants are in the machine's policy, of which this
computer keeps a copy: each write edits the copy and pushes it on the
condition that the machine still holds the policy it was read from, and
``policy/route`` sets a service's route the same way, with the grants its
computers need. Such a write answers ``{"snapshot": .., "own_permissions":
null}``: the machine's state afterwards for a machine that runs no doorway,
and a null snapshot for one whose doorway answers its own, which the page then
reads from it. A workspace whose agents run on this computer is answered the
same way, by whether this computer runs a doorway.
"""

import socket
from collections.abc import Callable
from collections.abc import Sequence
from pathlib import Path

from flask import Blueprint
from flask import Response
from loguru import logger
from pydantic import Field
from pydantic import JsonValue
from pydantic import StrictBool

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncActivity
from imbue.minds.desktop_client.latchkey.gateway_client import PermissionRequestRefusedError
from imbue.minds.desktop_client.latchkey.handlers.remote_execution import is_agent_command_execution_allowed
from imbue.minds.desktop_client.latchkey.machine_access import MachineUnreachableError
from imbue.minds.desktop_client.latchkey.machine_latchkey import machine_latchkey_for_host
from imbue.minds.desktop_client.latchkey.machine_latchkey import services_catalog_for_machine
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperationError
from imbue.minds.desktop_client.latchkey.machine_state import build_own_permissions
from imbue.minds.desktop_client.latchkey.owner_operations import OperationContext
from imbue.minds.desktop_client.latchkey.owner_operations import OperationErrorCode
from imbue.minds.desktop_client.latchkey.owner_operations import OperationRefusedError
from imbue.minds.desktop_client.latchkey.owner_operations import build_snapshot_from_copies
from imbue.minds.desktop_client.latchkey.owner_operations import require_host_id
from imbue.minds.desktop_client.latchkey.permission_toggles import DesktopEgressUnsupportedError
from imbue.minds.desktop_client.latchkey.permission_toggles import PermissionDefinitionGoneError
from imbue.minds.desktop_client.latchkey.permission_toggles import PermissionToggleError
from imbue.minds.desktop_client.latchkey.permission_toggles import apply_desktop_egress_route
from imbue.minds.desktop_client.latchkey.permission_toggles import apply_self_toggle
from imbue.minds.desktop_client.responses import json_response
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_api_folder_syncs import start_shared_path_sync
from imbue.minds.desktop_client.ui_api_machine import OperationAnswer
from imbue.minds.desktop_client.ui_api_machine import OperationBody
from imbue.minds.desktop_client.ui_api_machine import parse_operation_body
from imbue.minds.desktop_client.ui_api_machine import run_machine_route
from imbue.minds.desktop_client.ui_api_passthrough import not_authenticated_answer
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.errors import FolderSyncError
from imbue.mngr.primitives import HostId
from imbue.mngr_latchkey.core import ACCOUNT_CHOOSING_SYSTEM_BROWSER_SERVICES
from imbue.mngr_latchkey.desktop_egress import DesktopEgressError
from imbue.mngr_latchkey.desktop_egress import DesktopEgressRoute
from imbue.mngr_latchkey.desktop_egress import build_desktop_egress_grant
from imbue.mngr_latchkey.desktop_egress import build_desktop_egress_route
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.file_sharing import FileSharingAccess
from imbue.mngr_latchkey.file_sharing import FileSharingGrant
from imbue.mngr_latchkey.file_sharing import file_sharing_permission_name
from imbue.mngr_latchkey.file_sharing import parse_file_sharing_permission
from imbue.mngr_latchkey.remote.credentials import operations_named_by_machine
from imbue.mngr_latchkey.services_catalog import ServicesCatalog
from imbue.mngr_latchkey.store import permissions_path_for_host

_SNAPSHOT_OPERATION = "snapshot"


class UiThisComputer(FrozenModel):
    """What this computer knows of itself that a page reads a machine's grants with."""

    device_id: str = Field(description="This computer's device id, which a grant for its files or commands names")
    hostname: str = Field(description="This computer's hostname")
    home_dir: str = Field(description="The user's home directory here, which a shared path is shown relative to")
    is_command_execution_enabled: bool = Field(description="Whether agents may be allowed to run commands here")
    is_folder_sync_supported: bool = Field(description="Whether this build can keep a shared folder in sync")
    account_choosing_sign_in_services: tuple[str, ...] = Field(
        description=(
            "The services whose sign-in in the user's own browser asks which account to use, so that another "
            "account of one is signed in to there and not in the browser latchkey controls"
        )
    )


class _PolicyRouteBody(OperationBody):
    service: str = Field(min_length=1, description="The service whose requests the route is for")
    route: tuple[str, ...] = Field(description="Device ids in order, with 'self' last when the machine is on it")


class _SharePathBody(OperationBody):
    path: str = Field(min_length=1, description="The path on this computer to share")
    access: FileSharingAccess = Field(description="READ, or WRITE for reading and writing")


class _StopSharingPathBody(OperationBody):
    path: str = Field(min_length=1, description="The shared path on this computer")


class _SetOwnPermissionBody(OperationBody):
    permission: str = Field(description="The permission's name, as the snapshot answers it")
    is_enabled: StrictBool = Field(description="Whether the workspace holds the permission from now on")


class _RouteAgreementBody(OperationBody):
    service: str = Field(
        min_length=1, description="The service whose requests this computer agrees to send out, or stops to"
    )
    is_agreed: StrictBool = Field(description="Whether this computer sends the service's requests out from now on")


def _host_with_own_policy(context: OperationContext, agent_id: str) -> HostId | None:
    """The workspace's host when what this computer keeps for it is its own policy; None for every other workspace.

    The policy is made this computer's own first, where it is not yet, so
    that nothing here reads or writes a file that is still a copy of the
    machine's.
    """
    operator = context.machine_operator
    if operator is None:
        return None
    host_id = operator.host_with_own_policy(agent_id)
    if host_id is not None:
        operator.take_over_own_policy(agent_id)
    return host_id


def _host_with_own_policy_once_read(context: OperationContext, agent_id: str) -> HostId | None:
    """:func:`_host_with_own_policy`, taken again from a read of the machine where this computer's record says a copy.

    The record is of this computer's last read, and the machine may have come
    to keep a policy of its own since.
    """
    host_id = _host_with_own_policy(context, agent_id)
    if host_id is not None or context.machine_operator is None:
        return host_id
    # CLEANUP: drop the read, and this function for the one it calls, in phase 14 of
    # specs/web-desktop-consolidation/spec.md, once every machine keeps a policy of its own.
    context.machine_operator.refresh(agent_id)
    return _host_with_own_policy(context, agent_id)


def _own_permissions(context: OperationContext, host_id: HostId) -> list[JsonValue]:
    """This computer's own grants for the host, in the snapshot's shape."""
    config = context.access.gateway_client.get_permissions_config(
        permissions_path_for_host(context.access.latchkey.plugin_data_dir, host_id)
    )
    return [permission.model_dump(mode="json") for permission in build_own_permissions(config)]


def _is_snapshot_answered_by_a_doorway(context: OperationContext, agent_id: str, host_id: HostId) -> bool:
    """Whether a doorway answers the workspace's snapshot, so that a page reads it there and not from this backend.

    The doorway is the machine's own for a workspace that has a machine. For
    every other workspace it is this computer's, when it runs one, which is
    where the machine pass-through sends such a workspace's operations
    (``_handle_machine_passthrough`` in :mod:`ui_api_passthrough`). The two
    decide alike, or a page would be answered the snapshot it does not read.

    Raises:
        MachineOperationError: when it is unknown whether the workspace has a machine.
    """
    operator = context.machine_operator
    if operator is None:
        return False
    try:
        is_on_machine_of_its_own = operator.access.machine_host_for(agent_id) is not None
    except MachineUnreachableError as e:
        raise MachineOperationError(str(e), e.failure) from e
    if not is_on_machine_of_its_own:
        return get_state().local_doorway is not None
    # CLEANUP: drop the record's part in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine
    # keeps a policy of its own.
    return _SNAPSHOT_OPERATION in operations_named_by_machine(context.access.latchkey.plugin_data_dir, host_id)


def _write_answer(
    context: OperationContext, agent_id: str, host_id: HostId, is_policy_this_computers_own: bool
) -> OperationAnswer:
    """The answer of a write made by this computer: its own grants, or the snapshot where it is who answers it."""
    if is_policy_this_computers_own:
        return 200, {"snapshot": None, "own_permissions": _own_permissions(context, host_id)}
    if _is_snapshot_answered_by_a_doorway(context, agent_id, host_id):
        return 200, {"snapshot": None, "own_permissions": None}
    # CLEANUP: drop the snapshot in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine runs
    # a doorway that answers its own.
    snapshot = build_snapshot_from_copies(context, host_id).model_dump(mode="json")
    return 200, {"snapshot": snapshot, "own_permissions": None}


def _carry_edit(
    context: OperationContext,
    agent_id: str,
    edit: Callable[[Callable[[str], None]], object],
    # whether the policy the edit was made on is this computer's own
) -> bool:
    """Make one edit of the workspace's policy and carry it to its machine, reading the machine when that is needed.

    An edit of a policy that is this computer's own, or of a workspace whose
    agents run here, is the whole change. Whose the policy is gets decided
    again each time the edit is made, because a read made on the way to it
    may be the first to find that the machine keeps a policy of its own.
    """
    operator = context.machine_operator
    if operator is None:
        edit(lambda workspace_agent_id: None)
        return False
    if _host_with_own_policy(context, agent_id) is not None:
        edit(lambda workspace_agent_id: None)
        return True
    # CLEANUP: drop the carry in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine keeps
    # a policy of its own.
    operator.carry_policy_edit(
        agent_id,
        lambda: edit(
            (lambda workspace_agent_id: None)
            if _host_with_own_policy(context, agent_id) is not None
            else operator.push_permissions
        ),
    )
    return operator.host_with_own_policy(agent_id) is not None


# CLEANUP: drop the push below, and every call of it, in phase 14 of specs/web-desktop-consolidation/spec.md, once
# every machine keeps a policy of its own.
def _push_permissions(context: OperationContext, agent_id: str) -> None:
    if context.machine_operator is not None:
        context.machine_operator.push_permissions(agent_id)


# CLEANUP: delete this with the route below, which alone makes the refusal, in phase 14 of
# specs/web-desktop-consolidation/spec.md.
def _refuse_route_of_a_machine_that_sets_its_own(context: OperationContext, agent_id: str) -> None:
    operator = context.machine_operator
    if operator is not None and operator.host_with_own_policy(agent_id) is not None:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST,
            "This machine sets its own routes: send policy/route to its doorway, after device-grants/route-agreement.",
        )


# CLEANUP: delete this with the route below, in phase 14 of specs/web-desktop-consolidation/spec.md.
def _write_route_unless_the_machine_sets_its_own(
    context: OperationContext,
    agent_id: str,
    services_catalog: ServicesCatalog,
    service_name: str,
    route: DesktopEgressRoute,
) -> None:
    """Write one service's route into this computer's copies of the workspace's policy and rules, and push both.

    Whether the machine sets its own routes is decided here as well as before
    anything is read, because a read made on the way here may be the first to
    find that it does.
    """
    _refuse_route_of_a_machine_that_sets_its_own(context, agent_id)
    operator = context.machine_operator
    apply_desktop_egress_route(
        backend_resolver=context.backend_resolver,
        gateway_client=context.access.gateway_client,
        services_catalog=services_catalog,
        latchkey=context.access.latchkey,
        workspace_agent_id=agent_id,
        service_name=service_name,
        route=route,
        device_id=context.device_id,
        push_permissions_and_desktop_egress_rules_to_machine=(
            (lambda workspace_agent_id: None)
            if operator is None
            else operator.push_permissions_and_desktop_egress_rules
        ),
    )


# CLEANUP: delete this route in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine sets
# its own routes.
def _set_route(context: OperationContext, agent_id: str) -> OperationAnswer:
    body = parse_operation_body(_PolicyRouteBody)
    host_id = require_host_id(context, agent_id)
    _refuse_route_of_a_machine_that_sets_its_own(context, agent_id)
    catalog = services_catalog_for_machine(
        context.access.services_catalog, machine_latchkey_for_host(context.access.latchkey, host_id)
    )
    if not catalog.get(body.service):
        raise OperationRefusedError(OperationErrorCode.UNKNOWN_SERVICE, f"No service is named '{body.service}'.")
    try:
        route = build_desktop_egress_route(body.route)
    except DesktopEgressError as e:
        raise OperationRefusedError(OperationErrorCode.INVALID_ROUTE, str(e)) from e
    operator = context.machine_operator
    try:
        if operator is None:
            _write_route_unless_the_machine_sets_its_own(context, agent_id, catalog, body.service, route)
        else:
            operator.carry_policy_edit(
                agent_id,
                lambda: _write_route_unless_the_machine_sets_its_own(context, agent_id, catalog, body.service, route),
            )
    except DesktopEgressUnsupportedError as e:
        raise OperationRefusedError(OperationErrorCode.INVALID_ROUTE, str(e)) from e
    return _write_answer(context, agent_id, host_id, is_policy_this_computers_own=False)


def _require_device_id(context: OperationContext) -> DesktopDeviceId:
    if not context.device_id:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, "This computer has no device id to name its files by."
        )
    return DesktopDeviceId(context.device_id)


def _turn_off_file_sharing_names(
    context: OperationContext,
    agent_id: str,
    device_id: DesktopDeviceId,
    path: str,
    accesses: Sequence[FileSharingAccess],
    # whether any of the names was there to turn off
) -> bool:
    """Turn off the names that share ``path`` of this computer, in this computer's copy of the policy.

    Nothing is pushed: the caller carries the copy to the machine once,
    however many names went.
    """
    edited_workspaces: list[str] = []
    for access in accesses:
        apply_self_toggle(
            backend_resolver=context.backend_resolver,
            gateway_client=context.access.gateway_client,
            latchkey=context.access.latchkey,
            workspace_agent_id=agent_id,
            permission=file_sharing_permission_name(FileSharingGrant(access=access, device_id=device_id, path=path)),
            enabled=False,
            push_permissions_to_machine=edited_workspaces.append,
        )
    return bool(edited_workspaces)


def _carry_access_to_running_sync(agent_id: str, path: str) -> None:
    """Carry a changed access to the sync of the path, whose direction follows it."""
    manager = get_state().folder_sync_manager
    if manager is None or manager.desired_activity_for(agent_id, path) != FolderSyncActivity.ACTIVE:
        return
    try:
        start_shared_path_sync(manager, agent_id, path, manager.desired_conflict_for(agent_id, path))
    except FolderSyncError as e:
        logger.warning("Changed the access on {} but could not carry it to its sync: {}", path, e)


def _share_path(context: OperationContext, agent_id: str) -> OperationAnswer:
    """Share a path of this computer, or change its access.

    The grant is filed with this computer's gateway as a request against the
    workspace's policy and approved at once, so the permission is computed by
    the code that computes an agent's.
    """
    body = parse_operation_body(_SharePathBody)
    device_id = _require_device_id(context)
    host_id = require_host_id(context, agent_id)
    is_policy_this_computers_own = _host_with_own_policy_once_read(context, agent_id) is not None
    gateway_client = context.access.gateway_client
    try:
        request_id = gateway_client.create_file_sharing_request(
            agent_id=agent_id,
            path=body.path,
            access=body.access,
            target=permissions_path_for_host(context.access.latchkey.plugin_data_dir, host_id),
        )
    except PermissionRequestRefusedError as e:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, "This computer does not share that path.", detail=str(e)
        ) from e
    gateway_client.approve_permission_request(request_id)
    # Narrowing to reading means the wider grant has to go, or the agent keeps it.
    if body.access == FileSharingAccess.READ:
        _turn_off_file_sharing_names(context, agent_id, device_id, body.path, (FileSharingAccess.WRITE,))
    if not is_policy_this_computers_own:
        _push_permissions(context, agent_id)
    _carry_access_to_running_sync(agent_id, body.path)
    return _write_answer(context, agent_id, host_id, is_policy_this_computers_own)


def _stop_sharing_path(context: OperationContext, agent_id: str) -> OperationAnswer:
    """Stop sharing a path of this computer, and stop keeping it in sync."""
    body = parse_operation_body(_StopSharingPathBody)
    device_id = _require_device_id(context)
    host_id = require_host_id(context, agent_id)
    is_policy_this_computers_own = _host_with_own_policy_once_read(context, agent_id) is not None
    manager = get_state().folder_sync_manager
    if manager is not None:
        manager.forget_shared_path(agent_id, body.path)
    is_policy_changed = _turn_off_file_sharing_names(
        context, agent_id, device_id, body.path, (FileSharingAccess.READ, FileSharingAccess.WRITE)
    )
    if is_policy_changed and not is_policy_this_computers_own:
        _push_permissions(context, agent_id)
    return _write_answer(context, agent_id, host_id, is_policy_this_computers_own)


def _set_own_permission(context: OperationContext, agent_id: str) -> OperationAnswer:
    body = parse_operation_body(_SetOwnPermissionBody)
    host_id = require_host_id(context, agent_id)
    # A grant names the computer whose file it shares, and only that computer changes it.
    grant = parse_file_sharing_permission(body.permission)
    if grant is not None and grant.device_id != context.device_id:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST,
            f"'{grant.path}' is shared from device {grant.device_id}; only that computer can change its access.",
        )
    try:
        is_policy_this_computers_own = _carry_edit(
            context,
            agent_id,
            lambda push_permissions: apply_self_toggle(
                backend_resolver=context.backend_resolver,
                gateway_client=context.access.gateway_client,
                latchkey=context.access.latchkey,
                workspace_agent_id=agent_id,
                permission=body.permission,
                enabled=body.is_enabled,
                push_permissions_to_machine=push_permissions,
            ),
        )
    except PermissionDefinitionGoneError as e:
        raise OperationRefusedError(OperationErrorCode.NOT_FOUND, str(e)) from e
    except PermissionToggleError as e:
        raise OperationRefusedError(OperationErrorCode.BAD_REQUEST, str(e)) from e
    return _write_answer(context, agent_id, host_id, is_policy_this_computers_own)


def _read_device_grants(context: OperationContext, agent_id: str) -> OperationAnswer:
    """This computer's own grants for the workspace, or null where its grants are still its machine's."""
    host_id = _host_with_own_policy(context, agent_id)
    # CLEANUP: answer null for a workspace on this computer alone in phase 14 of
    # specs/web-desktop-consolidation/spec.md, once every machine keeps a policy of its own.
    if host_id is None:
        # Asked for a workspace the app has not located, this would otherwise read as one with no grants.
        require_host_id(context, agent_id)
        return 200, {"own_permissions": None}
    return 200, {"own_permissions": _own_permissions(context, host_id)}


def _set_route_agreement(context: OperationContext, agent_id: str) -> OperationAnswer:
    """Write or remove the grants that let this computer send one service's requests out: one for each of its scopes.

    Agreeing lets nothing through by itself: the machine sends this computer
    a service's requests only once its own route names this computer.
    """
    body = parse_operation_body(_RouteAgreementBody)
    device_id = _require_device_id(context)
    require_host_id(context, agent_id)
    host_id = _host_with_own_policy(context, agent_id)
    if host_id is None:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST,
            "The grants that let a computer send this machine's requests out are written with its route: "
            "send policy/route.",
        )
    latchkey = context.access.latchkey
    machine_latchkey = machine_latchkey_for_host(latchkey, host_id)
    infos = services_catalog_for_machine(context.access.services_catalog, machine_latchkey).get(body.service)
    if not infos and context.machine_operator is not None:
        # The machine may have registered the service since this computer last read which ones it has.
        context.machine_operator.read(agent_id)
        infos = services_catalog_for_machine(context.access.services_catalog, machine_latchkey).get(body.service)
    if not infos:
        raise OperationRefusedError(OperationErrorCode.UNKNOWN_SERVICE, f"No service is named '{body.service}'.")
    permissions_path = permissions_path_for_host(latchkey.plugin_data_dir, host_id)
    gateway_client = context.access.gateway_client
    for info in infos:
        try:
            rule_key, permissions, schemas = build_desktop_egress_grant(info.scope, str(device_id), info.scope_schema)
        except DesktopEgressError as e:
            raise OperationRefusedError(OperationErrorCode.BAD_REQUEST, str(e)) from e
        if body.is_agreed:
            gateway_client.set_permission_rule(permissions_path, rule_key, permissions, schemas)
        else:
            gateway_client.delete_permission_rule(permissions_path, rule_key)
    return 200, {"snapshot": None, "own_permissions": _own_permissions(context, host_id)}


def _handle_policy_route(agent_id: str) -> Response:
    """POST .../machine/policy/route: set where one service's requests leave from."""
    return run_machine_route(agent_id, lambda context: _set_route(context, agent_id))


def _handle_share_path(agent_id: str) -> Response:
    """POST .../machine/device-grants/share-path."""
    return run_machine_route(agent_id, lambda context: _share_path(context, agent_id))


def _handle_stop_sharing_path(agent_id: str) -> Response:
    """POST .../machine/device-grants/stop-sharing-path."""
    return run_machine_route(agent_id, lambda context: _stop_sharing_path(context, agent_id))


def _handle_set_own_permission(agent_id: str) -> Response:
    """POST .../machine/device-grants/set-own-permission."""
    return run_machine_route(agent_id, lambda context: _set_own_permission(context, agent_id))


def _handle_route_agreement(agent_id: str) -> Response:
    """POST .../machine/device-grants/route-agreement."""
    return run_machine_route(agent_id, lambda context: _set_route_agreement(context, agent_id))


def _handle_device_grants(agent_id: str) -> Response:
    """GET .../machine/device-grants: this computer's own grants for the workspace."""
    return run_machine_route(agent_id, lambda context: _read_device_grants(context, agent_id))


def _handle_this_computer() -> Response:
    """GET /ui/api/this-computer: what a page joins with a machine's snapshot to read the grants for this computer."""
    if not is_ui_request_authenticated():
        return not_authenticated_answer()
    state = get_state()
    manager = state.folder_sync_manager
    return json_response(
        UiThisComputer(
            device_id=state.device_id,
            hostname=socket.gethostname(),
            home_dir=str(Path.home()) if manager is None else str(manager.home_dir),
            is_command_execution_enabled=is_agent_command_execution_allowed(),
            is_folder_sync_supported=manager is not None,
            account_choosing_sign_in_services=tuple(sorted(ACCOUNT_CHOOSING_SYSTEM_BROWSER_SERVICES)),
        )
    )


def register_device_grant_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    prefix = "/api/workspaces/<agent_id>/machine"
    for path, view_func in (
        ("policy/route", _handle_policy_route),
        ("device-grants/share-path", _handle_share_path),
        ("device-grants/stop-sharing-path", _handle_stop_sharing_path),
        ("device-grants/set-own-permission", _handle_set_own_permission),
        ("device-grants/route-agreement", _handle_route_agreement),
    ):
        blueprint.add_url_rule(
            f"{prefix}/{path}", endpoint=f"machine{view_func.__name__}", view_func=view_func, methods=["POST"]
        )
    blueprint.add_url_rule(
        f"{prefix}/device-grants",
        endpoint=f"machine{_handle_device_grants.__name__}",
        view_func=_handle_device_grants,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/api/this-computer",
        endpoint=f"machine{_handle_this_computer.__name__}",
        view_func=_handle_this_computer,
        methods=["GET"],
    )
