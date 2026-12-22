"""The pass-through routes (specs/web-desktop-consolidation/phase_3_front_end_seam.md, sections 4.10 to 4.12).

A pass-through carries a request from the app's own page to a server the page
cannot call itself, and adds how the request is authenticated: an account's
token for the connector, the forward's session for a workspace's services, and
for the owner side of the doorway of a workspace's machine either this
computer's own admin credentials or the machine's root shell
(specs/web-desktop-consolidation/phase_7_the_doorway.md, section 4.13). It
holds no logic about what a request means, and reads its path no further than
it takes to forward it.

The one request it reads further is one to a workspace that is too new for this
build (``is_workspace_too_new``): only the read of that workspace's status is
passed on, and everything else is refused here, so the page cannot do through
the pass-through what the backend itself refuses to do.

And it notices two answers. One is a remote machine's doorway answering a
verdict on a permission request, whatever it answered. The backend then reads
that machine's requests again, so its windows stop being told a request is
pending that the machine no longer holds
(``_read_requests_again_after_a_verdict``). The other is this computer's
doorway answering a change to its custom services. The backend then writes the
catalog the gateway's extension files read again, as it does after a change of
its own (``_write_extension_catalog_again_after_a_registration_change``).

An answer a pass-through forwards carries ``X-Imbue-Studio-Passthrough-Upstream: 1``.
An answer without that header is this backend's own (a refusal below, the
shared-workspace gate's, an error of the backend itself), which is how a caller
tells a 401 of the connector's from one that says the window's own login has
lapsed. Only what was forwarded is marked, so an answer nobody thought to mark
reads as the backend's.
"""

import re
import time
from collections.abc import Mapping
from collections.abc import Sequence
from enum import auto
from typing import Final
from typing import assert_never
from urllib.parse import quote

import httpx2
from flask import Blueprint
from flask import Response
from flask import request
from loguru import logger
from pydantic import Field

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.imbue_common.primitives import InvalidPrimitiveValueError
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.connector_http import ConnectorSessionRejectedError
from imbue.minds.desktop_client.connector_http import ConnectorSessionUnavailableError
from imbue.minds.desktop_client.connector_http import connector_request_headers
from imbue.minds.desktop_client.connector_http import load_connector_session_with_live_token
from imbue.minds.desktop_client.environment_signals import EnvironmentBlock
from imbue.minds.desktop_client.latchkey.local_doorway import DOORWAY_HOST_HEADER as DOORWAY_HOST_HEADER
from imbue.minds.desktop_client.latchkey.local_doorway import LOCAL_DOORWAY_URL_BASE
from imbue.minds.desktop_client.latchkey.local_doorway import LocalDoorway
from imbue.minds.desktop_client.latchkey.machine_access import MACHINE_EXCHANGE_FAILURES
from imbue.minds.desktop_client.latchkey.machine_access import MACHINE_NEWER_FAILURE
from imbue.minds.desktop_client.latchkey.machine_access import MachineAccess
from imbue.minds.desktop_client.latchkey.machine_access import MachineUnreachableError
from imbue.minds.desktop_client.latchkey.permission_overview import resolve_workspace_host_id
from imbue.minds.desktop_client.responses import make_failure_response
from imbue.minds.desktop_client.responses import make_json_error_response
from imbue.minds.desktop_client.responses import make_newer_workspace_response
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_auth import PassthroughAdmission
from imbue.minds.desktop_client.ui_auth import check_passthrough_request
from imbue.minds.desktop_client.workspace_recovery import read_environment_block
from imbue.minds.desktop_client.workspace_routes import SYSTEM_INTERFACE_SERVICE_NAME
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_PATH
from imbue.minds.desktop_client.workspace_routes import is_workspace_too_new
from imbue.minds.desktop_client.workspace_service_route import describe_forward_transport_failure
from imbue.minds.desktop_client.workspace_service_route import service_forward_host
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr_forward.primitives import ServiceLabel
from imbue.mngr_forward.proxy_pages import PROXY_REASON_HEADER
from imbue.mngr_forward.proxy_pages import REQUEST_SENT_HEADER
from imbue.mngr_latchkey.core import LatchkeyError
from imbue.mngr_latchkey.core import materialize_bundled_extensions
from imbue.mngr_latchkey.remote.doorway_owner import DOORWAY_OWNER_PATH_PREFIX
from imbue.mngr_latchkey.remote.doorway_owner import DoorwayOwnerRequest
from imbue.mngr_latchkey.remote.doorway_owner import send_doorway_owner_request
from imbue.mngr_latchkey.remote.errors import DoorwayOwnerRequestTimeoutError
from imbue.mngr_latchkey.remote.errors import MachineHasNoDoorwayError
from imbue.mngr_latchkey.remote.errors import is_caused_by_newer_machine

