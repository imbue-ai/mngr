import json
import time
from typing import Final

import httpx2
import pytest

from imbue.minds.desktop_client.testing import FAKE_FORWARD_PORT
from imbue.minds.desktop_client.testing import answering_forward
from imbue.minds.desktop_client.testing import applied_initial_data_status
from imbue.minds.desktop_client.testing import make_fake_workspace_service_forward_route
from imbue.minds.desktop_client.testing import too_new_workspace_status_response
from imbue.minds.desktop_client.testing import workspace_status_response
from imbue.minds.desktop_client.testing import workspace_update_run_body
from imbue.minds.desktop_client.testing import workspace_update_state_body
from imbue.minds.desktop_client.update_status import UpdateActivity
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import READ_BACKUPS
from imbue.minds.desktop_client.workspace_routes import READ_BACKUP_CREDENTIALS
from imbue.minds.desktop_client.workspace_routes import READ_SHARING
from imbue.minds.desktop_client.workspace_routes import READ_UPDATE
from imbue.minds.desktop_client.workspace_routes import REPLACE_GRANTS
from imbue.minds.desktop_client.workspace_routes import ReplaceWorkspaceGrantsRequest
from imbue.minds.desktop_client.workspace_routes import STATUS_KEPT_SECONDS
from imbue.minds.desktop_client.workspace_routes import SUPPORTED_WORKSPACE_COMPATIBILITY
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_ROUTE_SPECS
from imbue.minds.desktop_client.workspace_routes import WORKSPACE_STATUS_PATH
from imbue.minds.desktop_client.workspace_routes import WRITE_BACKUP_DESTINATION
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestination
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestinationRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupRunState
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupRuns
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupSetupState
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupState
from imbue.minds.desktop_client.workspace_routes import WorkspaceGrantListRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceGrantedIdentity
from imbue.minds.desktop_client.workspace_routes import WorkspaceGrantsRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceImbueCloudStorage
from imbue.minds.desktop_client.workspace_routes import WorkspaceInitialDataState
from imbue.minds.desktop_client.workspace_routes import WorkspaceOperation
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteReach
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteSpec
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_routes import call_workspace_route
from imbue.minds.desktop_client.workspace_routes import is_workspace_setting_up_its_own_backups
from imbue.minds.desktop_client.workspace_routes import is_workspace_too_new
from imbue.minds.desktop_client.workspace_routes import workspace_operation_name
from imbue.mngr.primitives import AgentId
from imbue.mngr_forward.proxy_pages import PROXY_REASON_HEADER

_AGENT_ID = AgentId.generate()
_SHELL_HOST = f"system_interface.{_AGENT_ID}.localhost"
_TIMEOUT_SECONDS = 37.0

_BACKUP_STATE: dict[str, object] = {
    "destination": "IMBUE_CLOUD",
    "setup": {
        "state": "FAILED",
        "detail": "the store refused",
        "started_at": 1.0,
        "finished_at": 2.0,
        "retry_at": 62.0,
    },
    "is_configured": False,
    "is_verification_enabled": True,
    "repository": "rest:https://store.example/user/agent/",
    "credentials_digest": "",
    "lease": {"holder": "setup", "taken_at": 1.0, "expires_at": 601.0},
}

_UPDATE_STATE: dict[str, object] = workspace_update_state_body(
    "RUNNING",
    run=workspace_update_run_body("Update-to-v0.11.0", chat_id="agent-chat-1", started_at=1_795_000_000.0),
    run_record={"chat_agent_name": "Update-to-v0.11.0", "started_at": 1_795_000_000.0},
)

# A 2xx answer of each route, in the route's own shape.
_ANSWER_BY_PATH_AND_METHOD: dict[tuple[str, str], dict[str, object]] = {
    ("GET", "/api/workspace/sharing"): {"is_shared": True, "grants": None, "grants_error": ""},
    ("PUT", "/api/workspace/sharing/grants"): {"grants": {"workspace": {"users": ["user-1"]}, "services": {}}},
    ("GET", "/api/workspace/update"): _UPDATE_STATE,
    ("POST", "/api/workspace/update/start"): {
        "outcome": "STARTING",
        "detail": "",
        "attempt_id": "attempt-1",
        "state": _UPDATE_STATE,
    },
    ("PUT", "/api/workspace/update/schedule"): {
        "outcome": "ARMED",
        "detail": "",
        "attempt_id": "",
        "state": _UPDATE_STATE,
    },
    ("DELETE", "/api/workspace/update/schedule"): {"is_cancelled": True, "state": _UPDATE_STATE},
    ("POST", "/api/workspace/update/skip"): {"is_cancelled": False, "state": _UPDATE_STATE},
    ("GET", "/api/workspace/backups"): _BACKUP_STATE,
    ("PUT", "/api/workspace/backups/destination"): _BACKUP_STATE,
    ("GET", "/api/workspace/backups/credentials"): {"env_text": "RESTIC_REPOSITORY=rest:x\n", "digest": "ab12"},
}


