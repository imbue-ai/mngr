"""/ui/api routes for keeping a shared folder in sync with a workspace's machine.

Routes under ``/api/workspaces/<agent_id>/folder-syncs``: ``toggle`` turns
syncing on or off, ``retry`` brings a failed sync up again, ``discard-copy``
deletes a copy the machine set aside, ``census`` says how much a folder holds
before the user syncs it, and a ``GET`` on the collection answers
how each folder's sync stands. None of them touches latchkey's credentials or
the workspace's machine. The folder is already shared -- these only decide
whether a copy of it is kept level with the machine, by starting or stopping
an ``mngr pair`` subprocess (see :mod:`folder_sync`), and the sync is this
computer's own subprocess, so its state is known here. Every one of them
answers the same rows, so a page adopts one shape whatever it just changed:
a row for each folder that has a sync, and one for each shared path the
request names in its query (``shared_path``, once for each) that has none,
which is how a page learns whether that path could be synced.

Two facts about a sync are really facts about the grant that shares the
folder: which way changes travel is the access said again, and changing the
access carries a running sync onto it. The functions that read them live here,
and the routes that change a grant call them.
"""

import json
from collections.abc import Iterable
from pathlib import Path

from flask import Blueprint
from flask import Response
from flask import request
from loguru import logger
from pydantic import ValidationError

from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.folder_sync import FolderSyncManager
from imbue.minds.desktop_client.folder_sync import FolderSyncSpec
from imbue.minds.desktop_client.folder_sync import FolderSyncStatus
from imbue.minds.desktop_client.folder_sync import WORKSPACE_INACTIVE_SYNC_DIRECTORY
from imbue.minds.desktop_client.folder_sync import WORKSPACE_SYNC_DIRECTORY
from imbue.minds.desktop_client.folder_sync_census import CENSUS_MAX_FILES
from imbue.minds.desktop_client.folder_sync_census import CENSUS_MAX_SECONDS
from imbue.minds.desktop_client.folder_sync_census import describe_folder_census
from imbue.minds.desktop_client.folder_sync_census import take_folder_census
from imbue.minds.desktop_client.folder_sync_room import describe_low_workspace_room
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncActivity
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncConflict
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncDirection
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncState
from imbue.minds.desktop_client.folder_sync_store import FolderSyncRecord
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClientError
from imbue.minds.desktop_client.latchkey.permission_overview import SELF_SCOPE
from imbue.minds.desktop_client.latchkey.permission_overview import resolve_workspace_host_id
from imbue.minds.desktop_client.responses import json_response
from imbue.minds.desktop_client.responses import make_json_error_response
from imbue.minds.desktop_client.responses import make_newer_workspace_response
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.desktop_client.ui_models import UiFolderSyncCensus
from imbue.minds.desktop_client.ui_models import UiFolderSyncDiscardCopyRequest
from imbue.minds.desktop_client.ui_models import UiFolderSyncRetryRequest
from imbue.minds.desktop_client.ui_models import UiFolderSyncRow
from imbue.minds.desktop_client.ui_models import UiFolderSyncToggleRequest
from imbue.minds.desktop_client.ui_models import UiFolderSyncs
from imbue.minds.desktop_client.ui_models import UiPathSync
from imbue.minds.desktop_client.workspace_routes import is_workspace_too_new
from imbue.minds.errors import FolderSyncError
from imbue.minds.errors import FolderSyncRecordMissingError
from imbue.mngr.primitives import AgentId
from imbue.mngr_latchkey.file_sharing import FileSharingAccess
from imbue.mngr_latchkey.file_sharing import parse_file_sharing_permission
from imbue.mngr_latchkey.file_sharing import parse_legacy_file_sharing_permission
from imbue.mngr_latchkey.store import permissions_path_for_host


@pure
def _widest_access_by_shared_path(granted_permissions: Iterable[str], device_id: str) -> dict[str, FileSharingAccess]:
    """The access each path of this computer is shared at, read off the granted ``minds-file-server-*`` names.

    A path can be held at both access modes at once, and WRITE already implies
    READ, so the wider of the two wins. A grant that names another computer
    shares a path of that computer, whatever the path, and is left out: the
    policy of a machine that keeps every computer's grants holds those too.
    """
    access_by_path: dict[str, FileSharingAccess] = {}
    for permission in granted_permissions:
        device_scoped_grant = parse_file_sharing_permission(permission)
        if device_scoped_grant is not None and device_scoped_grant.device_id != device_id:
            continue
        # CLEANUP: read device-scoped names only once no policy carries a device-less file-sharing
        # grant, i.e. once a permissions migration has deleted them.
        grant = device_scoped_grant or parse_legacy_file_sharing_permission(permission)
        if grant is None:
            continue
        if grant.access == FileSharingAccess.WRITE or grant.path not in access_by_path:
            access_by_path[grant.path] = grant.access
    return access_by_path


