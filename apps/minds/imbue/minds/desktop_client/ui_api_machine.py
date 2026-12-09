"""/ui/api routes that answer the owner's operations for a machine that runs no doorway.

``/ui/api/workspaces/<workspace id>/machine/<operation path>`` takes the body
the doorway's route of the same path takes and answers the same shape, with the
same codes and statuses (specs/web-desktop-consolidation/phase_8_owner_operations.md,
section 4.9). The front end's machine client sends an operation here when the
workspace's machine names no doorway that serves it. What each operation does
is in :mod:`imbue.minds.desktop_client.latchkey.owner_operations`.

Two more routes under the same prefix have no route in a doorway: the browser
sign-in, which needs the computer the user sits at, and the route that ends it.
A request under the prefix that no route serves is refused as a doorway refuses
it: one sent with the wrong method, and one whose path names no operation.

A machine that cannot be reached, one a newer app set up, and a workspace whose
machine this app has not located are answered as the machine pass-through
answers them (:mod:`ui_api_passthrough`), so a page words one set of failures
whichever way its request went.
"""

# CLEANUP: delete the operations' routes in phase 14 of specs/web-desktop-consolidation/spec.md, once every
# machine runs a doorway that serves them; the sign-in's two routes stay.

import json
from collections.abc import Callable
from typing import Any
from typing import Final
from typing import TypeVar

from flask import Blueprint
from flask import Response
from flask import current_app
from flask import request
from loguru import logger
from pydantic import Field
from pydantic import JsonValue
from pydantic import StrictBool
from pydantic import ValidationError
from werkzeug.exceptions import HTTPException

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClientError
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClientNotInitializedError
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayInitializationError
from imbue.minds.desktop_client.latchkey.machine_access import MACHINE_NEWER_FAILURE
from imbue.minds.desktop_client.latchkey.machine_latchkey import WorkspaceMachineNewerError
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperationError
from imbue.minds.desktop_client.latchkey.machine_operations import PERMISSIONS_FORMAT_NEWER_FAILURE
from imbue.minds.desktop_client.latchkey.machine_state import MachineSnapshot
from imbue.minds.desktop_client.latchkey.owner_operations import OPERATION_ERROR_STATUS
from imbue.minds.desktop_client.latchkey.owner_operations import OperationContext
from imbue.minds.desktop_client.latchkey.owner_operations import OperationErrorCode
from imbue.minds.desktop_client.latchkey.owner_operations import OperationRefusedError
from imbue.minds.desktop_client.latchkey.owner_operations import ServiceLoginRequest
from imbue.minds.desktop_client.latchkey.owner_operations import WorkspaceUnknownError
from imbue.minds.desktop_client.latchkey.owner_operations import add_credentials
from imbue.minds.desktop_client.latchkey.owner_operations import check_credentials
from imbue.minds.desktop_client.latchkey.owner_operations import clear_credentials
from imbue.minds.desktop_client.latchkey.owner_operations import grant_permissions
from imbue.minds.desktop_client.latchkey.owner_operations import read_catalog
from imbue.minds.desktop_client.latchkey.owner_operations import read_snapshot
from imbue.minds.desktop_client.latchkey.owner_operations import register_service
from imbue.minds.desktop_client.latchkey.owner_operations import remove_service
from imbue.minds.desktop_client.latchkey.owner_operations import revoke_permissions
from imbue.minds.desktop_client.latchkey.owner_operations import toggle_permission
from imbue.minds.desktop_client.latchkey.permission_overview import PermissionOverviewError
from imbue.minds.desktop_client.latchkey.permission_toggles import PermissionToggleError
from imbue.minds.desktop_client.latchkey.sign_in import run_sign_in
from imbue.minds.desktop_client.responses import make_failure_response
from imbue.minds.desktop_client.responses import make_json_error_response
from imbue.minds.desktop_client.responses import make_response
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_api_passthrough import answer_for_machine_exchange_failure
from imbue.minds.desktop_client.ui_api_passthrough import not_authenticated_answer
from imbue.minds.desktop_client.ui_api_passthrough import workspace_not_located_answer
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.mngr.primitives import AgentId
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.core import SignInMethod
from imbue.mngr_latchkey.remote.errors import MachineOperationOwnedError
from imbue.mngr_latchkey.store import LatchkeyStoreError