PASSTHROUGH_UPSTREAM_HEADER: Final[str] = "X-Imbue-Studio-Passthrough-Upstream"
_PASSTHROUGH_UPSTREAM_HEADER_VALUE: Final[str] = "1"

_PASSTHROUGH_METHODS: Final[tuple[str, ...]] = ("GET", "POST", "PUT", "PATCH", "DELETE")

# Everything else the page sent stays here: its cookie is this backend's, and its Origin and the
# pass-through header mean nothing to an upstream.
_FORWARDED_REQUEST_HEADERS: Final[tuple[str, ...]] = ("Content-Type", "Accept", "traceparent")
# An upstream's Set-Cookie in particular is never passed back: the page's origin is this backend's.
_PASSED_BACK_RESPONSE_HEADERS: Final[tuple[str, ...]] = ("Content-Type", "Retry-After")
# How the forward says it answered a request itself, and whether the workspace can have acted on it.
_PASSED_BACK_FORWARD_RESPONSE_HEADERS: Final[tuple[str, ...]] = (
    *_PASSED_BACK_RESPONSE_HEADERS,
    PROXY_REASON_HEADER,
    REQUEST_SENT_HEADER,
)

_UPSTREAM_TIMEOUT_SECONDS: Final[float] = 60.0
_SLOW_UPSTREAM_WARNING_SECONDS: Final[float] = 15.0

# The characters of a path that go out as they are (RFC 3986's ``pchar`` and the separator). The
# path arrives decoded, so everything else is encoded again, a ``?`` or ``#`` it held included.
_UNESCAPED_PATH_CHARACTERS: Final[str] = "/:@!$&'()*+,;="
# The query arrives as it was sent, escapes included, so ``%`` stays as it is.
_UNESCAPED_QUERY_CHARACTERS: Final[str] = "/:@!$&'()*+,;=?%[]"

_NOT_AUTHENTICATED_MESSAGE: Final[str] = "Not authenticated"
_REFUSED_MESSAGE: Final[str] = "Only Imbue Studio's own page may send this request"
_NO_CONNECTOR_MESSAGE: Final[str] = "Imbue Cloud is not configured on this app"
_UNKNOWN_ACCOUNT_MESSAGE: Final[str] = "That account is not signed in on this computer"
_SESSION_UNAVAILABLE_MESSAGE: Final[str] = (
    "Couldn't use this account's sign-in. Try again, or sign out and sign in again."
)
_SESSION_REJECTED_MESSAGE: Final[str] = "Imbue Cloud no longer accepts this account's sign-in. Sign in again."
_NO_FORWARD_MESSAGE: Final[str] = "This app cannot reach workspaces"
_NO_MACHINE_ACCESS_MESSAGE: Final[str] = "This app cannot reach workspaces' machines"
_NOT_AN_OWNER_PATH_MESSAGE: Final[str] = "Only the operations of a machine's doorway can be reached this way"
_LEGACY_PATH_MESSAGE: Final[str] = "That part of a machine's doorway is not for a page to call"
_NO_DOORWAY_MESSAGE: Final[str] = "This workspace's machine runs no doorway"
_WORKSPACE_NOT_LOCATED_MESSAGE: Final[str] = "This app has not located the machine this workspace runs on."
_MACHINE_UNREACHABLE_MESSAGE: Final[str] = (
    "Couldn't reach this workspace's machine. Make sure it's running, then try again."
)
_MACHINE_TIMEOUT_MESSAGE: Final[str] = "This workspace's machine took too long to answer. Try again in a moment."

