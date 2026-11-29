import json
from pathlib import Path

import httpx2
import pytest

from imbue.minds.desktop_client.testing import ForwardAnswer
from imbue.minds.desktop_client.testing import WORKSPACE_STATUS_NOT_FOUND
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import too_new_workspace_status_response
from imbue.minds.desktop_client.testing import update_command_answer
from imbue.minds.desktop_client.testing import update_command_exec_result
from imbue.minds.desktop_client.testing import update_program_invocation
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.testing import workspace_status_response
from imbue.minds.desktop_client.testing import workspace_update_cancelled_response
from imbue.minds.desktop_client.testing import workspace_update_outcome_response
from imbue.minds.desktop_client.testing import workspace_update_run_body
from imbue.minds.desktop_client.testing import workspace_update_state_body
from imbue.minds.desktop_client.update_status import UpdateArmOutcome
from imbue.minds.desktop_client.update_workspace_calls import UpdateStartWait
from imbue.minds.desktop_client.update_workspace_calls import arm_update_in_workspace
from imbue.minds.desktop_client.update_workspace_calls import cancel_update_schedule_in_workspace
from imbue.minds.desktop_client.update_workspace_calls import read_update_facts_in_workspace
from imbue.minds.desktop_client.update_workspace_calls import skip_update_in_workspace
from imbue.minds.desktop_client.update_workspace_calls import start_update_in_workspace
from imbue.minds.desktop_client.update_workspace_command import UpdateCommandCall
from imbue.minds.desktop_client.update_workspace_command import UpdateCommandReach
from imbue.minds.desktop_client.update_workspace_command import UpdateWorkspaceFacts
from imbue.minds.desktop_client.update_workspace_command import UpdateWorkspaceSettings
from imbue.minds.desktop_client.update_workspace_command import UtcUpdateWindow
from imbue.minds.desktop_client.update_workspace_command import parse_update_command_result
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.desktop_client.workspace_routes import WorkspaceOperation
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr_forward.proxy_pages import PROXY_REASON_HEADER

_AGENT_ID = AgentId.generate()
_ADDRESS = str(_AGENT_ID)
_SETTINGS = UpdateWorkspaceSettings(
    ceiling_ref="minds-v0.11.0",
    window=UtcUpdateWindow(start_minute_utc=420, length_minutes=240),
    is_backup_configured=True,
)
# Long enough that a start whose outcome does arrive is never cut short by a slow machine.
_AMPLE_WAIT = UpdateStartWait(wait_seconds=30.0, poll_interval_seconds=0.01)
# For a start whose outcome is meant never to arrive.
_QUICK_WAIT = UpdateStartWait(wait_seconds=0.3, poll_interval_seconds=0.01)

_READ = ("GET", "/api/workspace/update")
_START = ("POST", "/api/workspace/update/start")
_ARM = ("PUT", "/api/workspace/update/schedule")
_CANCEL = ("DELETE", "/api/workspace/update/schedule")
_SKIP = ("POST", "/api/workspace/update/skip")

_UNREACHABLE = httpx2.Response(502, headers={PROXY_REASON_HEADER: "UNREACHABLE"})
_ROUTE_FAILURE = httpx2.Response(500, json={"detail": "the update state could not be written", "code": "WRITE_FAILED"})
_SCHEDULE = {
    "schema": 1,
    "armed_at": 1_795_000_000.0,
    "ceiling": "minds-v0.10.0",
    "window_start_minute_utc": 420,
    "window_length_minutes": 240,
    "override_ref": "",
    "is_auto_armed": False,
}


def _state_answer(last_start: dict[str, object] | None = None) -> httpx2.Response:
    return httpx2.Response(200, json=workspace_update_state_body(last_start=last_start))


def _start_attempt(outcome: str | None) -> dict[str, object]:
    return {
        "attempt_id": "attempt-1",
        "outcome": outcome,
        "detail": "",
        "chat_agent_name": "Update-to-v0.11.0" if outcome == "CREATED" else "",
        "chat_id": "agent-chat-1" if outcome == "CREATED" else "",
    }