def _client(*answers: httpx2.Response | Exception) -> tuple[list[httpx2.Request], WorkspaceRoutesClient]:
    requests, handler = answering_forward(*answers)
    return requests, WorkspaceRoutesClient(route=make_fake_workspace_service_forward_route(handler))


def _answer_of(spec: WorkspaceRouteSpec) -> httpx2.Response:
    return httpx2.Response(200, json=_ANSWER_BY_PATH_AND_METHOD[(spec.method, spec.path)])


def test_an_operations_wire_name_is_its_dotted_lower_case_name() -> None:
    assert workspace_operation_name(WorkspaceOperation.SHARING_GRANTS_WRITE) == "sharing.grants.write"
    assert workspace_operation_name(WorkspaceOperation.UPDATE_SCHEDULE_CANCEL) == "update.schedule.cancel"
    assert len({workspace_operation_name(operation) for operation in WorkspaceOperation}) == len(WorkspaceOperation)


def test_every_operation_the_backend_calls_has_exactly_one_route() -> None:
    named_only = {WorkspaceOperation.PROFILE_WRITE, WorkspaceOperation.TIMEZONE_WRITE}
    assert sorted(spec.operation for spec in WORKSPACE_ROUTE_SPECS) == sorted(set(WorkspaceOperation) - named_only)
    assert len({(spec.method, spec.path) for spec in WORKSPACE_ROUTE_SPECS}) == len(WORKSPACE_ROUTE_SPECS)


@pytest.mark.parametrize("spec", WORKSPACE_ROUTE_SPECS, ids=lambda spec: spec.operation.value)
def test_a_route_the_workspace_serves_is_called_through_the_forward_and_its_answer_read(
    spec: WorkspaceRouteSpec,
) -> None:
    requests, client = _client(workspace_status_response(), _answer_of(spec))

    call = client.call(_AGENT_ID, spec, None, _TIMEOUT_SECONDS)

    assert call.reach is WorkspaceRouteReach.SERVED
    assert isinstance(call.answer, spec.answer_model)
    assert [(request.method, request.url.path) for request in requests] == [
        ("GET", WORKSPACE_STATUS_PATH),
        (spec.method, spec.path),
    ]
    assert all(request.headers["host"] == _SHELL_HOST for request in requests)
    assert requests[1].url.port == FAKE_FORWARD_PORT
    assert requests[1].extensions["timeout"]["read"] == _TIMEOUT_SECONDS


@pytest.mark.parametrize("spec", WORKSPACE_ROUTE_SPECS, ids=lambda spec: spec.operation.value)
def test_a_route_the_workspace_does_not_name_is_not_served_and_is_never_called(spec: WorkspaceRouteSpec) -> None:
    other_operations = [operation for operation in WorkspaceOperation if operation is not spec.operation]
    requests, client = _client(workspace_status_response(other_operations))

    call = client.call(_AGENT_ID, spec, None, _TIMEOUT_SECONDS)

    assert call.reach is WorkspaceRouteReach.NOT_SERVED
    assert [request.url.path for request in requests] == [WORKSPACE_STATUS_PATH]


@pytest.mark.parametrize("spec", WORKSPACE_ROUTE_SPECS, ids=lambda spec: spec.operation.value)
def test_an_answer_the_forward_gave_for_itself_is_not_reached(spec: WorkspaceRouteSpec) -> None:
    unreachable = httpx2.Response(502, headers={PROXY_REASON_HEADER: "UNREACHABLE"}, text="<html>offline</html>")
    _, client = _client(workspace_status_response(), unreachable)

    call = client.call(_AGENT_ID, spec, None, _TIMEOUT_SECONDS)

    assert call.reach is WorkspaceRouteReach.NOT_REACHED
    assert call.failure_detail == "the forward answered UNREACHABLE"


@pytest.mark.parametrize("spec", WORKSPACE_ROUTE_SPECS, ids=lambda spec: spec.operation.value)
def test_no_answer_at_all_is_not_reached(spec: WorkspaceRouteSpec) -> None:
    _, client = _client(workspace_status_response(), httpx2.ReadTimeout("timed out"))

    call = client.call(_AGENT_ID, spec, None, _TIMEOUT_SECONDS)

    assert call.reach is WorkspaceRouteReach.NOT_REACHED
    assert call.failure_detail == "ReadTimeout: timed out"