# The owner side's paths, as the route receives them: ``doorway/v1/<name>...``, and the one part of
# them a page may never reach. The five documents hand out a machine's key and take whole policies.
_OWNER_PATH_SEGMENTS: Final[tuple[str, ...]] = tuple(DOORWAY_OWNER_PATH_PREFIX.strip("/").split("/"))
_LEGACY_PATH_SEGMENT: Final[str] = "legacy"
# A segment is a plain name. The doorway and curl both resolve a ``..`` segment, encoded or not,
# before they route, so no segment that could be read as one is forwarded.
_OWNER_PATH_SEGMENT_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_~-][A-Za-z0-9._~-]*")
# The operations that give a request its verdict. Granting one for a number of requests gives it one too.
_VERDICT_PATHS: Final[frozenset[str]] = frozenset(
    f"{DOORWAY_OWNER_PATH_PREFIX}{operation}" for operation in ("requests/resolve", "requests/grant-limited")
)
# The operations that register or remove a custom service. Clearing a registered service's last account removes it.
_REGISTRATION_CHANGING_PATHS: Final[frozenset[str]] = frozenset(
    f"{DOORWAY_OWNER_PATH_PREFIX}{operation}"
    for operation in ("services/register", "services/remove", "credentials/clear")
)


class PassthroughErrorCode(UpperCaseStrEnum):
    """Why a pass-through answered a request itself; the ``code`` of its error body."""

    NOT_AUTHENTICATED = auto()
    REFUSED = auto()
    UNKNOWN_ACCOUNT = auto()
    SESSION_UNAVAILABLE = auto()
    SESSION_REJECTED = auto()
    NO_DOORWAY = auto()
    WORKSPACE_NOT_LOCATED = auto()
    NOT_CONFIGURED = auto()
    UPSTREAM_UNREACHABLE = auto()
    UPSTREAM_TIMEOUT = auto()


_STATUS_BY_ERROR_CODE: Final[Mapping[PassthroughErrorCode, int]] = {
    PassthroughErrorCode.NOT_AUTHENTICATED: 401,
    PassthroughErrorCode.REFUSED: 403,
    PassthroughErrorCode.UNKNOWN_ACCOUNT: 404,
    PassthroughErrorCode.WORKSPACE_NOT_LOCATED: 404,
    PassthroughErrorCode.SESSION_UNAVAILABLE: 409,
    PassthroughErrorCode.SESSION_REJECTED: 409,
    PassthroughErrorCode.NO_DOORWAY: 409,
    PassthroughErrorCode.NOT_CONFIGURED: 503,
    PassthroughErrorCode.UPSTREAM_UNREACHABLE: 502,
    PassthroughErrorCode.UPSTREAM_TIMEOUT: 504,
}


class _PassthroughUpstream(FrozenModel):
    """What one pass-through forwards to, as its log lines and its own answers name it."""

    name: str = Field(description="The upstream, as a log line names it")
    unreachable_message: str = Field(description="The sentence for a request the upstream could not be reached with")
    timeout_message: str = Field(description="The sentence for a request the upstream did not answer in time")


_CONNECTOR_UPSTREAM: Final[_PassthroughUpstream] = _PassthroughUpstream(
    name="the connector",
    unreachable_message="Couldn't reach Imbue Cloud. Check your connection, then try again.",
    timeout_message="Imbue Cloud took too long to answer. Try again in a moment.",
)


@pure
def _workspace_upstream(service_name: ServiceLabel, workspace_agent_id: AgentId) -> _PassthroughUpstream:
    return _PassthroughUpstream(
        name=f"the {service_name} service of workspace {workspace_agent_id}",
        unreachable_message="Couldn't reach this workspace. Make sure it's running, then try again.",
        timeout_message="This workspace took too long to answer. Try again in a moment.",
    )