def _start(
    answers: dict[tuple[str, str], ForwardAnswer | list[ForwardAnswer]],
    caller: RecordingMngrCaller,
    start_wait: UpdateStartWait = _AMPLE_WAIT,
) -> tuple[list[httpx2.Request], UpdateCommandCall]:
    requests, handler = routing_workspace_forward(answers)
    call = start_update_in_workspace(
        caller, make_fake_workspace_routes_client(handler), _AGENT_ID, _ADDRESS, _SETTINGS, "", start_wait
    )
    return requests, call


def test_a_start_is_answered_at_once_and_its_outcome_read_until_the_chat_is_created() -> None:
    caller = RecordingMngrCaller()
    requests, call = _start(
        {
            _START: workspace_update_outcome_response(202, "STARTING", attempt_id="attempt-1"),
            _READ: [
                _state_answer(last_start=_start_attempt(None)),
                _UNREACHABLE,
                _state_answer(last_start=_start_attempt("CREATED")),
            ],
        },
        caller,
    )

    assert call.reach is UpdateCommandReach.ANSWERED
    assert call.payload == {
        "outcome": "CREATED",
        "detail": "",
        "chat_agent_name": "Update-to-v0.11.0",
        "chat_id": "agent-chat-1",
    }
    assert workspace_route_requests(requests) == [_START, _READ, _READ, _READ]
    assert json.loads(requests[1].content) == {
        "ceiling": "minds-v0.11.0",
        "override_ref": "",
        "is_backup_configured": True,
    }
    assert caller.calls == []


def test_a_start_the_workspace_declines_is_answered_with_its_outcome_and_nothing_is_awaited() -> None:
    caller = RecordingMngrCaller()
    declined = workspace_update_outcome_response(200, "NEEDS_SIGN_IN", detail="No AI account is signed in.")

    requests, call = _start({_START: declined}, caller)

    assert call.reach is UpdateCommandReach.ANSWERED
    assert call.payload is not None
    assert call.payload["outcome"] == "NEEDS_SIGN_IN"
    assert workspace_route_requests(requests) == [_START]
    assert caller.calls == []


def test_a_start_that_finds_a_run_under_way_answers_the_chat_and_start_the_workspaces_state_shows() -> None:
    caller = RecordingMngrCaller()
    run = workspace_update_run_body("Update-to-v0.11.0", chat_id="agent-chat-1", started_at=1_795_000_000.0)
    under_way = workspace_update_outcome_response(
        200, "ALREADY_RUNNING", state=workspace_update_state_body("RUNNING", run=run)
    )

    requests, call = _start({_START: under_way}, caller)

    assert call.payload is not None
    result = parse_update_command_result(call.payload)
    assert (result.outcome, result.chat_agent_name, result.chat_id) == (
        UpdateArmOutcome.ALREADY_RUNNING,
        "Update-to-v0.11.0",
        "agent-chat-1",
    )
    assert result.run_started_at is not None and result.run_started_at.timestamp() == 1_795_000_000.0
    assert workspace_route_requests(requests) == [_START]


def test_a_start_refused_while_the_state_shows_a_run_that_is_over_names_no_run_under_way() -> None:
    caller = RecordingMngrCaller()
    over = {**workspace_update_run_body("Update-to-v0.10.0", chat_id="agent-chat-0"), "verdict": "STUCK"}
    held = workspace_update_outcome_response(
        200, "ALREADY_RUNNING", state=workspace_update_state_body("IDLE", run=over)
    )

    _, call = _start({_START: held}, caller)

    assert call.payload is not None
    result = parse_update_command_result(call.payload)
    assert (result.outcome, result.chat_agent_name, result.chat_id, result.run_started_at) == (
        UpdateArmOutcome.ALREADY_RUNNING,
        "",
        "",
        None,
    )


def test_a_start_answered_without_the_workspaces_state_is_a_failed_answer() -> None:
    caller = RecordingMngrCaller()
    without_state = httpx2.Response(202, json={"outcome": "STARTING", "detail": "", "attempt_id": "attempt-1"})

    requests, call = _start({_START: without_state}, caller)

    assert call.payload is not None
    assert call.payload["outcome"] == "CREATE_FAILED"
    assert workspace_route_requests(requests) == [_START]
    assert caller.calls == []


