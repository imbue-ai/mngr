"""/ui/api routes for what a window asks and tells this computer about the backup changes it composes.

A window that supplies a workspace's Imbue Cloud storage frees room in a full
plan by deleting a destroyed workspace's backup. Only this process knows which
of those backups it is downloading, so the window asks here before it deletes.

A window writes a workspace's verification flag through the workspace's own
route, and tells this computer once the workspace has answered: the flag this
computer keeps for the workspace may hold an older value queued while the
workspace was stopped, which would otherwise be written over the newer one.
"""

from flask import Blueprint
from flask import Response
from flask import request
from loguru import logger
from pydantic import ValidationError

from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.minds.desktop_client.backup_export import list_exports_in_flight
from imbue.minds.desktop_client.responses import make_json_error_response
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.desktop_client.ui_models import UiBackupExportsInFlight
from imbue.minds.desktop_client.ui_models import UiBackupVerificationWritten
from imbue.mngr.primitives import AgentId


def _handle_exports_in_flight() -> Response:
    """GET /ui/api/backups/exports-in-flight: the workspaces whose backup this computer is downloading."""
    if not is_ui_request_authenticated():
        return make_json_error_response("Not authenticated", status_code=401)
    answer = UiBackupExportsInFlight(workspace_ids=tuple(str(agent_id) for agent_id in list_exports_in_flight()))
    return Response(answer.model_dump_json(), status=200, mimetype="application/json")


def _handle_verification_written(agent_id: str) -> Response:
    """POST /ui/api/workspaces/<agent_id>/backup-verification/written: the flag the workspace now holds.

    Sent by a window after the workspace's own route took the flag. The value is
    kept as this computer's copy and nothing is left queued for the workspace.
    404 for a workspace this computer does not know, 400 for a body that is not
    ``{"is_enabled": <bool>}``, 503 for a build that keeps no such copy.
    """
    if not is_ui_request_authenticated():
        return make_json_error_response("Not authenticated", status_code=401)
    state = get_state()
    facts_cache = state.workspace_facts_cache
    if facts_cache is None:
        return make_json_error_response("Backups are not configured", status_code=503)
    try:
        parsed_id = AgentId(agent_id)
    except InvalidRandomIdError:
        return make_json_error_response("Unknown workspace", status_code=404)
    if parsed_id not in state.backend_resolver.list_known_workspace_ids():
        return make_json_error_response("Unknown workspace", status_code=404)
    body = request.get_json(silent=True, force=True)
    if not isinstance(body, dict):
        return make_json_error_response("Invalid JSON body", status_code=400)
    try:
        written = UiBackupVerificationWritten.model_validate(body)
    except ValidationError as e:
        logger.debug("Rejected a malformed backup-verification body: {}", e)
        return make_json_error_response("is_enabled is required and must be true or false.", status_code=400)
    facts_cache.record_written_backup_verification(parsed_id, is_enabled=written.is_enabled)
    return Response('{"ok": true}', status=200, mimetype="application/json")


def register_backup_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    blueprint.add_url_rule("/api/backups/exports-in-flight", view_func=_handle_exports_in_flight, methods=["GET"])
    blueprint.add_url_rule(
        "/api/workspaces/<agent_id>/backup-verification/written",
        view_func=_handle_verification_written,
        methods=["POST"],
    )