def _own_answer(code: PassthroughErrorCode, message: str, detail: str = "") -> Response:
    """An answer of the pass-through's own: the backend's usual error object, and no upstream mark."""
    return make_json_error_response(message, _STATUS_BY_ERROR_CODE[code], detail=detail, code=str(code))


def refusal_of_passthrough_request() -> Response | None:
    """The refusal for a request the pass-through check does not admit; None for one it does.

    Every route admitted as a pass-through answers a request it does not admit with this.
    """
    admission = check_passthrough_request()
    match admission:
        case PassthroughAdmission.ADMITTED:
            return None
        case PassthroughAdmission.NOT_AUTHENTICATED:
            return _own_answer(PassthroughErrorCode.NOT_AUTHENTICATED, _NOT_AUTHENTICATED_MESSAGE)
        case PassthroughAdmission.REFUSED:
            return _own_answer(PassthroughErrorCode.REFUSED, _REFUSED_MESSAGE)
        case _ as unreachable:
            assert_never(unreachable)


@pure
def build_passthrough_upstream_url(base_url: httpx2.URL, upstream_path: str, raw_query: bytes) -> httpx2.URL:
    """The upstream's URL for a request: its base with the path appended, and the query as it was sent.

    Only the base's path and query are replaced, so the scheme, host and port stay the upstream's
    own whatever the path holds.
    """
    base_path = base_url.raw_path.partition(b"?")[0].rstrip(b"/")
    path = quote(upstream_path, safe=_UNESCAPED_PATH_CHARACTERS).encode("ascii")
    query = quote(raw_query, safe=_UNESCAPED_QUERY_CHARACTERS).encode("ascii")
    return base_url.copy_with(raw_path=base_path + b"/" + path + (b"?" + query if query else b""))


def _forwarded_request_headers() -> dict[str, str]:
    return {name: value for name in _FORWARDED_REQUEST_HEADERS if (value := request.headers.get(name)) is not None}


def _marked_upstream_answer(upstream_response: httpx2.Response, passed_back_headers: Sequence[str]) -> Response:
    """The upstream's answer as the page receives it: its status and body, the named headers, and the mark."""
    response = Response(response=upstream_response.content, status=upstream_response.status_code)
    # Flask gives every response a content type of its own; this one carries the upstream's, or none.
    del response.headers["Content-Type"]
    for name in passed_back_headers:
        value = upstream_response.headers.get(name)
        if value is not None:
            response.headers[name] = value
    response.headers[PASSTHROUGH_UPSTREAM_HEADER] = _PASSTHROUGH_UPSTREAM_HEADER_VALUE
    return response


def _forward_request(
    client: httpx2.Client,
    upstream: _PassthroughUpstream,
    url: httpx2.URL,
    # The path as the log names it: no query, which may hold what a log should not.
    upstream_path: str,
    headers: Mapping[str, str],
    passed_back_headers: Sequence[str],
    is_following_redirects: bool,
) -> Response:
    """Send the current request to the upstream and answer what it answered, whole and marked as forwarded."""
    method = request.method
    started_at = time.monotonic()
    try:
        upstream_response = client.request(
            method,
            url,
            headers=headers,
            content=request.get_data(),
            timeout=_UPSTREAM_TIMEOUT_SECONDS,
            follow_redirects=is_following_redirects,
        )
    except httpx2.TimeoutException as e:
        logger.debug(
            "Timed out passing {} /{} through to {}: {}", method, upstream_path, upstream.name, type(e).__name__
        )
        return _own_answer(
            PassthroughErrorCode.UPSTREAM_TIMEOUT,
            upstream.timeout_message,
            detail=describe_forward_transport_failure(e),
        )
    except httpx2.RequestError as e:
        failure = describe_forward_transport_failure(e)
        logger.debug("Failed to pass {} /{} through to {}: {}", method, upstream_path, upstream.name, failure)
        return _own_answer(PassthroughErrorCode.UPSTREAM_UNREACHABLE, upstream.unreachable_message, detail=failure)
    elapsed_seconds = time.monotonic() - started_at
    if elapsed_seconds > _SLOW_UPSTREAM_WARNING_SECONDS:
        logger.warning(
            "Passing {} /{} through to {} took {:.1f}s", method, upstream_path, upstream.name, elapsed_seconds
        )
    logger.debug(
        "Passed {} /{} through to {}: HTTP {}", method, upstream_path, upstream.name, upstream_response.status_code
    )
    return _marked_upstream_answer(upstream_response, passed_back_headers)