def test_a_start_whose_outcome_never_arrives_gives_no_answer() -> None:
    caller = RecordingMngrCaller()
    requests, call = _start(
        {
            _START: workspace_update_outcome_response(202, "STARTING", attempt_id="attempt-1"),
            _READ: _state_answer(last_start=_start_attempt(None)),
        },
        caller,
        start_wait=_QUICK_WAIT,
    )

    assert call.reach is UpdateCommandReach.NO_ANSWER
    assert call.payload is None
    assert len(workspace_route_requests(requests)) > 2
    assert caller.calls == []


def test_a_start_route_that_fails_is_a_failed_answer_and_the_command_is_not_run() -> None:
    caller = RecordingMngrCaller()

    _, call = _start({_START: _ROUTE_FAILURE}, caller)

    assert call.reach is UpdateCommandReach.ANSWERED
    assert call.payload == {"outcome": "CREATE_FAILED", "detail": "the update state could not be written"}
    assert caller.calls == []


def test_a_start_that_does_not_reach_the_workspace_says_so_for_its_caller_to_start_the_workspace() -> None:
    caller = RecordingMngrCaller()

    _, call = _start({_START: _UNREACHABLE}, caller)

    assert call.reach is UpdateCommandReach.NOT_REACHED
    assert call.failure_detail == "the forward answered UNREACHABLE"
    assert caller.calls == []


def test_a_start_in_a_workspace_from_before_the_routes_runs_the_update_program() -> None:
    caller = RecordingMngrCaller(result=update_command_answer("CREATED", chat_agent_name="Update-to-v0.11.0"))
    requests, handler = routing_workspace_forward({}, status=WORKSPACE_STATUS_NOT_FOUND)

    call = start_update_in_workspace(
        caller, make_fake_workspace_routes_client(handler), _AGENT_ID, _ADDRESS, _SETTINGS, "main", _AMPLE_WAIT
    )

    assert call.reach is UpdateCommandReach.ANSWERED
    (argv,) = caller.calls
    mode, flags = update_program_invocation(argv)
    assert (mode, flags["--override"], flags["--ceiling"]) == ("now", "main", "minds-v0.11.0")
    assert workspace_route_requests(requests) == []


def test_an_arm_sends_every_setting_and_answers_the_schedule_it_armed() -> None:
    caller = RecordingMngrCaller()
    requests, handler = routing_workspace_forward({_ARM: workspace_update_outcome_response(200, "ARMED")})

    call = arm_update_in_workspace(
        caller,
        make_fake_workspace_routes_client(handler),
        _AGENT_ID,
        _ADDRESS,
        _SETTINGS,
        "minds-v0.10.5",
        is_auto_armed=True,
    )

    assert call.reach is UpdateCommandReach.ANSWERED
    assert call.payload is not None
    result = parse_update_command_result(call.payload)
    assert result.outcome is UpdateArmOutcome.ARMED
    assert result.schedule is not None and result.schedule.armed_at is not None
    assert (
        result.schedule.ceiling_ref,
        result.schedule.override_ref,
        result.schedule.target_ref,
        result.schedule.is_auto_armed,
        result.schedule.window_start_minute_utc,
        result.schedule.window_length_minutes,
    ) == ("minds-v0.11.0", "minds-v0.10.5", "minds-v0.10.5", True, 420, 240)
    assert json.loads(requests[-1].content) == {
        "ceiling": "minds-v0.11.0",
        "window_start_minute_utc": 420,
        "window_length_minutes": 240,
        "is_backup_configured": True,
        "override_ref": "minds-v0.10.5",
        "is_auto_armed": True,
    }
    assert caller.calls == []


def test_an_arm_the_workspace_declines_answers_its_outcome_and_no_schedule() -> None:
    caller = RecordingMngrCaller()
    _, handler = routing_workspace_forward(
        {_ARM: workspace_update_outcome_response(200, "NO_CRON", detail="cron is not there")}
    )

    call = arm_update_in_workspace(
        caller, make_fake_workspace_routes_client(handler), _AGENT_ID, _ADDRESS, _SETTINGS, "", is_auto_armed=False
    )

    assert call.payload is not None
    result = parse_update_command_result(call.payload)
    assert (result.outcome, result.detail, result.schedule) == (UpdateArmOutcome.NO_CRON, "cron is not there", None)
    assert caller.calls == []


