"""/ui/api route behind the install page's "Add to a workspace".

``POST /ui/api/apps/install`` installs a published app into a workspace the user already has
and starts the chat whose ``install-app`` skill sets it up with them (``app_install.py``). The
other action of that page, a new workspace with the app in it, goes through the create front
door (``POST /api/v1/workspaces`` with ``app_git_url``).

The call blocks until the installer and the chat's create have finished, so the page holds
its "installing" state until there is a result to show; the server's thread pool absorbs the
blocking call.
"""

import json

from flask import Blueprint
from flask import Response
from flask import request
from loguru import logger
from pydantic import Field
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.app_install import AppAddition
from imbue.minds.desktop_client.app_install import AppInstallResult
from imbue.minds.desktop_client.app_install import AppSource
from imbue.minds.desktop_client.app_install import INSTALL_APP_SKILL_NAME
from imbue.minds.desktop_client.app_install import add_app_to_workspace
from imbue.minds.desktop_client.app_install import app_install_message
from imbue.minds.desktop_client.app_install import build_install_app_chat_message
from imbue.minds.desktop_client.app_install import parse_app_source
from imbue.minds.desktop_client.responses import make_json_error_response
from imbue.minds.desktop_client.skill_chat import SkillChatLaunchOutcome
from imbue.minds.desktop_client.skill_chat import generate_chat_name
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.errors import InvalidAppSourceError
from imbue.minds.utils.mngr_caller import get_default_mngr_caller
from imbue.mngr.primitives import AgentId

# The ``code`` of a refusal where the app is in the workspace (or waiting on its permission) but
# the chat that sets it up could not be started.
CHAT_NOT_STARTED_CODE = "CHAT_NOT_STARTED"


class AddAppToWorkspaceRequest(FrozenModel):
    """Body of POST /ui/api/apps/install."""

    workspace_agent_id: str = Field(description="The agent id of the workspace to install the app into")
    git_url: str = Field(description="The app repository's https URL")
    branch: str = Field(default="", description="The tag or branch to install; empty for the app's latest version")


class AddAppToWorkspaceResponse(FrozenModel):
    """The answer once the chat that sets the app up exists."""

    result: AppInstallResult = Field(description="INSTALLED, or NEEDS_GITHUB_ACCESS when the chat asks for it first")
    message: str = Field(description="A sentence saying what happened and what happens next")


def _chat_not_started_response(addition: AppAddition, app_source: AppSource) -> Response:
    """The refusal for an install whose chat did not start: what the install came to, and how to carry on by hand."""
    chat = addition.chat
    is_skill_missing = chat is not None and chat.outcome is SkillChatLaunchOutcome.UNSUPPORTED
    way_forward = (
        "This workspace must be updated before it can set apps up."
        if is_skill_missing
        else (
            "Imbue Studio couldn't start the chat that sets it up. Open the workspace and send "
            f"{build_install_app_chat_message(app_source)} in a chat to carry on."
        )
    )
    return make_json_error_response(
        f"{app_install_message(addition.install)} {way_forward}",
        409 if is_skill_missing else 502,
        detail=chat.failure_detail if chat is not None else "",
        code=CHAT_NOT_STARTED_CODE,
    )


def _handle_add_app_to_workspace() -> Response:
    """Install an app into a workspace the user has and start the chat that sets it up.

    200 once that chat exists: the app is installed, or the workspace lacks the GitHub
    permission to read it and the chat asks for it and installs the app itself. A workspace
    whose template has no installer is a 409 saying it must be updated first. Every other
    result is a 502 whose ``error`` says what the install came to, with the installer's own
    words under ``detail`` and its result as ``code``; nothing was started in the workspace.
    """
    if not is_ui_request_authenticated():
        return make_json_error_response("Not authenticated", 401)
    try:
        body = AddAppToWorkspaceRequest.model_validate(request.get_json(silent=True, force=True))
    except ValidationError as e:
        logger.debug("Rejected a malformed app install body: {}", e)
        return make_json_error_response("Invalid JSON body", 400)
    try:
        workspace_agent_id = AgentId(body.workspace_agent_id)
    except InvalidRandomIdError:
        return make_json_error_response("Imbue Studio can't tell which workspace this is.", 400)
    try:
        app_source = parse_app_source(body.git_url.strip(), body.branch.strip())
    except InvalidAppSourceError as e:
        return make_json_error_response(str(e), 400)
    state = get_state()
    if state.backend_resolver.get_agent_display_info(workspace_agent_id) is None:
        return make_json_error_response("That workspace isn't on this computer's list any more.", 404)
    addition = add_app_to_workspace(
        state.mngr_caller or get_default_mngr_caller(),
        build_agent_address(workspace_agent_id, state.backend_resolver),
        app_source,
        generate_chat_name(INSTALL_APP_SKILL_NAME),
    )
    if addition.chat is None:
        return make_json_error_response(
            app_install_message(addition.install),
            409 if addition.install.result is AppInstallResult.INSTALLER_MISSING else 502,
            detail=addition.install.detail,
            code=str(addition.install.result),
        )
    if not addition.is_chat_started:
        return _chat_not_started_response(addition, app_source)
    way_forward = (
        "A chat in the workspace is setting it up with you."
        if addition.install.result is AppInstallResult.INSTALLED
        else "A chat in the workspace is asking for that permission and will install the app."
    )
    response = AddAppToWorkspaceResponse(
        result=addition.install.result, message=f"{app_install_message(addition.install)} {way_forward}"
    )
    return Response(json.dumps(response.model_dump(mode="json")), mimetype="application/json")


def register_app_install_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    blueprint.add_url_rule("/api/apps/install", view_func=_handle_add_app_to_workspace, methods=["POST"])