def _handle_connector_passthrough(account_id: str, upstream_path: str) -> Response:
    """Forward the request to the configured connector with the account's access token."""
    refusal = refusal_of_passthrough_request()
    if refusal is not None:
        return refusal
    state = get_state()
    route = state.connector_route
    if route is None:
        return _own_answer(PassthroughErrorCode.NOT_CONFIGURED, _NO_CONNECTOR_MESSAGE)
    # Checked before the token is read, so only an id this install knows ever names a session file.
    session_store = state.session_store
    if session_store is None or session_store.get_session(account_id) is None:
        return _own_answer(PassthroughErrorCode.UNKNOWN_ACCOUNT, _UNKNOWN_ACCOUNT_MESSAGE)
    try:
        session = load_connector_session_with_live_token(route.mngr_host_dir, route.imbue_cloud_cli, account_id)
    except ConnectorSessionRejectedError as e:
        logger.debug("Imbue Cloud no longer accepts the sign-in of account {}: {}", account_id, e)
        return _own_answer(PassthroughErrorCode.SESSION_REJECTED, _SESSION_REJECTED_MESSAGE, detail=str(e))
    except ConnectorSessionUnavailableError as e:
        logger.debug("Could not pass a request through to the connector for account {}: {}", account_id, e)
        return _own_answer(PassthroughErrorCode.SESSION_UNAVAILABLE, _SESSION_UNAVAILABLE_MESSAGE, detail=str(e))
    url = build_passthrough_upstream_url(httpx2.URL(str(route.connector_url)), upstream_path, request.query_string)
    headers = {**_forwarded_request_headers(), **connector_request_headers(session)}
    with httpx2.Client(transport=route.transport) as client:
        return _forward_request(
            client,
            _CONNECTOR_UPSTREAM,
            url,
            upstream_path,
            headers,
            _PASSED_BACK_RESPONSE_HEADERS,
            # The connector's host answers a slow request with a redirect to where its result will be.
            is_following_redirects=True,
        )


@pure
def _is_workspace_status_read(method: str, service_label: ServiceLabel, upstream_path: str) -> bool:
    """Whether the request reads a workspace's status, the one request a workspace that is too new is still sent."""
    return (
        method == "GET"
        and service_label == SYSTEM_INTERFACE_SERVICE_NAME
        and f"/{upstream_path}" == WORKSPACE_STATUS_PATH
    )


def _handle_workspace_passthrough(agent_id: str, service_name: str, upstream_path: str) -> Response:
    """Forward the request to the named service of the workspace, through the local forward.

    A workspace that is too new for this build is sent its status read and nothing else: every other
    request is answered here with the refusal the backend's own routes give.
    """
    refusal = refusal_of_passthrough_request()
    if refusal is not None:
        return refusal
    try:
        workspace_agent_id = AgentId(agent_id)
    except InvalidRandomIdError:
        return make_json_error_response("Unknown workspace", 404)
    try:
        service_label = ServiceLabel(service_name)
    except InvalidPrimitiveValueError:
        return make_json_error_response("Unknown service", 404)
    state = get_state()
    route = state.workspace_service_route
    if route is None:
        return _own_answer(PassthroughErrorCode.NOT_CONFIGURED, _NO_FORWARD_MESSAGE)
    if not _is_workspace_status_read(request.method, service_label, upstream_path) and is_workspace_too_new(
        state.workspace_routes_client, workspace_agent_id
    ):
        return make_newer_workspace_response()
    upstream = _workspace_upstream(service_label, workspace_agent_id)
    # Sent while this device cannot reach the workspace, the request would hold one of the window's
    # few connections to this backend for the forward's whole timeout, and the window's other
    # requests would queue behind it.
    device_block = read_environment_block(state.connectivity_detector, state.backend_resolver, workspace_agent_id)
    if device_block is not EnvironmentBlock.NONE:
        return _own_answer(
            PassthroughErrorCode.UPSTREAM_UNREACHABLE,
            upstream.unreachable_message,
            detail=f"this device is {device_block.value.lower()}, so the request was not sent",
        )
    try:
        client = route.make_client()
    except OSError as e:
        # The proxy's CA certificate could not be read.
        logger.debug("Could not build the forward's client to pass a request through to {}: {}", upstream.name, e)
        return _own_answer(
            PassthroughErrorCode.UPSTREAM_UNREACHABLE,
            upstream.unreachable_message,
            detail=f"the forward's client could not be built: {e}",
        )
    url = build_passthrough_upstream_url(httpx2.URL(route.base_url), upstream_path, request.query_string)
    headers = {**_forwarded_request_headers(), "Host": service_forward_host(service_label, workspace_agent_id)}
    with client:
        return _forward_request(
            client,
            upstream,
            url,
            upstream_path,
            headers,
            _PASSED_BACK_FORWARD_RESPONSE_HEADERS,
            # The client carries the forward's session cookie, which a redirect a workspace's service
            # answers must not be able to send anywhere else.
            is_following_redirects=False,
        )


