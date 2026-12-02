"""Flask response factories mirroring the FastAPI response constructors.

These keep the desktop client's many handler return sites terse and
behavior-compatible after the FastAPI -> Flask migration: ``make_response``
mirrors ``fastapi.Response`` (defaulting to ``text/plain``), ``make_html_response``
mirrors ``HTMLResponse``, etc. Streaming responses are wrapped in
``stream_with_context`` so the request/app context stays alive while the
generator is consumed (the SSE handlers read ``request`` / ``current_app``
mid-stream).
"""

import json
from collections.abc import Iterator
from collections.abc import Mapping
from pathlib import Path

from flask import Response
from flask import send_file
from flask import stream_with_context

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.ui_models import ErrorRemedy
from imbue.minds.desktop_client.ui_models import UiFailureNotice
from imbue.minds.desktop_client.user_facing_failure import UserFacingFailure
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_CODE
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE

_DEFAULT_MEDIA_TYPE = "text/plain"


def make_response(
    content: str | bytes = "",
    status_code: int = 200,
    media_type: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """Build a Flask response, defaulting to ``text/plain`` like ``fastapi.Response``."""
    response = Response(response=content, status=status_code, mimetype=media_type or _DEFAULT_MEDIA_TYPE)
    if headers:
        for key, value in headers.items():
            response.headers[key] = value
    return response


def make_json_error_response(
    message: str,
    status_code: int,
    detail: str = "",
    remedy: ErrorRemedy | None = None,
    is_request_resolved: bool = False,
    code: str | None = None,
) -> Response:
    """Build the ``{"error": ...}`` JSON body the API-style routes share.

    ``detail``, when given, rides along as a ``detail`` key: verbatim machine output (a
    workspace's own verdict, say) the SPA renders apart from the message. ``remedy``, when
    given, names the button the SPA offers beside the message. ``is_request_resolved`` marks
    a refused answer to a permission request that has a verdict all the same, so the dialog
    stops offering Approve and Deny. ``code``, when given, rides along as a ``code`` key: a
    stable name for the refusal that callers can branch on without parsing the message.
    """
    body: dict[str, str | bool] = {"error": message}
    if detail:
        body["detail"] = detail
    if remedy is not None:
        body["remedy"] = str(remedy)
    if is_request_resolved:
        body["is_request_resolved"] = True
    if code is not None:
        body["code"] = code
    return make_response(content=json.dumps(body), media_type="application/json", status_code=status_code)


def make_failure_response(
    failure: UserFacingFailure, status_code: int, detail: str, is_request_resolved: bool = False
) -> Response:
    """The JSON error envelope for ``failure``, with ``detail`` behind See details."""
    return make_json_error_response(
        failure.message,
        status_code,
        detail=detail,
        remedy=failure.remedy,
        is_request_resolved=is_request_resolved,
    )


def build_failure_notice(failure: UserFacingFailure, detail: str) -> UiFailureNotice:
    """``failure`` as a payload field, for a response that reports it inside a successful answer."""
    return UiFailureNotice(message=failure.message, detail=detail, remedy=failure.remedy)


def json_response(payload: FrozenModel, status_code: int = 200) -> Response:
    """``payload`` as the JSON body of a response."""
    return Response(payload.model_dump_json(), status=status_code, mimetype="application/json")


def make_newer_workspace_response(reason: str | None = None) -> Response:
    """The 409 a route answers in place of acting inside a workspace that is too new for this build.

    Every such refusal carries the same sentence, the same code, and the remedy that updates the app.
    ``reason``, when given, rides along as a ``reason`` key, for a route whose refusals name one.
    """
    body: dict[str, str] = {
        "error": NEWER_WORKSPACE_SENTENCE,
        "code": NEWER_WORKSPACE_CODE,
        "remedy": str(ErrorRemedy.UPDATE_APP),
    }
    if reason is not None:
        body["reason"] = reason
    return make_response(content=json.dumps(body), media_type="application/json", status_code=409)


def make_html_response(
    content: str = "",
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """Build an ``text/html`` Flask response, mirroring ``HTMLResponse``."""
    return make_response(content=content, status_code=status_code, media_type="text/html", headers=headers)


def make_redirect_response(url: str, status_code: int = 307) -> Response:
    """Build a redirect response with an explicit status code, mirroring ``RedirectResponse``."""
    return make_response(content="", status_code=status_code, headers={"Location": url})


def safe_local_redirect_path(raw: str | None) -> str | None:
    """Return ``raw`` only if it is a safe same-origin redirect path, else ``None``.

    Guards the ``return_to`` flow (the create page -> sign-in -> back to the
    picker) against open redirects: a value is accepted only when it is a
    root-relative path (starts with a single ``/``) with no scheme or host.
    Protocol-relative URLs (``//evil.com`` and the backslash-form
    ``/\\evil.com``) and absolute ``https://...`` URLs are all rejected.
    """
    if not raw or not raw.startswith("/"):
        return None
    if raw.startswith("//") or raw.startswith("/\\"):
        return None
    return raw


def make_file_response(path: str | Path, media_type: str | None = None, filename: str | None = None) -> Response:
    """Stream a file as an attachment, mirroring ``FileResponse(path=..., filename=...)``."""
    return send_file(str(path), mimetype=media_type, as_attachment=filename is not None, download_name=filename)


def make_streaming_response(
    content: Iterator[str],
    media_type: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """Build a streaming response from a generator, mirroring ``StreamingResponse``.

    The generator is wrapped in ``stream_with_context`` so it can read
    ``request`` / ``current_app`` while it is being consumed.
    """
    response = Response(stream_with_context(content), mimetype=media_type or _DEFAULT_MEDIA_TYPE)
    if headers:
        for key, value in headers.items():
            response.headers[key] = value
    return response