@pytest.mark.parametrize("spec", WORKSPACE_ROUTE_SPECS, ids=lambda spec: spec.operation.value)
def test_a_5xx_of_the_routes_own_is_a_failure_with_the_routes_words(spec: WorkspaceRouteSpec) -> None:
    failed = httpx2.Response(
        500, json={"detail": "The grants could not be written: disk full", "code": "WRITE_FAILED"}
    )
    _, client = _client(workspace_status_response(), failed)

    call = client.call(_AGENT_ID, spec, None, _TIMEOUT_SECONDS)

    assert call.reach is WorkspaceRouteReach.FAILED
    assert call.failure_detail == "The grants could not be written: disk full"
    assert call.answer is None


_ROUTE_NOT_FOUND: Final[httpx2.Response] = httpx2.Response(404, json={"detail": "Not found"})


@pytest.mark.parametrize("spec", WORKSPACE_ROUTE_SPECS, ids=lambda spec: spec.operation.value)
def test_a_404_of_a_named_route_is_not_served_once_the_status_asked_again_no_longer_names_it(
    spec: WorkspaceRouteSpec,
) -> None:
    other_operations = [operation for operation in WorkspaceOperation if operation is not spec.operation]
    requests, client = _client(
        workspace_status_response(), _ROUTE_NOT_FOUND, workspace_status_response(other_operations)
    )

    first = client.call(_AGENT_ID, spec, None, _TIMEOUT_SECONDS)
    second = client.call(_AGENT_ID, spec, None, _TIMEOUT_SECONDS)

    assert (first.reach, first.status_code, first.failure_detail) == (WorkspaceRouteReach.NOT_SERVED, None, "")
    # The status asked after the 404 is the one kept, so the route is not called again.
    assert second.reach is WorkspaceRouteReach.NOT_SERVED
    assert [request.url.path for request in requests] == [WORKSPACE_STATUS_PATH, spec.path, WORKSPACE_STATUS_PATH]


@pytest.mark.parametrize(
    ("later_status", "reach", "status_code", "failure_detail"),
    [
        pytest.param(
            too_new_workspace_status_response(),
            WorkspaceRouteReach.NEWER_WORKSPACE,
            None,
            NEWER_WORKSPACE_SENTENCE,
            id="too-new",
        ),
        pytest.param(
            httpx2.Response(502, headers={PROXY_REASON_HEADER: "UNREACHABLE"}),
            WorkspaceRouteReach.NOT_REACHED,
            None,
            "the forward answered UNREACHABLE",
            id="not-reached",
        ),
        pytest.param(
            workspace_status_response(),
            WorkspaceRouteReach.FAILED,
            404,
            "the workspace names sharing.read and answered GET /api/workspace/sharing with HTTP 404",
            id="still-named",
        ),
    ],
)
def test_a_404_of_a_named_route_is_read_by_the_status_asked_again_and_never_as_an_older_template_unasked(
    later_status: httpx2.Response, reach: WorkspaceRouteReach, status_code: int | None, failure_detail: str
) -> None:
    requests, client = _client(workspace_status_response(), _ROUTE_NOT_FOUND, later_status)

    call = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)

    assert (call.reach, call.status_code, call.failure_detail) == (reach, status_code, failure_detail)
    assert (call.answer, call.refusal) == (None, None)
    assert [request.url.path for request in requests] == [
        WORKSPACE_STATUS_PATH,
        READ_SHARING.path,
        WORKSPACE_STATUS_PATH,
    ]


def test_nothing_is_kept_of_a_status_that_named_a_route_that_is_gone_when_the_workspace_cannot_be_asked_again() -> (
    None
):
    unreachable = httpx2.Response(502, headers={PROXY_REASON_HEADER: "UNREACHABLE"})
    requests, client = _client(workspace_status_response(), _ROUTE_NOT_FOUND, unreachable)
    client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)
    sent_before_count = len(requests)

    again = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)

    # The status is asked, and the route it once named is not.
    assert again.reach is WorkspaceRouteReach.NOT_REACHED
    assert [request.url.path for request in requests[sent_before_count:]] == [WORKSPACE_STATUS_PATH]