_LOCAL_DOORWAY_UPSTREAM: Final[_PassthroughUpstream] = _PassthroughUpstream(
    name="the doorway of this computer",
    unreachable_message="Couldn't reach this computer's doorway. Restart Imbue Studio, then try again.",
    timeout_message="This computer's doorway took too long to answer. Try again in a moment.",
)


@pure
def _refusal_of_owner_path(upstream_path: str) -> str | None:
    """Why a path is not forwarded to a doorway's owner side, or None for one that is."""
    segments = tuple(upstream_path.split("/"))
    operation_segments = segments[len(_OWNER_PATH_SEGMENTS) :]
    is_owner_path = (
        segments[: len(_OWNER_PATH_SEGMENTS)] == _OWNER_PATH_SEGMENTS
        and len(operation_segments) > 0
        and all(_OWNER_PATH_SEGMENT_PATTERN.fullmatch(segment) is not None for segment in operation_segments)
    )
    if not is_owner_path:
        return _NOT_AN_OWNER_PATH_MESSAGE
    if operation_segments[0] == _LEGACY_PATH_SEGMENT:
        return _LEGACY_PATH_MESSAGE
    return None


def _forward_to_local_doorway(local_doorway: LocalDoorway, host_id: HostId, upstream_path: str) -> Response:
    """Forward the request to the owner side of this computer's doorway.

    The owner side is a socket only this user can open, so reaching it is what
    makes the request the owner's. This computer's doorway holds one policy
    for each local workspace's host, so the request names the host it is about.
    """
    url = build_passthrough_upstream_url(httpx2.URL(LOCAL_DOORWAY_URL_BASE), upstream_path, request.query_string)
    transport = httpx2.HTTPTransport(uds=str(local_doorway.addresses.owner_socket_path))
    with httpx2.Client(transport=transport) as client:
        return _forward_request(
            client,
            _LOCAL_DOORWAY_UPSTREAM,
            url,
            upstream_path,
            {**_forwarded_request_headers(), DOORWAY_HOST_HEADER: str(host_id)},
            _PASSED_BACK_RESPONSE_HEADERS,
            is_following_redirects=False,
        )


def not_authenticated_answer() -> Response:
    """The answer to a request that carries no session of this app's window."""
    return _own_answer(PassthroughErrorCode.NOT_AUTHENTICATED, _NOT_AUTHENTICATED_MESSAGE)


def workspace_not_located_answer(detail: str = "") -> Response:
    """The answer to a request about a workspace whose host this app does not know.

    Discovery has not placed the workspace yet, or there is no such workspace:
    the app cannot tell the two apart, so the answer is one a moment may change.
    """
    return _own_answer(PassthroughErrorCode.WORKSPACE_NOT_LOCATED, _WORKSPACE_NOT_LOCATED_MESSAGE, detail=detail)