_UNKNOWN_WORKSPACE_MESSAGE = "Unknown workspace"
_NOT_A_JSON_OBJECT_MESSAGE = "The body has to be one JSON object."

# The methods a request no route serves is answered for. One sent with any other is the framework's to answer.
_UNSERVED_METHODS: Final[tuple[str, ...]] = ("GET", "POST", "PUT", "PATCH", "DELETE")

# The largest body an operation takes, which is a doorway's bound: a request to a remote machine is one
# remote command, which carries less.
OPERATION_BODY_LIMIT_BYTES: Final[int] = 64 * 1024

BodyT = TypeVar("BodyT", bound=FrozenModel)

# What a route answers: a status and the JSON object that is its body.
OperationAnswer = tuple[int, dict[str, JsonValue]]


class OperationBody(FrozenModel):
    """The body of one operation. A member the operation does not take is refused, as a doorway refuses it."""


class _CredentialsAddBody(OperationBody):
    service: str = Field(min_length=1, description="The service the account is of")
    account: str = Field(description="The account's name; the unnamed default account is the empty string")
    values: dict[str, JsonValue] | None = Field(default=None, description="One value for each credential field")
    bundle: dict[str, JsonValue] | None = Field(default=None, description="A signed-in account, which a doorway takes")


class _ServiceAccountBody(OperationBody):
    service: str = Field(min_length=1, description="The service the account is of")
    account: str = Field(description="The account's name")


class _ServiceBody(OperationBody):
    service: str = Field(min_length=1, description="The service's name")


class _ServicesRegisterBody(OperationBody):
    domain: str = Field(description="The domain the service covers")
    scheme: str = Field(description="The scheme its requests are sent with")
    login: ServiceLoginRequest | None = Field(default=None, description="Its browser sign-in, when it has one")
    header: str | None = Field(default=None, description="The header a typed value is sent under")


class _PolicyGrantBody(OperationBody):
    scope: str = Field(min_length=1, description="The scope the grant is for")
    account: str = Field(description="The account the grant is gated on")
    permissions: tuple[str, ...] = Field(description="The permissions the account holds for the scope from now on")


class _PolicyToggleBody(OperationBody):
    scope: str = Field(min_length=1, description="The scope the permission is of")
    account: str = Field(description="The account the grant is gated on")
    permission: str = Field(min_length=1, description="The permission to turn on or off")
    is_enabled: StrictBool = Field(description="Whether the account holds the permission from now on")


class _SignInBody(OperationBody):
    service: str = Field(min_length=1, description="The service to sign in to")
    account: str | None = Field(description="The account to sign in again, or null for one the browser names")
    is_new_account: StrictBool = Field(description="Whether another account is being added to a service that has one")
    method: SignInMethod | None = Field(
        description="The way to sign in to the service in place of its own sign-in, or null for its own"
    )


def refusal_answer(error: OperationRefusedError) -> Response:
    """The answer to a refused operation: its code, a sentence, what latchkey said, and what the refusal carries."""
    body: dict[str, JsonValue] = {"code": str(error.code), "error": str(error), "detail": error.detail, **error.extra}
    return make_response(
        content=json.dumps(body), media_type="application/json", status_code=OPERATION_ERROR_STATUS[error.code]
    )


def _refusal(code: OperationErrorCode, message: str, detail: str | None = None) -> Response:
    return refusal_answer(OperationRefusedError(code, message, detail=detail))


def operation_context() -> OperationContext | None:
    """What an operation of the current request reaches this computer through; None in an app with no latchkey."""
    state = get_state()
    access = state.latchkey_access
    if access is None:
        return None
    return OperationContext(
        access=access,
        backend_resolver=state.backend_resolver,
        machine_operator=state.machine_operator,
        device_id=state.device_id,
        pending_requests=state.pending_requests,
    )


@pure
def _operation_owned_error_behind(error: MachineOperationError) -> MachineOperationOwnedError | None:
    """The refusal to push a change the machine's doorway makes that ``error`` was raised from, or None."""
    link: BaseException | None = error.__cause__
    while link is not None:
        if isinstance(link, MachineOperationOwnedError):
            return link
        link = link.__cause__
    return None