def test_a_refusal_of_the_routes_own_is_served_with_its_code_and_its_whole_body() -> None:
    refusal_body = {
        "detail": "The grants document carries entries that cannot be granted.",
        "code": "INVALID_GRANTS",
        "refusals": [{"scope": "workspace", "kind": "email", "value": "x", "message": "x is not an email address."}],
    }
    _, client = _client(workspace_status_response(), httpx2.Response(400, json=refusal_body))

    call = client.call(_AGENT_ID, REPLACE_GRANTS, None, _TIMEOUT_SECONDS)

    assert call.reach is WorkspaceRouteReach.SERVED
    assert call.answer is None
    assert call.refusal is not None
    assert (call.refusal.status_code, call.refusal.code) == (400, "INVALID_GRANTS")
    assert call.refusal.detail == refusal_body["detail"]
    assert call.refusal.body == refusal_body


def test_a_2xx_answer_this_app_cannot_read_is_a_failure_and_not_an_empty_answer() -> None:
    _, client = _client(workspace_status_response(), httpx2.Response(200, json={"is_shared": "perhaps"}))

    call = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)

    assert call.reach is WorkspaceRouteReach.FAILED
    assert "GET /api/workspace/sharing" in call.failure_detail


def test_an_answer_this_app_cannot_read_is_reported_with_none_of_what_it_carried() -> None:
    env_text = "RESTIC_REPOSITORY=rest:https://store.example/a/\nRESTIC_PASSWORD=the-repository-password\n"
    _, client = _client(workspace_status_response(), httpx2.Response(200, json={"env_text": env_text}))

    call = client.call(_AGENT_ID, READ_BACKUP_CREDENTIALS, None, _TIMEOUT_SECONDS)

    assert call.reach is WorkspaceRouteReach.FAILED
    assert "digest: Field required" in call.failure_detail
    assert "password" not in call.failure_detail
    assert "store.example" not in call.failure_detail


def test_an_answer_carrying_fields_a_newer_template_added_is_still_read() -> None:
    answer = {"is_shared": True, "grants": None, "grants_error": "", "shareable_apps": [{"name": "web"}]}
    _, client = _client(workspace_status_response(), httpx2.Response(200, json=answer))

    call = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)

    assert call.reach is WorkspaceRouteReach.SERVED
    assert call.answer is not None
    assert call.answer.is_shared


@pytest.mark.parametrize(
    "status_answer",
    [
        httpx2.Response(404, json={"detail": "Not found"}),
        # A shell from before minds-v0.7.0 answers every path it does not know with the workspace's page.
        httpx2.Response(200, text="<!doctype html><html><body>the workspace's page</body></html>"),
        httpx2.Response(200, json=["not", "an", "object"]),
        httpx2.Response(200, json={"schema": 0, "template_ref": "", "operations": ["sharing.read"]}),
        httpx2.Response(200, json={"template_ref": "", "operations": "sharing.read"}),
    ],
)
def test_a_status_answer_that_is_not_a_status_document_means_the_workspace_serves_no_operation(
    status_answer: httpx2.Response,
) -> None:
    requests, client = _client(status_answer)

    status = client.read_status(_AGENT_ID)
    call = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)

    assert status.reach is WorkspaceRouteReach.NOT_SERVED
    assert status.status is None
    assert call.reach is WorkspaceRouteReach.NOT_SERVED
    assert len(requests) == 1


@pytest.mark.parametrize("status_code", [400, 403, 500, 503])
def test_a_status_answered_with_a_fault_is_a_workspace_not_reached_and_never_one_from_before_the_routes(
    status_code: int,
) -> None:
    requests, client = _client(
        httpx2.Response(status_code, json={"detail": "the shell is restarting"}),
        workspace_status_response(),
        httpx2.Response(200, json=_ANSWER_BY_PATH_AND_METHOD[("GET", "/api/workspace/sharing")]),
    )

    status = client.read_status(_AGENT_ID)
    reached = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)

    assert status.reach is WorkspaceRouteReach.NOT_REACHED
    assert status.failure_detail == f"the workspace answered its status with HTTP {status_code}"
    # The fault is not kept: the workspace is asked again, and served.
    assert reached.reach is WorkspaceRouteReach.SERVED
    assert len(requests) == 3


def test_a_workspace_that_cannot_be_asked_for_its_status_is_not_reached_and_is_asked_again() -> None:
    requests, client = _client(
        httpx2.Response(503, headers={PROXY_REASON_HEADER: "NO_ROUTE"}),
        httpx2.ConnectError("refused"),
        workspace_status_response(),
        httpx2.Response(200, json=_ANSWER_BY_PATH_AND_METHOD[("GET", "/api/workspace/sharing")]),
    )

    by_forward = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)
    by_transport = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)
    reached = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)

    assert (by_forward.reach, by_forward.failure_detail) == (
        WorkspaceRouteReach.NOT_REACHED,
        "the forward answered NO_ROUTE",
    )
    assert by_transport.reach is WorkspaceRouteReach.NOT_REACHED
    assert reached.reach is WorkspaceRouteReach.SERVED
    assert len(requests) == 4