def answer_for_machine_exchange_failure(error: BaseException) -> Response:
    """The answer to a request whose exchange with a workspace's machine failed with ``error``, or with what caused it."""
    if is_caused_by_newer_machine(error):
        return make_failure_response(MACHINE_NEWER_FAILURE, 502, str(error))
    link: BaseException | None = error
    while link is not None:
        if isinstance(link, MachineUnreachableError):
            return make_failure_response(link.failure, 502, str(error))
        if isinstance(link, DoorwayOwnerRequestTimeoutError):
            # The doorway was reached and may have carried the request out, which "unreachable" would deny.
            return _own_answer(PassthroughErrorCode.UPSTREAM_TIMEOUT, _MACHINE_TIMEOUT_MESSAGE, detail=str(error))
        link = link.__cause__
    return _own_answer(PassthroughErrorCode.UPSTREAM_UNREACHABLE, _MACHINE_UNREACHABLE_MESSAGE, detail=str(error))


def _forward_to_remote_doorway(
    access: MachineAccess, workspace_agent_id: AgentId, host_id: HostId, upstream_path: str
) -> Response:
    """Forward the request to the owner socket of a remote machine's doorway, by one command on the machine."""
    owner_request = DoorwayOwnerRequest(
        method=request.method,
        path=upstream_path,
        query=quote(request.query_string, safe=_UNESCAPED_QUERY_CHARACTERS),
        headers=_forwarded_request_headers(),
        body=request.get_data(),
    )
    started_at = time.monotonic()
    try:
        with access.open_machine(str(workspace_agent_id), host_id) as machine:
            answer = send_doorway_owner_request(machine.host, owner_request)
    except MachineHasNoDoorwayError as e:
        return _own_answer(PassthroughErrorCode.NO_DOORWAY, _NO_DOORWAY_MESSAGE, detail=str(e))
    except DoorwayOwnerRequestTimeoutError as e:
        logger.debug(
            "Timed out passing {} /{} through to the machine of workspace {}: {}",
            request.method,
            upstream_path,
            workspace_agent_id,
            e,
        )
        return _own_answer(PassthroughErrorCode.UPSTREAM_TIMEOUT, _MACHINE_TIMEOUT_MESSAGE, detail=str(e))
    except MACHINE_EXCHANGE_FAILURES as e:
        logger.debug(
            "Failed to pass {} /{} through to the machine of workspace {}: {}",
            request.method,
            upstream_path,
            workspace_agent_id,
            e,
        )
        return answer_for_machine_exchange_failure(e)
    elapsed_seconds = time.monotonic() - started_at
    if elapsed_seconds > _SLOW_UPSTREAM_WARNING_SECONDS:
        logger.warning(
            "Passing {} /{} through to the machine of workspace {} took {:.1f}s",
            request.method,
            upstream_path,
            workspace_agent_id,
            elapsed_seconds,
        )
    logger.debug(
        "Passed {} /{} through to the machine of workspace {}: HTTP {}",
        request.method,
        upstream_path,
        workspace_agent_id,
        answer.status_code,
    )
    response = Response(response=answer.body, status=answer.status_code)
    del response.headers["Content-Type"]
    if answer.content_type is not None:
        response.headers["Content-Type"] = answer.content_type
    response.headers[PASSTHROUGH_UPSTREAM_HEADER] = _PASSTHROUGH_UPSTREAM_HEADER_VALUE
    return response


def _read_requests_again_after_a_verdict(host_id: HostId, upstream_path: str, response: Response) -> None:
    """Have a machine's requests read again once its doorway has answered a verdict on one.

    A machine says that its requests changed to the doorway of each connected
    computer. A computer that runs no doorway of its own is never told, and
    would go on listing the request the page just answered until its next
    periodic read of the machine.

    A refusal is read after as well: a request another client answered first,
    or one its agent withdrew, is one the machine no longer holds either. An
    answer of the pass-through's own is no answer of the doorway's: the machine
    was not reached, or was not heard from in time.
    """
    reader = get_state().machine_requests_reader
    is_verdict_answered_by_doorway = (
        request.method == "POST"
        and upstream_path in _VERDICT_PATHS
        and PASSTHROUGH_UPSTREAM_HEADER in response.headers
    )
    if reader is not None and is_verdict_answered_by_doorway:
        reader.notice_change_on(host_id)