def _answer_for_machine_operation_failure(error: MachineOperationError) -> Response:
    owned = _operation_owned_error_behind(error)
    if owned is not None:
        # The page chose this backend by a status of the doorway that did not name the operation yet. The code
        # tells it to read the status again and send the operation there.
        # CLEANUP: delete with the guard that raises it, in phase 14 of specs/web-desktop-consolidation/spec.md.
        return _refusal(
            OperationErrorCode.OPERATION_OWNED_BY_MACHINE,
            "The machine's doorway makes this change, through an operation it names.",
            detail=str(owned),
        )
    if error.explained_failure == PERMISSIONS_FORMAT_NEWER_FAILURE:
        return _refusal(
            OperationErrorCode.POLICY_FORMAT_NEWER,
            "The machine's policy is in a newer format than this app writes.",
            detail=str(error),
        )
    return answer_for_machine_exchange_failure(error)


def run_machine_route(agent_id: str, operation: Callable[[OperationContext], OperationAnswer]) -> Response:
    """Answer one request about a workspace's machine: who may send it, what it is answered, and how a failure reads."""
    if not is_ui_request_authenticated():
        return not_authenticated_answer()
    try:
        AgentId(agent_id)
    except InvalidRandomIdError:
        return make_json_error_response(_UNKNOWN_WORKSPACE_MESSAGE, 404)
    context = operation_context()
    if context is None:
        return _refusal(OperationErrorCode.STORE_UNAVAILABLE, "Latchkey is not set up on this app.")
    try:
        status_code, body = operation(context)
    except OperationRefusedError as e:
        return refusal_answer(e)
    except WorkspaceUnknownError as e:
        return workspace_not_located_answer(detail=str(e))
    except WorkspaceMachineNewerError as e:
        return make_failure_response(MACHINE_NEWER_FAILURE, 502, str(e))
    except MachineOperationError as e:
        return _answer_for_machine_operation_failure(e)
    except (LatchkeyGatewayInitializationError, LatchkeyGatewayClientNotInitializedError) as e:
        # This computer's gateway never came up: nothing a retry in a moment fixes, so the page offers the restart.
        logger.warning("The permission service is not running, for workspace {}: {}", agent_id, e)
        return _refusal(
            OperationErrorCode.PERMISSION_SERVICE_NOT_RUNNING,
            "This computer's permission service is not running.",
            detail=str(e),
        )
    except (LatchkeyGatewayClientError, LatchkeyStoreError, PermissionOverviewError, PermissionToggleError) as e:
        logger.warning("Could not use the store of workspace {}: {}", agent_id, e)
        return _refusal(OperationErrorCode.STORE_UNAVAILABLE, "The machine's store cannot be used.", detail=str(e))
    except LatchkeyError as e:
        logger.warning("Latchkey failed an operation for workspace {}: {}", agent_id, e)
        return _refusal(OperationErrorCode.INTERNAL_ERROR, "The operation failed.", detail=str(e))
    return make_response(content=json.dumps(body), media_type="application/json", status_code=status_code)


def _body_too_large_refusal() -> OperationRefusedError:
    return OperationRefusedError(
        OperationErrorCode.BAD_REQUEST,
        f"The request's body is larger than the {OPERATION_BODY_LIMIT_BYTES} bytes an operation takes.",
    )


def _read_operation_body() -> bytes:
    """The current request's body.

    It is read through the request's own cache and never from its stream: the
    gate that runs before every handler (``shared_with_me_gate``) has parsed
    the body by then, and a stream is read once.

    Raises:
        OperationRefusedError: when the body is larger than an operation takes.
    """
    declared_length = request.content_length
    if declared_length is not None and declared_length > OPERATION_BODY_LIMIT_BYTES:
        raise _body_too_large_refusal()
    body = request.get_data()
    if len(body) > OPERATION_BODY_LIMIT_BYTES:
        raise _body_too_large_refusal()
    return body