def workspace_sync_path_label(spec: FolderSyncSpec) -> str:
    """Where a sync's copy lives on the machine, written from its home directory."""
    return f"~/{WORKSPACE_SYNC_DIRECTORY}/{spec.workspace_path}"


def ui_path_sync(status: FolderSyncStatus, activity: FolderSyncActivity) -> UiPathSync:
    """The sync half of a row for a folder whose sync process still exists.

    ``activity`` is where the user asked the folder to end up, which is not
    always where it is: a folder on its way out still has a running process for
    a moment, and the radio must follow the click rather than flick back to the
    state the folder has not left yet.
    """
    return UiPathSync(
        activity=activity,
        state=status.state,
        message=status.message,
        direction=status.spec.direction,
        conflict=status.spec.conflict,
        is_local_deletion_blocked=status.spec.is_local_deletion_blocked,
        workspace_path=workspace_sync_path_label(status.spec),
        bytes_done=status.bytes_done,
        bytes_total=status.bytes_total,
        notice=status.notice,
    )


def ui_remembered_sync(record: FolderSyncRecord, device_id: str) -> UiPathSync:
    """The sync half of a row for a folder that was synced and is not now.

    ``state`` is STOPPED because no process is running; what the pane actually
    reads is ``activity``, which says whether the machine is still holding the
    copy. The path is reported for an INACTIVE copy so the user can find it,
    and left empty for a discarded one, where there is nothing to find.
    """
    workspace_path = f"{device_id}/{record.local_path.lstrip('/')}"
    is_set_aside = record.activity == FolderSyncActivity.INACTIVE
    return UiPathSync(
        activity=record.activity,
        state=FolderSyncState.STOPPED,
        message="",
        direction=record.direction,
        conflict=record.conflict,
        is_local_deletion_blocked=record.is_local_deletion_blocked,
        workspace_path=(f"~/{WORKSPACE_INACTIVE_SYNC_DIRECTORY}/{workspace_path}" if is_set_aside else ""),
    )


def with_restore_failure(sync: UiPathSync, failure: str) -> UiPathSync:
    """Report a sync that could not be brought back at launch as the failure it is."""
    if not failure or sync.state != FolderSyncState.STOPPED:
        return sync
    return sync.model_copy_update(
        to_update(sync.field_ref().state, FolderSyncState.FAILED),
        to_update(sync.field_ref().message, failure),
    )


def sync_overlap_warning(manager: FolderSyncManager | None, path: str, agent_id: str) -> str:
    """What to say about another workspace already syncing this folder, or one around it.

    Allowed, so this is a warning rather than a refusal: the copies live under
    different machines' home directories and cannot collide. What the user
    cannot see from this pane is the cost -- the same bytes cross the network
    once per workspace -- or that each row's clash rule settles only its own
    pairing, so with several in play the result depends on which sync reaches a
    change first.
    """
    if manager is None:
        return ""
    overlapping = manager.overlapping_paths_in_other_workspaces(path, agent_id)
    if not overlapping:
        return ""
    if overlapping == (path,):
        subject = "This folder is also synced with another workspace."
    else:
        subject = "A folder that overlaps this one is also synced with another workspace."
    return (
        f"{subject} That works, but it means more network use, and when the same file is changed "
        "in two places at once the result may be unpredictable."
    )


def sync_direction_for(agent_id: str, path: str) -> FolderSyncDirection:
    """Which way a folder's changes travel, from the access its agent was granted.

    Not a separate choice, because it would be the same choice twice. Read means
    the agent may look at the folder, so changes travel from this computer to
    the workspace; read and write means it may change the folder too, so they
    travel both ways. Deriving it here rather than taking it from the request is
    what keeps the two from disagreeing -- including when the access is changed
    on a folder that is already syncing.

    Defaults to the narrower direction for a path with no grant to read.
    """
    state = get_state()
    access = state.latchkey_access
    host_id = resolve_workspace_host_id(state.backend_resolver, agent_id)
    if access is None or host_id is None:
        return FolderSyncDirection.TO_WORKSPACE
    try:
        config = access.gateway_client.get_permissions_config(
            permissions_path_for_host(access.latchkey.plugin_data_dir, host_id)
        )
    except LatchkeyGatewayClientError as e:
        logger.warning("Could not read the access {} is shared with; syncing it one way: {}", path, e)
        return FolderSyncDirection.TO_WORKSPACE
    granted = (permission for rule in config.rules for permission in rule.get(SELF_SCOPE, []))
    if _widest_access_by_shared_path(granted, state.device_id).get(path) == FileSharingAccess.WRITE:
        return FolderSyncDirection.BOTH
    return FolderSyncDirection.TO_WORKSPACE