def test_a_status_is_kept_for_ten_minutes_and_asked_again_after_or_once_forgotten() -> None:
    now = [1000.0]
    requests, handler = answering_forward(workspace_status_response([WorkspaceOperation.SHARING_READ]))
    client = WorkspaceRoutesClient(route=make_fake_workspace_service_forward_route(handler), clock=lambda: now[0])

    client.read_status(_AGENT_ID)
    now[0] += STATUS_KEPT_SECONDS - 1
    assert client.read_status(_AGENT_ID).is_serving(WorkspaceOperation.SHARING_READ)
    assert len(requests) == 1

    now[0] += 2
    client.read_status(_AGENT_ID)
    assert len(requests) == 2

    client.read_status(_AGENT_ID, is_fresh=True)
    assert len(requests) == 3

    client.forget_status(_AGENT_ID)
    client.read_status(_AGENT_ID)
    assert len(requests) == 4
    assert client.read_status(AgentId.generate()).reach is WorkspaceRouteReach.SERVED
    assert len(requests) == 5


def test_a_kept_status_is_asked_again_when_the_clock_was_set_back_since_it_was_kept() -> None:
    now = [STATUS_KEPT_SECONDS]
    requests, handler = answering_forward(workspace_status_response([WorkspaceOperation.SHARING_READ]))
    client = WorkspaceRoutesClient(route=make_fake_workspace_service_forward_route(handler), clock=lambda: now[0])

    client.read_status(_AGENT_ID)
    now[0] -= 1
    client.read_status(_AGENT_ID)
    assert len(requests) == 2

    # What was read then is kept from the clock as it now stands.
    client.read_status(_AGENT_ID)
    assert len(requests) == 2


def test_a_kept_status_is_aged_by_the_wall_clock_which_goes_on_while_the_computer_sleeps() -> None:
    _requests, client = _client(workspace_status_response())

    assert client.clock is time.time


@pytest.mark.parametrize("spec", WORKSPACE_ROUTE_SPECS, ids=lambda spec: spec.operation.value)
def test_a_workspace_with_a_higher_compatibility_number_is_too_new_and_is_sent_nothing_but_its_status_read(
    spec: WorkspaceRouteSpec,
) -> None:
    requests, client = _client(too_new_workspace_status_response(), _answer_of(spec))

    call = client.call(_AGENT_ID, spec, None, _TIMEOUT_SECONDS)

    assert client.is_too_new(_AGENT_ID)
    assert call.reach is WorkspaceRouteReach.NEWER_WORKSPACE
    assert call.failure_detail == NEWER_WORKSPACE_SENTENCE
    assert call.answer is None
    assert [(request.method, request.url.path) for request in requests] == [("GET", WORKSPACE_STATUS_PATH)]


@pytest.mark.parametrize(
    "status_body",
    [
        {"schema": 2, "template_ref": "", "operations": ["sharing.read"]},
        {"schema": 2.0, "template_ref": "", "operations": ["sharing.read"]},
        {"schema": 1, "template_ref": "", "operations": ["sharing.read"], "compatibility": "2"},
        {"schema": 1, "template_ref": "", "operations": ["sharing.read"], "compatibility": None},
        {"schema": 1, "template_ref": "", "operations": {"sharing.read": {}}, "compatibility": 2},
        {"schema": 1, "template_ref": 7, "operations": ["sharing.read"], "compatibility": 2},
        {"schema": 1, "template_ref": "", "compatibility": 2},
    ],
    ids=[
        "a-newer-schema",
        "a-newer-schema-as-a-float",
        "a-compatibility-number-that-is-not-one",
        "a-compatibility-number-that-is-null",
        "a-higher-number-with-operations-in-another-shape",
        "a-higher-number-with-a-version-in-another-shape",
        "a-higher-number-with-no-operations",
    ],
)
def test_a_status_in_a_shape_this_build_cannot_read_is_too_new_and_never_too_old_for_the_route(
    status_body: dict[str, object],
) -> None:
    requests, client = _client(httpx2.Response(200, json=status_body))

    call = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)

    assert client.is_too_new(_AGENT_ID)
    assert call.reach is WorkspaceRouteReach.NEWER_WORKSPACE
    assert [(request.method, request.url.path) for request in requests] == [("GET", WORKSPACE_STATUS_PATH)]