@pytest.mark.parametrize(
    ("arm_answer", "expected_reach", "expected_outcome"),
    [
        (_ROUTE_FAILURE, UpdateCommandReach.ANSWERED, "CREATE_FAILED"),
        (
            httpx2.Response(400, json={"detail": "bad", "code": "INVALID_REQUEST"}),
            UpdateCommandReach.ANSWERED,
            "CREATE_FAILED",
        ),
        (_UNREACHABLE, UpdateCommandReach.NOT_REACHED, None),
        (httpx2.ReadTimeout("timed out"), UpdateCommandReach.NOT_REACHED, None),
    ],
)
def test_an_arm_that_fails_or_is_not_reached_runs_no_command(
    arm_answer: ForwardAnswer, expected_reach: UpdateCommandReach, expected_outcome: str | None
) -> None:
    caller = RecordingMngrCaller()
    _, handler = routing_workspace_forward({_ARM: arm_answer})

    call = arm_update_in_workspace(
        caller, make_fake_workspace_routes_client(handler), _AGENT_ID, _ADDRESS, _SETTINGS, "", is_auto_armed=False
    )

    assert call.reach is expected_reach
    assert (call.payload or {}).get("outcome") == expected_outcome
    assert caller.calls == []


def test_an_arm_in_a_workspace_from_before_the_routes_runs_the_update_program() -> None:
    caller = RecordingMngrCaller(result=update_command_answer("ARMED", schedule=_SCHEDULE))
    _, handler = routing_workspace_forward({}, status=WORKSPACE_STATUS_NOT_FOUND)

    call = arm_update_in_workspace(
        caller, make_fake_workspace_routes_client(handler), _AGENT_ID, _ADDRESS, _SETTINGS, "", is_auto_armed=False
    )

    assert call.reach is UpdateCommandReach.ANSWERED
    assert update_program_invocation(caller.calls[0])[0] == "arm"


def test_a_cancel_goes_to_the_route_and_a_failed_one_is_not_confirmed() -> None:
    caller = RecordingMngrCaller()
    requests, handler = routing_workspace_forward(
        {
            _CANCEL: [
                workspace_update_cancelled_response(),
                _ROUTE_FAILURE,
                _UNREACHABLE,
            ]
        }
    )
    client = make_fake_workspace_routes_client(handler)

    cancelled = cancel_update_schedule_in_workspace(caller, client, _AGENT_ID, _ADDRESS)
    failed = cancel_update_schedule_in_workspace(caller, client, _AGENT_ID, _ADDRESS)
    not_reached = cancel_update_schedule_in_workspace(caller, client, _AGENT_ID, _ADDRESS)

    assert (cancelled.reach, cancelled.payload) == (UpdateCommandReach.ANSWERED, {"is_cancelled": True})
    assert failed.reach is UpdateCommandReach.CUT_OFF
    assert not_reached.reach is UpdateCommandReach.NOT_REACHED
    assert workspace_route_requests(requests) == [_CANCEL, _CANCEL, _CANCEL]
    assert caller.calls == []


def test_a_cancel_in_a_workspace_from_before_the_routes_runs_the_update_program() -> None:
    caller = RecordingMngrCaller(result=update_command_exec_result({"mode": "cancel", "is_cancelled": True}))
    _, handler = routing_workspace_forward({}, status=WORKSPACE_STATUS_NOT_FOUND)

    call = cancel_update_schedule_in_workspace(caller, make_fake_workspace_routes_client(handler), _AGENT_ID, _ADDRESS)

    assert call.reach is UpdateCommandReach.ANSWERED
    assert update_program_invocation(caller.calls[0])[0] == "cancel"