def start_shared_path_sync(
    manager: FolderSyncManager,
    agent_id: str,
    path: str,
    conflict: FolderSyncConflict,
    is_local_deletion_blocked: bool | None = None,
) -> FolderSyncStatus:
    """Start keeping a shared folder synced, travelling the way its grant dictates.

    The one entry point for turning a sync on, whether from the pane's checkbox
    or from approving an agent's request, so both derive the direction from
    the access the same way. ``is_local_deletion_blocked`` of None keeps what
    the folder was last asked for. Raises :class:`FolderSyncError` for what
    :meth:`FolderSyncManager.start` refuses.
    """
    return manager.start(
        agent_id=agent_id,
        raw_local_path=path,
        direction=sync_direction_for(agent_id, path),
        conflict=conflict,
        is_local_deletion_blocked=(
            manager.desired_local_deletion_blocked_for(agent_id, path)
            if is_local_deletion_blocked is None
            else is_local_deletion_blocked
        ),
    )


def _require_folder_sync_manager() -> Response | FolderSyncManager:
    """The manager, or the 503 the route answers with when this build has none."""
    manager = get_state().folder_sync_manager
    if manager is None:
        return make_json_error_response("Keeping a shared path in sync is unavailable in this build.", status_code=503)
    return manager


def _shared_paths_named_by_request() -> tuple[str, ...]:
    """The shared paths the page shows, which the current request names in its query, once for each."""
    return tuple(request.args.getlist("shared_path"))


def _with_in_flight(row: UiFolderSyncRow, manager: FolderSyncManager, agent_id: str) -> UiFolderSyncRow:
    """Overlay what a sync is in the middle of, which outranks its settled state."""
    in_flight = manager.in_flight_state_for(agent_id, row.path)
    if row.sync is None or in_flight is None:
        return row
    return row.model_copy_update(
        to_update(row.field_ref().sync, row.sync.model_copy_update(to_update(row.sync.field_ref().state, in_flight)))
    )


def _handle_path_sync(agent_id: str) -> Response:
    """POST .../folder-syncs/toggle: turn syncing on or off for one shared folder.

    A flip like the toggles above it, and answered the same way -- with the
    refreshed view -- so the pane renders one payload however it changed. It
    does not touch latchkey: the path is already shared, and this only decides
    whether a copy of it is kept level with the machine.
    """
    if not is_ui_request_authenticated():
        return make_json_error_response("Not authenticated", 401)
    try:
        AgentId(agent_id)
    except InvalidRandomIdError:
        return make_json_error_response("Unknown workspace", 404)
    body = request.get_json(silent=True, force=True)
    if not isinstance(body, dict):
        return make_json_error_response("Invalid JSON body", 400)
    try:
        sync_request = UiFolderSyncToggleRequest.model_validate(body)
    except ValidationError as e:
        logger.debug("Rejected a malformed folder-sync toggle body: {}", e)
        return make_json_error_response(
            "path and enabled are required, and conflict must be a known value.", status_code=400
        )
    manager = _require_folder_sync_manager()
    if isinstance(manager, Response):
        return manager
    # Turning a sync off is never refused: it stops this computer writing into the workspace, and the manager
    # leaves the copy inside a workspace that is too new where it is.
    if sync_request.enabled and is_workspace_too_new(get_state().workspace_routes_client, AgentId(agent_id)):
        return make_newer_workspace_response()
    try:
        if sync_request.enabled:
            start_shared_path_sync(
                manager, agent_id, sync_request.path, sync_request.conflict, sync_request.is_local_deletion_blocked
            )
        else:
            # Stopping sets the machine's copy aside and leaves the row saying
            # so, which is what the Delete-copy button acts on; only the
            # running process is dropped from the in-memory list.
            manager.stop(agent_id, sync_request.path)
            manager.forget(agent_id, sync_request.path)
    except FolderSyncError as e:
        return make_json_error_response(str(e), status_code=400)
    return json_response(_folder_syncs_answer(manager, agent_id, _shared_paths_named_by_request()))