@pytest.mark.parametrize("compatibility", [None, SUPPORTED_WORKSPACE_COMPATIBILITY])
def test_a_status_without_a_compatibility_number_or_with_one_this_build_knows_is_not_too_new(
    compatibility: int | None,
) -> None:
    requests, client = _client(
        workspace_status_response(compatibility=compatibility),
        httpx2.Response(200, json=_ANSWER_BY_PATH_AND_METHOD[("GET", "/api/workspace/sharing")]),
    )

    assert not client.is_too_new(_AGENT_ID)
    assert client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS).reach is WorkspaceRouteReach.SERVED
    assert len(requests) == 2


def test_a_workspace_read_as_too_new_is_still_too_new_once_it_stops_answering_its_status() -> None:
    now = [1000.0]
    requests, handler = answering_forward(
        too_new_workspace_status_response(),
        httpx2.ConnectError("refused"),
        httpx2.Response(503, headers={PROXY_REASON_HEADER: "NO_ROUTE"}),
    )
    client = WorkspaceRoutesClient(route=make_fake_workspace_service_forward_route(handler), clock=lambda: now[0])
    assert client.is_too_new(_AGENT_ID)

    now[0] += STATUS_KEPT_SECONDS + 1
    is_too_new_when_refused = client.is_too_new(_AGENT_ID)
    call_when_the_forward_has_no_route = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)

    assert is_too_new_when_refused
    assert call_when_the_forward_has_no_route.reach is WorkspaceRouteReach.NEWER_WORKSPACE
    assert call_when_the_forward_has_no_route.failure_detail == NEWER_WORKSPACE_SENTENCE
    assert [request.url.path for request in requests] == [WORKSPACE_STATUS_PATH] * 3


def test_a_workspace_read_as_too_new_is_still_too_new_when_it_answers_its_status_with_no_status() -> None:
    requests, client = _client(too_new_workspace_status_response(), httpx2.Response(404, json={"detail": "Not found"}))
    assert client.is_too_new(_AGENT_ID)

    client.forget_status(_AGENT_ID)
    call = client.call(_AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)

    # A 404 is what a shell from before the routes answers, and must not send this one the older commands.
    assert client.is_too_new(_AGENT_ID)
    assert call.reach is WorkspaceRouteReach.NEWER_WORKSPACE
    assert [request.url.path for request in requests] == [WORKSPACE_STATUS_PATH] * 2


def test_a_workspace_that_could_never_be_asked_for_its_status_is_not_too_new() -> None:
    _, client = _client(httpx2.ConnectError("refused"))

    assert not client.is_too_new(_AGENT_ID)


def test_a_workspace_stops_being_too_new_when_its_status_names_a_number_this_build_knows() -> None:
    requests, client = _client(
        too_new_workspace_status_response(),
        workspace_status_response(compatibility=SUPPORTED_WORKSPACE_COMPATIBILITY),
    )
    assert client.is_too_new(_AGENT_ID)

    client.forget_status(_AGENT_ID)

    assert not client.is_too_new(_AGENT_ID)
    assert len(requests) == 2


def test_only_the_workspace_whose_status_names_a_higher_number_is_too_new() -> None:
    other_agent_id = AgentId.generate()
    _, client = _client(too_new_workspace_status_response(), workspace_status_response())

    assert client.is_too_new(_AGENT_ID)
    assert not client.is_too_new(other_agent_id)
    assert is_workspace_too_new(client, _AGENT_ID)
    assert not is_workspace_too_new(client, other_agent_id)


def test_an_app_with_no_forward_reads_no_workspace_as_too_new() -> None:
    assert not is_workspace_too_new(None, _AGENT_ID)


def test_the_status_names_the_checkouts_version() -> None:
    _, client = _client(workspace_status_response(template_ref="minds-v0.11.0"))

    status = client.read_status(_AGENT_ID).status

    assert status is not None
    assert status.template_ref == "minds-v0.11.0"