# CLEANUP: delete in phase 14 of specs/web-desktop-consolidation/spec.md, with the gateway's extension files
# and the catalog file they read.
def _write_extension_catalog_again_after_a_registration_change(
    local_doorway: LocalDoorway, upstream_path: str, response: Response
) -> None:
    """Write the catalog the gateway's extension files read again once this computer's doorway has answered a change to its custom services.

    On this computer the extension files still answer an agent's read of what
    a service offers, from a file that lists every custom service registered
    here. The doorway writes a registration into latchkey's config alone, so
    without this the read would not know a service registered through the
    doorway, and would go on listing a removed one, until the next start.

    The catalog is written from what is registered, whatever the doorway
    answered. A failure to write fails nothing: the doorway's answer is the
    operation's.
    """
    is_change_answered_by_doorway = (
        request.method == "POST"
        and upstream_path in _REGISTRATION_CHANGING_PATHS
        and PASSTHROUGH_UPSTREAM_HEADER in response.headers
    )
    if not is_change_answered_by_doorway:
        return
    try:
        materialize_bundled_extensions(local_doorway.latchkey.latchkey_directory)
    except (LatchkeyError, OSError) as e:
        logger.warning(
            "Could not write the gateway extensions' catalog again after /{} on this computer's doorway: {}",
            upstream_path,
            e,
        )


def _handle_machine_passthrough(agent_id: str, upstream_path: str) -> Response:
    """Forward the request to the owner side of the doorway of the machine the workspace runs on."""
    refusal = refusal_of_passthrough_request()
    if refusal is not None:
        return refusal
    try:
        workspace_agent_id = AgentId(agent_id)
    except InvalidRandomIdError:
        return make_json_error_response("Unknown workspace", 404)
    path_refusal = _refusal_of_owner_path(upstream_path)
    if path_refusal is not None:
        return _own_answer(PassthroughErrorCode.REFUSED, path_refusal)
    state = get_state()
    machine_operator = state.machine_operator
    if machine_operator is None:
        return _own_answer(PassthroughErrorCode.NOT_CONFIGURED, _NO_MACHINE_ACCESS_MESSAGE)
    access = machine_operator.access
    workspace_host_id = resolve_workspace_host_id(access.backend_resolver, agent_id)
    if workspace_host_id is None:
        return workspace_not_located_answer()
    try:
        host_id = access.machine_host_for(agent_id)
    except MachineUnreachableError as e:
        return make_failure_response(e.failure, 502, str(e))
    if host_id is not None:
        response = _forward_to_remote_doorway(access, workspace_agent_id, host_id, upstream_path)
        _read_requests_again_after_a_verdict(host_id, upstream_path, response)
        return response
    # The workspace's gateway is this computer's: its agents run here, or its machine has not been
    # provisioned from here yet. This computer's gateway is the doorway only with the setting on.
    if state.local_doorway is None:
        return _own_answer(PassthroughErrorCode.NO_DOORWAY, _NO_DOORWAY_MESSAGE)
    response = _forward_to_local_doorway(state.local_doorway, workspace_host_id, upstream_path)
    _write_extension_catalog_again_after_a_registration_change(state.local_doorway, upstream_path, response)
    return response


def register_passthrough_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    blueprint.add_url_rule(
        "/api/passthrough/connector/<account_id>/<path:upstream_path>",
        view_func=_handle_connector_passthrough,
        methods=list(_PASSTHROUGH_METHODS),
    )
    blueprint.add_url_rule(
        "/api/passthrough/workspace/<agent_id>/<service_name>/<path:upstream_path>",
        view_func=_handle_workspace_passthrough,
        methods=list(_PASSTHROUGH_METHODS),
    )
    blueprint.add_url_rule(
        "/api/passthrough/machine/<agent_id>/<path:upstream_path>",
        view_func=_handle_machine_passthrough,
        methods=list(_PASSTHROUGH_METHODS),
    )