def _handle_folder_syncs(agent_id: str) -> Response:
    """GET .../folder-syncs: how each folder's sync stands, and nothing else.

    What a page polls while a sync is running. Everything it answers with is
    already in this process: a running sync reports itself through its
    ``mngr pair`` subprocess, and a stopped one is remembered on disk.
    """
    if not is_ui_request_authenticated():
        return make_json_error_response("Not authenticated", 401)
    try:
        AgentId(agent_id)
    except InvalidRandomIdError:
        return make_json_error_response("Unknown workspace", 404)
    manager = get_state().folder_sync_manager
    if manager is None:
        return json_response(UiFolderSyncs(), 200)
    return json_response(_folder_syncs_answer(manager, agent_id, _shared_paths_named_by_request()), 200)


def _folder_syncs_answer(
    manager: FolderSyncManager,
    agent_id: str,
    # Shared paths to answer a row for whether or not they have a sync.
    shared_paths: tuple[str, ...],
) -> UiFolderSyncs:
    synced_rows = folder_sync_rows(manager, agent_id)
    synced_paths = frozenset(row.path for row in synced_rows)
    never_synced_rows = tuple(
        UiFolderSyncRow(
            path=path,
            overlap_warning=sync_overlap_warning(manager, path, agent_id),
            sync_unavailable_reason=manager.reason_sync_is_unavailable(agent_id, path),
        )
        for path in dict.fromkeys(shared_paths)
        if path not in synced_paths
    )
    return UiFolderSyncs(rows=synced_rows + never_synced_rows, is_sync_supported=True)


def folder_sync_rows(manager: FolderSyncManager, agent_id: str) -> tuple[UiFolderSyncRow, ...]:
    """The sync half of every row of one workspace, from this process alone.

    What is remembered on disk, overridden by a sync that is running, overlaid
    with what one is in the middle of -- and a remembered sync that could not
    be brought back at launch reads as the failure it is, as it does in the
    full permissions view. ``agent_id`` is the workspace's primary agent,
    which is what every sync is filed under.
    """
    rows = tuple(
        UiFolderSyncRow(
            path=record.local_path,
            sync=ui_remembered_sync(record, manager.device_id),
            overlap_warning=sync_overlap_warning(manager, record.local_path, agent_id),
        )
        for record in manager.remembered_for_agent(agent_id)
    )
    # A running sync is the live answer, and overrides what was remembered.
    live = {
        status.spec.local_path: ui_path_sync(
            status, manager.desired_activity_for(agent_id, status.spec.local_path) or FolderSyncActivity.ACTIVE
        )
        for status in manager.list_for_agent(agent_id)
    }
    merged: list[UiFolderSyncRow] = []
    for row in rows:
        sync = live.pop(row.path, None) or row.sync
        if sync is not None and sync.activity == FolderSyncActivity.ACTIVE:
            sync = with_restore_failure(sync, manager.restore_failure_for(agent_id, row.path))
        merged.append(
            _with_in_flight(
                UiFolderSyncRow(
                    path=row.path,
                    sync=sync,
                    overlap_warning=row.overlap_warning,
                    sync_unavailable_reason=manager.reason_sync_is_unavailable(agent_id, row.path),
                ),
                manager,
                agent_id,
            )
        )
    for path, sync in live.items():
        merged.append(
            _with_in_flight(
                UiFolderSyncRow(
                    path=path,
                    sync=sync,
                    overlap_warning=sync_overlap_warning(manager, path, agent_id),
                    sync_unavailable_reason=manager.reason_sync_is_unavailable(agent_id, path),
                ),
                manager,
                agent_id,
            )
        )
    return tuple(merged)