def parse_operation_body(body_class: type[BodyT]) -> BodyT:
    """The current request's body as ``body_class``.

    Raises:
        OperationRefusedError: when the body is not the JSON object the operation takes.
    """
    try:
        raw_body: Any = json.loads(_read_operation_body())
    except ValueError:
        raise OperationRefusedError(OperationErrorCode.BAD_REQUEST, _NOT_A_JSON_OBJECT_MESSAGE) from None
    if not isinstance(raw_body, dict):
        raise OperationRefusedError(OperationErrorCode.BAD_REQUEST, _NOT_A_JSON_OBJECT_MESSAGE)
    try:
        return body_class.model_validate(raw_body)
    except ValidationError as e:
        # A body may hold credentials, so only the fields at fault are named.
        fields = ", ".join(sorted({".".join(str(part) for part in error["loc"]) for error in e.errors()}))
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, f"The body is not what this operation takes: {fields}."
        ) from None


def snapshot_answer(snapshot: MachineSnapshot) -> OperationAnswer:
    """What an operation that changes state answers: the snapshot it left."""
    return 200, {"snapshot": snapshot.model_dump(mode="json")}


def _handle_snapshot(agent_id: str) -> Response:
    return run_machine_route(agent_id, lambda context: (200, read_snapshot(context, agent_id).model_dump(mode="json")))


def _handle_catalog(agent_id: str) -> Response:
    return run_machine_route(agent_id, lambda context: (200, read_catalog(context, agent_id).model_dump(mode="json")))


def _add_credentials(context: OperationContext, agent_id: str) -> OperationAnswer:
    body = parse_operation_body(_CredentialsAddBody)
    if (body.values is None) == (body.bundle is None):
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, "A request names exactly one of the values and the bundle."
        )
    if body.values is None:
        raise OperationRefusedError(
            OperationErrorCode.BAD_REQUEST, "A machine that runs no doorway takes typed values, and no bundle."
        )
    return snapshot_answer(add_credentials(context, agent_id, body.service, body.account, body.values))


def _handle_credentials_add(agent_id: str) -> Response:
    return run_machine_route(agent_id, lambda context: _add_credentials(context, agent_id))


def _clear_credentials(context: OperationContext, agent_id: str) -> OperationAnswer:
    body = parse_operation_body(_ServiceAccountBody)
    return snapshot_answer(clear_credentials(context, agent_id, body.service, body.account))


def _handle_credentials_clear(agent_id: str) -> Response:
    return run_machine_route(agent_id, lambda context: _clear_credentials(context, agent_id))


def _check_credentials(context: OperationContext, agent_id: str) -> OperationAnswer:
    body = parse_operation_body(_ServiceBody)
    checks = check_credentials(context, agent_id, body.service)
    return 200, {"accounts": [check.model_dump(mode="json") for check in checks]}


def _handle_credentials_check(agent_id: str) -> Response:
    return run_machine_route(agent_id, lambda context: _check_credentials(context, agent_id))


def _register_service(context: OperationContext, agent_id: str) -> OperationAnswer:
    body = parse_operation_body(_ServicesRegisterBody)
    snapshot, service_name = register_service(context, agent_id, body.domain, body.scheme, body.login, body.header)
    return 200, {"snapshot": snapshot.model_dump(mode="json"), "service": service_name}


def _handle_services_register(agent_id: str) -> Response:
    return run_machine_route(agent_id, lambda context: _register_service(context, agent_id))


def _remove_service(context: OperationContext, agent_id: str) -> OperationAnswer:
    body = parse_operation_body(_ServiceBody)
    return snapshot_answer(remove_service(context, agent_id, body.service))


def _handle_services_remove(agent_id: str) -> Response:
    return run_machine_route(agent_id, lambda context: _remove_service(context, agent_id))


def _grant_permissions(context: OperationContext, agent_id: str) -> OperationAnswer:
    body = parse_operation_body(_PolicyGrantBody)
    return snapshot_answer(grant_permissions(context, agent_id, body.scope, body.account, body.permissions))


def _handle_policy_grant(agent_id: str) -> Response:
    return run_machine_route(agent_id, lambda context: _grant_permissions(context, agent_id))