# this tests: IF a status carries how the workspace's initial data stands THEN: the member is read as it is, a
# status without it reads as a template from before the initial data, and a state this build does not know
# leaves the rest of the status readable
def test_the_status_says_how_the_initial_data_stands_and_a_template_from_before_it_says_nothing() -> None:
    _requests, applied = _client(workspace_status_response(initial_data=applied_initial_data_status()))
    _requests, failed = _client(
        workspace_status_response(
            initial_data={"state": "FAILED", "detail": "timezone: 'Nowhere' is not a timezone", "applied_at": None}
        )
    )
    _requests, from_before = _client(workspace_status_response())
    _requests, newer_state = _client(
        workspace_status_response(initial_data={"state": "PARTLY_APPLIED", "detail": "", "applied_at": None})
    )

    applied_status = applied.read_status(_AGENT_ID).status
    failed_status = failed.read_status(_AGENT_ID).status
    from_before_status = from_before.read_status(_AGENT_ID).status
    newer_state_read = newer_state.read_status(_AGENT_ID)

    assert applied_status is not None and applied_status.initial_data is not None
    assert applied_status.initial_data.state == WorkspaceInitialDataState.APPLIED
    assert applied_status.initial_data.applied_at == 1_790_000_000.0
    assert failed_status is not None and failed_status.initial_data is not None
    assert failed_status.initial_data.state == WorkspaceInitialDataState.FAILED
    assert failed_status.initial_data.detail == "timezone: 'Nowhere' is not a timezone"
    assert from_before_status is not None and from_before_status.initial_data is None
    assert newer_state_read.reach is WorkspaceRouteReach.SERVED
    assert newer_state_read.status is not None and newer_state_read.status.initial_data is not None
    assert newer_state_read.status.initial_data.state == "PARTLY_APPLIED"
    assert newer_state_read.is_serving(WorkspaceOperation.BACKUPS_READ)


def test_the_backup_state_is_read_with_its_setup_and_the_holder_of_its_lease() -> None:
    _requests, client = _client(workspace_status_response(), httpx2.Response(200, json=_BACKUP_STATE))

    state = client.call(_AGENT_ID, READ_BACKUPS, None, _TIMEOUT_SECONDS).answer

    assert state is not None
    assert state.destination is WorkspaceBackupDestination.IMBUE_CLOUD
    assert state.setup.state is WorkspaceBackupSetupState.FAILED
    assert (state.setup.detail, state.setup.retry_at) == ("the store refused", 62.0)
    assert state.lease is not None and state.lease.holder == "setup"


def test_the_backup_state_of_a_workspace_that_says_nothing_of_its_runs_reads_none() -> None:
    _requests, client = _client(workspace_status_response(), httpx2.Response(200, json=_BACKUP_STATE))

    state = client.call(_AGENT_ID, READ_BACKUPS, None, _TIMEOUT_SECONDS).answer

    assert state is not None and state.runs is None


def test_the_backup_state_is_read_with_how_its_runs_stand() -> None:
    answered_runs = {
        "state": "OUT_OF_STORAGE",
        "last_success_at": 5.0,
        "last_failure_at": 9.0,
        "failure_detail": "full",
    }
    _requests, client = _client(
        workspace_status_response(), httpx2.Response(200, json={**_BACKUP_STATE, "runs": answered_runs})
    )

    state = client.call(_AGENT_ID, READ_BACKUPS, None, _TIMEOUT_SECONDS).answer

    assert state is not None and state.runs is not None
    assert state.runs.state is WorkspaceBackupRunState.OUT_OF_STORAGE


@pytest.mark.parametrize(
    "answered_runs",
    [
        pytest.param(None, id="null"),
        pytest.param({"state": "PAUSED", "last_success_at": None}, id="a-state-this-build-does-not-know"),
        pytest.param({"last_success_at": 5.0}, id="no-state"),
        pytest.param({"state": ["FAILING"]}, id="a-state-that-is-not-a-string"),
        pytest.param("FAILING", id="not-an-object"),
    ],
)
def test_runs_this_build_cannot_read_leave_the_rest_of_the_backup_state_read(answered_runs: object) -> None:
    _requests, client = _client(
        workspace_status_response(), httpx2.Response(200, json={**_BACKUP_STATE, "runs": answered_runs})
    )

    call = client.call(_AGENT_ID, READ_BACKUPS, None, _TIMEOUT_SECONDS)

    assert call.reach is WorkspaceRouteReach.SERVED
    assert call.answer is not None and call.answer.runs is None
    assert call.answer.setup.state is WorkspaceBackupSetupState.FAILED


def test_a_backup_state_built_with_its_runs_keeps_them() -> None:
    runs = WorkspaceBackupRuns(state=WorkspaceBackupRunState.STALE)

    state = WorkspaceBackupState.model_validate({**_BACKUP_STATE, "runs": runs})

    assert state.runs == runs