def _handle_path_copy_discard(agent_id: str) -> Response:
    """POST .../folder-syncs/discard-copy: delete a set-aside copy for good.

    Only ever offered for a folder whose sync is off, and only once the pane
    can show that a copy is being kept -- deleting files is not something to
    fold into turning a switch off. Answered with the refreshed view, like
    every other write here.
    """
    if not is_ui_request_authenticated():
        return make_json_error_response("Not authenticated", 401)
    try:
        AgentId(agent_id)
    except InvalidRandomIdError:
        return make_json_error_response("Unknown workspace", 404)
    body = request.get_json(silent=True, force=True)
    if not isinstance(body, dict):
        return make_json_error_response("Invalid JSON body", 400)
    try:
        discard_request = UiFolderSyncDiscardCopyRequest.model_validate(body)
    except ValidationError as e:
        logger.debug("Rejected a malformed discard-copy body: {}", e)
        return make_json_error_response("path is required.", status_code=400)
    manager = _require_folder_sync_manager()
    if isinstance(manager, Response):
        return manager
    if is_workspace_too_new(get_state().workspace_routes_client, AgentId(agent_id)):
        return make_newer_workspace_response()
    try:
        manager.discard_copy(agent_id, discard_request.path)
    except FolderSyncError as e:
        return make_json_error_response(str(e), status_code=400)
    return json_response(_folder_syncs_answer(manager, agent_id, _shared_paths_named_by_request()))


def _handle_folder_sync_retry(agent_id: str) -> Response:
    """POST .../folder-syncs/retry: bring a failed sync up again.

    Its own route rather than a second meaning for ``toggle``: the checkbox is
    already on, so there is no flip to send, and a toggle that meant "on, and I
    mean it this time" would be a different request wearing the same name.
    """
    if not is_ui_request_authenticated():
        return make_json_error_response("Not authenticated", 401)
    try:
        AgentId(agent_id)
    except InvalidRandomIdError:
        return make_json_error_response("Unknown workspace", 404)
    body = request.get_json(silent=True, force=True)
    if not isinstance(body, dict):
        return make_json_error_response("Invalid JSON body", 400)
    try:
        retry_request = UiFolderSyncRetryRequest.model_validate(body)
    except ValidationError as e:
        logger.debug("Rejected a malformed folder-sync retry body: {}", e)
        return make_json_error_response("path is required.", status_code=400)
    manager = _require_folder_sync_manager()
    if isinstance(manager, Response):
        return manager
    if is_workspace_too_new(get_state().workspace_routes_client, AgentId(agent_id)):
        return make_newer_workspace_response()
    try:
        manager.retry(agent_id, retry_request.path)
    except FolderSyncRecordMissingError as e:
        # The pane offers the sync switch instead of a retry that cannot work.
        return Response(
            json.dumps({"error": str(e), "reason": "NO_SYNC_RECORD"}), status=409, mimetype="application/json"
        )
    except FolderSyncError as e:
        return make_json_error_response(str(e), status_code=400)
    return json_response(_folder_syncs_answer(manager, agent_id, _shared_paths_named_by_request()))


def _handle_folder_sync_census(agent_id: str) -> Response:
    """GET .../folder-syncs/census?path=: how much a folder holds, for the confirmation before syncing it.

    Counts this computer's side with a bounded walk, so a folder too big to count
    in a few seconds answers with a lower bound rather than a wait, then asks the
    workspace how much room it has, to warn when the sync would nearly fill it.
    """
    if not is_ui_request_authenticated():
        return make_json_error_response("Not authenticated", 401)
    try:
        AgentId(agent_id)
    except InvalidRandomIdError:
        return make_json_error_response("Unknown workspace", 404)
    folder = Path(request.args.get("path", ""))
    if not folder.is_absolute() or not folder.is_dir():
        return make_json_error_response("path must be an absolute path to a folder.", status_code=400)
    census = take_folder_census(folder, CENSUS_MAX_FILES, CENSUS_MAX_SECONDS)
    if census is None:
        return json_response(UiFolderSyncCensus(summary=""), 200)
    room_warning = ""
    manager = get_state().folder_sync_manager
    room = None if manager is None else manager.measure_workspace_room(agent_id, str(folder))
    if room is not None:
        room_warning = describe_low_workspace_room(census.total_bytes, not census.is_complete, room) or ""
    return json_response(UiFolderSyncCensus(summary=describe_folder_census(census), room_warning=room_warning), 200)


def register_folder_sync_routes(blueprint: Blueprint) -> None:
    """Register the folder-sync routes on the shared /ui blueprint."""
    blueprint.add_url_rule(
        "/api/workspaces/<agent_id>/folder-syncs",
        view_func=_handle_folder_syncs,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/api/workspaces/<agent_id>/folder-syncs/census",
        view_func=_handle_folder_sync_census,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/api/workspaces/<agent_id>/folder-syncs/toggle",
        view_func=_handle_path_sync,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/api/workspaces/<agent_id>/folder-syncs/retry",
        view_func=_handle_folder_sync_retry,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/api/workspaces/<agent_id>/folder-syncs/discard-copy",
        view_func=_handle_path_copy_discard,
        methods=["POST"],
    )