def _toggle_permission(context: OperationContext, agent_id: str) -> OperationAnswer:
    body = parse_operation_body(_PolicyToggleBody)
    return snapshot_answer(
        toggle_permission(context, agent_id, body.scope, body.account, body.permission, body.is_enabled)
    )


def _handle_policy_toggle(agent_id: str) -> Response:
    return run_machine_route(agent_id, lambda context: _toggle_permission(context, agent_id))


def _revoke_permissions(context: OperationContext, agent_id: str) -> OperationAnswer:
    body = parse_operation_body(_ServiceAccountBody)
    return snapshot_answer(revoke_permissions(context, agent_id, body.service, body.account))


def _handle_policy_revoke(agent_id: str) -> Response:
    return run_machine_route(agent_id, lambda context: _revoke_permissions(context, agent_id))


def _sign_in(context: OperationContext, agent_id: str) -> OperationAnswer:
    body = parse_operation_body(_SignInBody)
    answer = run_sign_in(
        context,
        get_state().sign_ins,
        agent_id,
        body.service,
        body.account,
        body.is_new_account,
        body.method,
    )
    return answer.status_code, answer.body


def _handle_sign_in(agent_id: str) -> Response:
    """POST .../machine/credentials/sign-in: one request that answers when the sign-in has ended."""
    return run_machine_route(agent_id, lambda context: _sign_in(context, agent_id))


def _cancel_sign_in(agent_id: str) -> OperationAnswer:
    get_state().sign_ins.cancel(agent_id)
    return 200, {}


def _handle_sign_in_cancel(agent_id: str) -> Response:
    """POST .../machine/credentials/sign-in/cancel: end the sign-in the workspace has running."""
    return run_machine_route(agent_id, lambda context: _cancel_sign_in(agent_id))


def _method_current_path_is_served_with() -> str | None:
    """The method some other route serves the current request's path with, or None when no route serves the path."""
    adapter = current_app.create_url_adapter(request)
    if adapter is None:
        return None
    for method in _UNSERVED_METHODS:
        try:
            endpoint, _arguments = adapter.match(method=method)
        except HTTPException:
            continue
        if endpoint != request.endpoint:
            return method
    return None


def _handle_unserved(agent_id: str, operation_path: str) -> Response:
    """Any request under the machine prefix that no other route serves: refused as a doorway refuses it."""
    if not is_ui_request_authenticated():
        return not_authenticated_answer()
    served_method = _method_current_path_is_served_with()
    if served_method is not None:
        return _refusal(OperationErrorCode.BAD_REQUEST, f"'{operation_path}' is sent with {served_method}.")
    return _refusal(OperationErrorCode.NOT_FOUND, f"Nothing is served at '{operation_path}'.")


def register_machine_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    prefix = "/api/workspaces/<agent_id>/machine"
    blueprint.add_url_rule(
        f"{prefix}/snapshot",
        endpoint=f"machine{_handle_snapshot.__name__}",
        view_func=_handle_snapshot,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        f"{prefix}/catalog", endpoint=f"machine{_handle_catalog.__name__}", view_func=_handle_catalog, methods=["GET"]
    )
    for path, view_func in (
        ("credentials/add", _handle_credentials_add),
        ("credentials/clear", _handle_credentials_clear),
        ("credentials/check", _handle_credentials_check),
        ("credentials/sign-in", _handle_sign_in),
        ("credentials/sign-in/cancel", _handle_sign_in_cancel),
        ("services/register", _handle_services_register),
        ("services/remove", _handle_services_remove),
        ("policy/grant", _handle_policy_grant),
        ("policy/toggle", _handle_policy_toggle),
        ("policy/revoke", _handle_policy_revoke),
    ):
        blueprint.add_url_rule(
            f"{prefix}/{path}", endpoint=f"machine{view_func.__name__}", view_func=view_func, methods=["POST"]
        )
    # A rule that ends in a path matches after every rule that names its path, whichever module registers it,
    # so this answers only what no route under the prefix serves.
    blueprint.add_url_rule(
        f"{prefix}/<path:operation_path>",
        endpoint=f"machine{_handle_unserved.__name__}",
        view_func=_handle_unserved,
        methods=list(_UNSERVED_METHODS),
    )
