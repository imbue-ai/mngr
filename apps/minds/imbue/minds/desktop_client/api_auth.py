"""Shared auth + JSON-response helpers for the ``/api/v1`` surface.

Extracted from ``api_v1`` so that lower modules (``api_schema``, and the spectree
wiring in ``api_spec``) can depend on the auth decorator without importing the
handler module -- which would otherwise create an ``api_schema`` -> ``api_v1``
import cycle.
"""

import json
import os
from collections.abc import Callable
from functools import wraps
from typing import ParamSpec

from flask import Response
from flask import request

from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.minds.desktop_client.api_key_auth import is_request_authenticated
from imbue.minds.desktop_client.api_transport import is_local_trusted_environ
from imbue.minds.desktop_client.request_session import is_request_session_cookie_accepted
from imbue.minds.desktop_client.responses import make_response
from imbue.minds.desktop_client.state import get_state

_ViewParams = ParamSpec("_ViewParams")


def json_response(data: dict[str, object], status_code: int = 200) -> Response:
    return make_response(
        content=json.dumps(data),
        media_type="application/json",
        status_code=status_code,
    )


def json_error(message: str, status_code: int, code: str | None = None) -> Response:
    """An error body; ``code`` names the failure for a client that branches on it (the status alone is ambiguous)."""
    body: dict[str, object] = {"error": message}
    if code is not None:
        body["code"] = code
    return json_response(body, status_code=status_code)


def json_field_error(message: str, field: str, status_code: int = 400, code: str | None = None) -> Response:
    """A 400-style validation error that also names the offending form field.

    The browser create page reads the ``field`` key to render the message inline
    next to the right input; agents (the other caller of this route) simply
    ignore the extra key, so it stays backward compatible. ``code``, when given,
    names the failure like :func:`json_error` does.
    """
    body: dict[str, object] = {"error": message, "field": field}
    if code is not None:
        body["code"] = code
    return json_response(body, status_code=status_code)


def handle_invalid_random_id(error: InvalidRandomIdError) -> Response:
    """Map a malformed workspace/operation id in the URL path to a 400 instead of a 500.

    Every ``/workspaces/<id>`` route constructs an ``AgentId``/``CreateAttemptId`` from
    the raw path param up front; a malformed id raises ``InvalidRandomIdError``
    (a ``ValueError``). Registered blueprint-wide so that surfaces as a clean 400
    rather than an uncaught 500.
    """
    return json_error(f"Invalid id: {error}", 400)


def _is_cookie_authenticated() -> bool:
    """Whether the request carries a valid desktop-client session cookie.

    Accepts the cookie the bare-origin app's own session check accepts, so the
    browser UI can call these routes with its session cookie.
    """
    if os.getenv("SKIP_AUTH", "0") == "1":
        return True
    return is_request_session_cookie_accepted()


def _is_bearer_authenticated() -> bool:
    """Whether the request carries the central Imbue Studio API bearer key."""
    expected_key = get_state().minds_api_key
    return expected_key is not None and is_request_authenticated(request.headers.get("authorization"), expected_key)


def is_api_or_cookie_authenticated() -> bool:
    """Whether the request came over the local socket, carries the bearer key, or carries the session cookie."""
    return is_local_trusted_environ(request.environ) or _is_bearer_authenticated() or _is_cookie_authenticated()


def require_api_or_cookie_auth(view: Callable[_ViewParams, Response]) -> Callable[_ViewParams, Response]:
    """Allow the central bearer key (agents, via the gateway), the session cookie (the UI), or the local socket.

    The cross-workspace routes are reached by in-workspace agents (which
    present the gateway-injected bearer), by the desktop UI itself (which
    presents the session cookie), and by same-machine agents over the Unix
    socket, whose listener already verified the caller is this user (see
    ``api_transport``), so they accept any of the three.
    """

    @wraps(view)
    def wrapper(*args: _ViewParams.args, **kwargs: _ViewParams.kwargs) -> Response:
        if is_api_or_cookie_authenticated():
            return view(*args, **kwargs)
        return json_error("Not authenticated", 401)

    return wrapper


# CLEANUP: remove the two constants and the decorator below with the three routes the decorator guards
# (``_handle_backup_service_configure`` in api_v1.py says when).
WINDOW_ONLY_CODE = "WINDOW_ONLY"

BACKUPS_CHANGED_IN_WINDOW_MESSAGE = (
    "A workspace's backups are changed in Imbue Studio's window: turning them on or off, choosing where they "
    "go, and backup verification are done there by the workspace's owner, and are not available to an agent. "
    "Updating the backup service is."
)


def require_window_auth_for_backup_changes(view: Callable[_ViewParams, Response]) -> Callable[_ViewParams, Response]:
    """Allow the session cookie (the window) alone, and tell an agent that backups are changed in the window.

    For the backup operations the front end composes while a window is open,
    whose routes stay only for a workspace on a template the front end cannot
    compose them for and, for the verification flag, one the window could not
    reach. An agent, through the gateway or over the local socket,
    is answered 409 and not 403: it is authenticated and may hold a
    permission whose path matches the route, and the operation is one this
    API performs for the window alone.
    """

    @wraps(view)
    def wrapper(*args: _ViewParams.args, **kwargs: _ViewParams.kwargs) -> Response:
        if _is_cookie_authenticated():
            return view(*args, **kwargs)
        if is_local_trusted_environ(request.environ) or _is_bearer_authenticated():
            return json_error(BACKUPS_CHANGED_IN_WINDOW_MESSAGE, 409, code=WINDOW_ONLY_CODE)
        return json_error("Not authenticated", 401)

    return wrapper


AGENTS_ONLY_CODE = "agents_only"


def require_api_or_local_socket_auth(view: Callable[_ViewParams, Response]) -> Callable[_ViewParams, Response]:
    """Allow the central bearer key (agents, via the gateway) or the local socket, but never the session cookie.

    For a route only an agent has any business calling: the browser UI is
    refused outright (403, not 401, since the caller is authenticated and
    still not allowed), which keeps the route out of every browser-side
    reasoning about what a page could trigger.
    """

    @wraps(view)
    def wrapper(*args: _ViewParams.args, **kwargs: _ViewParams.kwargs) -> Response:
        if is_local_trusted_environ(request.environ) or _is_bearer_authenticated():
            return view(*args, **kwargs)
        if _is_cookie_authenticated():
            return json_error("This route is for agents; the browser UI may not call it", 403, code=AGENTS_ONLY_CODE)
        return json_error("Not authenticated", 401)

    return wrapper