def test_a_skip_is_one_request_and_is_left_to_the_caller_where_the_workspace_serves_none() -> None:
    requests, handler = routing_workspace_forward({_SKIP: workspace_update_cancelled_response()})
    _, older_handler = routing_workspace_forward({}, status=WORKSPACE_STATUS_NOT_FOUND)

    skip = skip_update_in_workspace(
        make_fake_workspace_routes_client(handler), _AGENT_ID, "minds-v0.11.0", 1_795_000_000.0
    )
    older = skip_update_in_workspace(
        make_fake_workspace_routes_client(older_handler), _AGENT_ID, "minds-v0.11.0", 1_795_000_000.0
    )

    assert skip is not None
    assert (skip.reach, skip.payload) == (UpdateCommandReach.ANSWERED, {"is_cancelled": True})
    assert json.loads(requests[-1].content) == {"target_ref": "minds-v0.11.0", "skipped_at": 1_795_000_000.0}
    assert older is None
    assert skip_update_in_workspace(None, _AGENT_ID, "minds-v0.11.0", 1.0) is None


def _read(
    tmp_path: Path,
    answers: dict[tuple[str, str], ForwardAnswer | list[ForwardAnswer]],
    caller: RecordingMngrCaller,
    facts_cache: WorkspaceFactsCache | None = None,
    is_sign_in_checked: bool = False,
    status: ForwardAnswer | None = None,
) -> tuple[list[httpx2.Request], UpdateWorkspaceFacts | None, WorkspaceFactsCache]:
    requests, handler = routing_workspace_forward(answers, status=status)
    cache = facts_cache if facts_cache is not None else WorkspaceFactsCache(records_dir=tmp_path / "facts")
    facts = read_update_facts_in_workspace(
        caller,
        make_fake_workspace_routes_client(handler),
        _AGENT_ID,
        _ADDRESS,
        _SETTINGS,
        cache,
        is_sign_in_checked=is_sign_in_checked,
    )
    return requests, facts, cache


@pytest.mark.parametrize(
    "status",
    [
        workspace_status_response(),
        too_new_workspace_status_response(),
        httpx2.Response(502, headers={PROXY_REASON_HEADER: "UNREACHABLE"}),
        httpx2.ConnectError("refused"),
    ],
    ids=["serves-its-update-read", "too-new", "forward-unreachable", "no-answer"],
)
def test_a_workspace_that_is_not_one_from_before_the_routes_is_left_unread(
    tmp_path: Path, status: ForwardAnswer
) -> None:
    caller = RecordingMngrCaller(result=update_command_exec_result({"mode": "read", "schedule": None, "run": None}))

    requests, facts, _ = _read(tmp_path, {_READ: _state_answer()}, caller, status=status)

    assert facts is None
    assert workspace_route_requests(requests) == []
    assert caller.calls == []


def test_a_workspace_that_serves_routes_but_no_update_read_is_read_by_the_update_program(tmp_path: Path) -> None:
    caller = RecordingMngrCaller(result=update_command_exec_result({"mode": "read", "schedule": None, "run": None}))
    status = workspace_status_response([WorkspaceOperation.SHARING_READ])

    requests, facts, _ = _read(tmp_path, {}, caller, status=status)

    assert facts is not None
    assert update_program_invocation(caller.calls[0])[0] == "read"
    assert workspace_route_requests(requests) == []


def test_a_read_the_update_program_does_not_answer_answers_nothing(tmp_path: Path) -> None:
    caller = RecordingMngrCaller()

    _, facts, _ = _read(tmp_path, {}, caller, status=WORKSPACE_STATUS_NOT_FOUND)

    assert facts is None
    assert len(caller.calls) == 1


def test_a_read_of_a_workspace_from_before_the_routes_runs_the_update_program_with_the_queued_writes(
    tmp_path: Path,
) -> None:
    caller = RecordingMngrCaller(result=update_command_exec_result({"mode": "read", "schedule": None, "run": None}))
    cache = WorkspaceFactsCache(records_dir=tmp_path / "facts")
    cache.record_skip(_AGENT_ID, "minds-v0.10.0")

    requests, facts, _ = _read(tmp_path, {}, caller, facts_cache=cache, status=WORKSPACE_STATUS_NOT_FOUND)

    assert facts is not None
    mode, flags = update_program_invocation(caller.calls[0])
    assert (mode, flags["--skip-target"]) == ("read", "minds-v0.10.0")
    assert workspace_route_requests(requests) == []