def test_a_destination_request_carries_the_storage_as_the_route_takes_it_with_its_token_whole() -> None:
    requests, client = _client(workspace_status_response(), httpx2.Response(202, json=_BACKUP_STATE))
    body = WorkspaceBackupDestinationRequest(
        destination=WorkspaceBackupDestination.IMBUE_CLOUD,
        imbue_cloud_storage=WorkspaceImbueCloudStorage(
            repository_url="rest:https://store.example/user/agent/", rest_username="agent", rest_password="tok"
        ),
        own_storage=None,
    )

    call = client.call(_AGENT_ID, WRITE_BACKUP_DESTINATION, body, _TIMEOUT_SECONDS)

    assert (call.reach, call.status_code) == (WorkspaceRouteReach.SERVED, 202)
    assert json.loads(requests[1].content) == {
        "destination": "IMBUE_CLOUD",
        "imbue_cloud_storage": {
            "repository_url": "rest:https://store.example/user/agent/",
            "rest_username": "agent",
            "rest_password": "tok",
        },
        "own_storage": None,
    }


def test_a_workspace_sets_up_its_own_backups_when_its_status_names_the_destination_route() -> None:
    _requests, serving = _client(workspace_status_response())
    others = [o for o in WorkspaceOperation if o is not WorkspaceOperation.BACKUPS_DESTINATION_WRITE]
    _requests, older = _client(workspace_status_response(others))
    _requests, unreachable = _client(httpx2.ConnectError("refused"))
    _requests, faulty = _client(httpx2.Response(503))

    assert is_workspace_setting_up_its_own_backups(serving, _AGENT_ID) is True
    assert is_workspace_setting_up_its_own_backups(older, _AGENT_ID) is False
    # A workspace that could not be asked may be either kind, which is not a no.
    assert is_workspace_setting_up_its_own_backups(unreachable, _AGENT_ID) is None
    assert is_workspace_setting_up_its_own_backups(faulty, _AGENT_ID) is None
    assert is_workspace_setting_up_its_own_backups(None, _AGENT_ID) is False


def test_a_grants_request_carries_the_document_and_the_identities() -> None:
    requests, client = _client(workspace_status_response(), _answer_of(REPLACE_GRANTS))
    request = ReplaceWorkspaceGrantsRequest(
        grants=WorkspaceGrantsRequest(
            workspace=WorkspaceGrantListRequest(users=("user-1",), emails=("bob@example.com",), email_domains=()),
            services={"web": WorkspaceGrantListRequest(users=(), emails=(), email_domains=("example.org",))},
        ),
        identities={"user-1": WorkspaceGrantedIdentity(email="erin@example.com", display_name=None)},
    )

    client.call(_AGENT_ID, REPLACE_GRANTS, request, _TIMEOUT_SECONDS)

    assert json.loads(requests[1].content) == {
        "grants": {
            "workspace": {"users": ["user-1"], "emails": ["bob@example.com"], "email_domains": []},
            "services": {"web": {"users": [], "emails": [], "email_domains": ["example.org"]}},
        },
        "identities": {"user-1": {"email": "erin@example.com", "display_name": None}},
    }


def test_a_route_that_takes_no_document_is_sent_none() -> None:
    requests, client = _client(workspace_status_response(), _answer_of(READ_UPDATE))

    client.call(_AGENT_ID, READ_UPDATE, None, _TIMEOUT_SECONDS)

    assert requests[1].url.query == b""
    assert requests[1].content == b""


def test_the_update_read_answers_what_the_workspace_worked_out_and_its_run_record_beside_it() -> None:
    _, client = _client(workspace_status_response(), _answer_of(READ_UPDATE))

    state = client.call(_AGENT_ID, READ_UPDATE, None, _TIMEOUT_SECONDS).answer

    assert state is not None and state.run is not None
    assert (state.activity, state.run.chat_agent_name, state.run.chat_id, state.run.started_at) == (
        UpdateActivity.RUNNING,
        "Update-to-v0.11.0",
        "agent-chat-1",
        1_795_000_000.0,
    )
    assert state.run_record == {"chat_agent_name": "Update-to-v0.11.0", "started_at": 1_795_000_000.0}


def test_an_update_read_in_the_shape_of_an_earlier_template_is_a_failure_and_not_a_misread_run() -> None:
    earlier = httpx2.Response(200, json={"schedule": None, "run": {"chat_agent_name": "Update-to-v0.11.0"}})
    _, client = _client(workspace_status_response(), earlier)

    call = client.call(_AGENT_ID, READ_UPDATE, None, _TIMEOUT_SECONDS)

    assert (call.reach, call.answer) == (WorkspaceRouteReach.FAILED, None)


def test_an_app_with_no_forward_serves_nothing_so_every_caller_runs_its_command() -> None:
    call = call_workspace_route(None, _AGENT_ID, READ_SHARING, None, _TIMEOUT_SECONDS)

    assert call.reach is WorkspaceRouteReach.NOT_SERVED
