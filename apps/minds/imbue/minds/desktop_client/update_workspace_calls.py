"""Every update action the app takes on a workspace, through the workspace's own routes or the update program.

A workspace on a template with the workspace routes (``workspace_routes``) starts, schedules, cancels and
skips its updates over HTTP, with its own dispatcher; one on an older template still gets the app's update
program through ``mngr exec`` (``update_workspace_command``). Each function here chooses between the two and
answers the same ``UpdateCommandCall`` either way, so what a caller does with an answer does not depend on how
it travelled:

- a route that was not reached reads as ``NOT_REACHED``, as a command that never reached the workspace does;
- a route that failed, or refused what it was sent, is reported as a failed answer and the command is not run;
- starting an update answers at once in the workspace, so the start is followed by reading its outcome for as
  long as the command is waited for.
"""

import time
from typing import Final
from typing import assert_never

from loguru import logger
from pydantic import Field
from tenacity import Retrying
from tenacity import retry_if_exception_type
from tenacity import stop_after_delay
from tenacity import wait_fixed

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.in_workspace_mngr import FAILURE_DETAIL_MAX_CHARS
from imbue.minds.desktop_client.update_status import IN_FLIGHT_ACTIVITIES
from imbue.minds.desktop_client.update_status import UpdateArmOutcome
from imbue.minds.desktop_client.update_workspace_command import ARM_TIMEOUT_SECONDS
from imbue.minds.desktop_client.update_workspace_command import CANCEL_TIMEOUT_SECONDS
from imbue.minds.desktop_client.update_workspace_command import NOW_TIMEOUT_SECONDS
from imbue.minds.desktop_client.update_workspace_command import UpdateCommandCall
from imbue.minds.desktop_client.update_workspace_command import UpdateCommandReach
from imbue.minds.desktop_client.update_workspace_command import UpdateWorkspaceFacts
from imbue.minds.desktop_client.update_workspace_command import UpdateWorkspaceSettings
from imbue.minds.desktop_client.update_workspace_command import arm_update
from imbue.minds.desktop_client.update_workspace_command import cancel_update_schedule
from imbue.minds.desktop_client.update_workspace_command import parse_update_workspace_facts
from imbue.minds.desktop_client.update_workspace_command import read_update_facts
from imbue.minds.desktop_client.update_workspace_command import start_update_now
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.desktop_client.workspace_routes import ARM_UPDATE_SCHEDULE
from imbue.minds.desktop_client.workspace_routes import CANCEL_UPDATE_SCHEDULE
from imbue.minds.desktop_client.workspace_routes import READ_UPDATE
from imbue.minds.desktop_client.workspace_routes import SKIP_UPDATE
from imbue.minds.desktop_client.workspace_routes import START_UPDATE
from imbue.minds.desktop_client.workspace_routes import WorkspaceOperation
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteCall
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteReach
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateOutcome
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateScheduleRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateSkipRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateStartRequest
from imbue.minds.desktop_client.workspace_routes import call_workspace_route
from imbue.minds.errors import MindError
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.mngr.primitives import AgentId

# The outcome a start answers once its checks passed and the update's chat is being created.
_OUTCOME_STARTING: Final[str] = "STARTING"
# How long one read of a start's outcome may take: a workspace's shell answering from its own files.
_START_OUTCOME_READ_TIMEOUT_SECONDS: Final[float] = 30.0
_START_OUTCOME_POLL_INTERVAL_SECONDS: Final[float] = 3.0
_START_NEVER_ANSWERED_DETAIL: Final[str] = "The workspace did not say how starting the update went in time."


class UpdateStartWait(FrozenModel):
    """How long a start's outcome is waited for in a workspace that answers the start at once."""

    wait_seconds: float = Field(default=NOW_TIMEOUT_SECONDS, description="As long as the start command is allowed")
    poll_interval_seconds: float = Field(
        default=_START_OUTCOME_POLL_INTERVAL_SECONDS, description="The wait between reads of the start's outcome"
    )


class _UpdateStartStillRunningError(MindError):
    """The workspace has not recorded how its start attempt went yet."""


def _failed_answer(detail: str) -> UpdateCommandCall:
    """A route's own failure or refusal, as the answer a failed command gives."""
    return UpdateCommandCall(
        reach=UpdateCommandReach.ANSWERED,
        payload={"outcome": UpdateArmOutcome.CREATE_FAILED.value, "detail": detail[:FAILURE_DETAIL_MAX_CHARS]},
    )


def _command_payload_of_route_answer(answer: WorkspaceUpdateOutcome) -> dict[str, object]:
    """A start's or an arm's answer in the fields the update program's answer carries.

    The run an ALREADY_RUNNING answer is about is the one the answer's state shows under way. A run the state
    shows that is over is not it: the workspace also answers so for another flow's hold on the update.
    """
    payload: dict[str, object] = {"outcome": answer.outcome, "detail": answer.detail, "attempt_id": answer.attempt_id}
    run = answer.state.run
    if run is not None and answer.state.activity in IN_FLIGHT_ACTIVITIES:
        payload["chat_agent_name"] = run.chat_agent_name
        payload["chat_id"] = run.chat_id
        payload["run_started_at"] = run.started_at
    return payload


def _command_call_of_route(
    call: WorkspaceRouteCall[WorkspaceUpdateOutcome],
) -> UpdateCommandCall | None:
    """What a start or an arm sent to its route came to; None when the workspace serves no such route."""
    match call.reach:
        case WorkspaceRouteReach.NOT_SERVED:
            return None
        case WorkspaceRouteReach.NOT_REACHED:
            return UpdateCommandCall(
                reach=UpdateCommandReach.NOT_REACHED,
                payload=None,
                failure_detail=call.failure_detail[:FAILURE_DETAIL_MAX_CHARS],
            )
        case WorkspaceRouteReach.FAILED | WorkspaceRouteReach.NEWER_WORKSPACE:
            return _failed_answer(call.failure_detail)
        case WorkspaceRouteReach.SERVED:
            if call.answer is None:
                return _failed_answer(call.refusal.detail if call.refusal is not None else "")
            return UpdateCommandCall(
                reach=UpdateCommandReach.ANSWERED, payload=_command_payload_of_route_answer(call.answer)
            )
        case _ as unreachable:
            assert_never(unreachable)


def _read_start_outcome(
    workspace_routes: WorkspaceRoutesClient, agent_id: AgentId, attempt_id: str
) -> dict[str, object]:
    """The outcome of the start attempt once the workspace recorded one; raises until then."""
    call = workspace_routes.call(agent_id, READ_UPDATE, None, _START_OUTCOME_READ_TIMEOUT_SECONDS)
    last_start = call.answer.last_start if call.answer is not None else None
    if last_start is None or last_start.attempt_id != attempt_id or last_start.outcome is None:
        # Not reached counts too: the shell may be restarting, and the wait bounds how long that is tolerated.
        raise _UpdateStartStillRunningError(f"the start of an update in {agent_id} has no outcome yet")
    return {
        "outcome": last_start.outcome,
        "detail": last_start.detail,
        "chat_agent_name": last_start.chat_agent_name,
        "chat_id": last_start.chat_id,
    }


def _await_start_outcome(
    workspace_routes: WorkspaceRoutesClient, agent_id: AgentId, attempt_id: str, start_wait: UpdateStartWait
) -> UpdateCommandCall:
    try:
        payload = Retrying(
            retry=retry_if_exception_type(_UpdateStartStillRunningError),
            stop=stop_after_delay(start_wait.wait_seconds),
            wait=wait_fixed(start_wait.poll_interval_seconds),
            reraise=True,
        )(lambda: _read_start_outcome(workspace_routes, agent_id, attempt_id))
    except _UpdateStartStillRunningError:
        # Whether the chat was created is unknown, which is what a command that gave no account means.
        return UpdateCommandCall(
            reach=UpdateCommandReach.NO_ANSWER, payload=None, failure_detail=_START_NEVER_ANSWERED_DETAIL
        )
    return UpdateCommandCall(reach=UpdateCommandReach.ANSWERED, payload=payload)


def start_update_in_workspace(
    mngr_caller: MngrCaller,
    workspace_routes: WorkspaceRoutesClient | None,
    agent_id: AgentId,
    workspace_address: str,
    settings: UpdateWorkspaceSettings,
    override_ref: str,
    start_wait: UpdateStartWait,
) -> UpdateCommandCall:
    """Start an update now and answer how creating its chat went, as the ``now`` command does."""
    request = WorkspaceUpdateStartRequest(
        ceiling=settings.ceiling_ref, override_ref=override_ref, is_backup_configured=settings.is_backup_configured
    )
    started = _command_call_of_route(
        call_workspace_route(workspace_routes, agent_id, START_UPDATE, request, ARM_TIMEOUT_SECONDS)
    )
    if started is None or workspace_routes is None:
        # CLEANUP: drop this command (and the ``now`` mode it runs) once OLDEST_IN_PLACE_UPDATABLE_VERSION
        # reaches the first template release that serves the workspace routes: until then it is how a
        # workspace on an older template is updated to one that has them.
        return start_update_now(mngr_caller, workspace_address, settings, override_ref)
    payload = started.payload
    if payload is None or payload.get("outcome") != _OUTCOME_STARTING:
        return started
    return _await_start_outcome(workspace_routes, agent_id, str(payload.get("attempt_id") or ""), start_wait)


def arm_update_in_workspace(
    mngr_caller: MngrCaller,
    workspace_routes: WorkspaceRoutesClient | None,
    agent_id: AgentId,
    workspace_address: str,
    settings: UpdateWorkspaceSettings,
    override_ref: str,
    *,
    is_auto_armed: bool,
) -> UpdateCommandCall:
    """Arm the workspace's schedule and answer what that came to, as the ``arm`` command does."""
    request = WorkspaceUpdateScheduleRequest(
        ceiling=settings.ceiling_ref,
        window_start_minute_utc=settings.window.start_minute_utc,
        window_length_minutes=settings.window.length_minutes,
        is_backup_configured=settings.is_backup_configured,
        override_ref=override_ref,
        is_auto_armed=is_auto_armed,
    )
    armed = _command_call_of_route(
        call_workspace_route(workspace_routes, agent_id, ARM_UPDATE_SCHEDULE, request, ARM_TIMEOUT_SECONDS)
    )
    if armed is None:
        # CLEANUP: drop this command (and the ``arm`` mode it runs) once SECURITY_FLOOR_VERSION reaches the
        # first template release that serves the workspace routes.
        return arm_update(mngr_caller, workspace_address, settings, override_ref, is_auto_armed=is_auto_armed)
    if armed.payload is None or armed.payload.get("outcome") != UpdateArmOutcome.ARMED.value:
        return armed
    # The route answers no schedule file, and the one it wrote holds what it was sent.
    schedule_file: dict[str, object] = {
        "armed_at": time.time(),
        "ceiling": request.ceiling,
        "window_start_minute_utc": request.window_start_minute_utc,
        "window_length_minutes": request.window_length_minutes,
        "override_ref": request.override_ref,
        "is_auto_armed": request.is_auto_armed,
    }
    return UpdateCommandCall(reach=UpdateCommandReach.ANSWERED, payload={**armed.payload, "schedule": schedule_file})


def _unanswered_call(call: WorkspaceRouteCall) -> UpdateCommandCall:
    """A route call that changed nothing it could confirm: not reached, or a failure whose effect is unknown."""
    is_not_reached = call.reach is WorkspaceRouteReach.NOT_REACHED
    detail = call.failure_detail or (call.refusal.detail if call.refusal is not None else "")
    return UpdateCommandCall(
        reach=UpdateCommandReach.NOT_REACHED if is_not_reached else UpdateCommandReach.CUT_OFF,
        payload=None,
        failure_detail=detail[:FAILURE_DETAIL_MAX_CHARS],
    )


def cancel_update_schedule_in_workspace(
    mngr_caller: MngrCaller, workspace_routes: WorkspaceRoutesClient | None, agent_id: AgentId, workspace_address: str
) -> UpdateCommandCall:
    """Cancel the workspace's schedule, as the ``cancel`` command does."""
    call = call_workspace_route(workspace_routes, agent_id, CANCEL_UPDATE_SCHEDULE, None, CANCEL_TIMEOUT_SECONDS)
    if call.reach is WorkspaceRouteReach.NOT_SERVED:
        # CLEANUP: drop this command (and the ``cancel`` mode it runs) once SECURITY_FLOOR_VERSION reaches
        # the first template release that serves the workspace routes.
        return cancel_update_schedule(mngr_caller, workspace_address)
    if call.answer is None:
        return _unanswered_call(call)
    return UpdateCommandCall(reach=UpdateCommandReach.ANSWERED, payload=call.answer.model_dump(mode="json"))


def skip_update_in_workspace(
    workspace_routes: WorkspaceRoutesClient | None, agent_id: AgentId, target_ref: str, skipped_at: float
) -> UpdateCommandCall | None:
    """Cancel the workspace's schedule and record ``target_ref`` as skipped, in one request.

    None when the workspace serves no such route: the caller then cancels by command and queues the skip for
    the next read.
    """
    request = WorkspaceUpdateSkipRequest(target_ref=target_ref, skipped_at=skipped_at)
    call = call_workspace_route(workspace_routes, agent_id, SKIP_UPDATE, request, CANCEL_TIMEOUT_SECONDS)
    if call.reach is WorkspaceRouteReach.NOT_SERVED:
        return None
    if call.answer is None:
        return _unanswered_call(call)
    return UpdateCommandCall(reach=UpdateCommandReach.ANSWERED, payload=call.answer.model_dump(mode="json"))


def _is_read_by_command(workspace_routes: WorkspaceRoutesClient | None, agent_id: AgentId) -> bool:
    """Whether the sweep reads this workspace's updates with the update program.

    Only a workspace whose status says it serves no update read is: one that serves it holds its own update
    settings, and the front end reads its updates through its routes. One that is too new for this build, or
    that could not say what it serves, is not read at all.
    """
    if workspace_routes is None:
        return True
    status = workspace_routes.read_status(agent_id)
    if workspace_routes.is_status_too_new(agent_id, status) or status.reach is WorkspaceRouteReach.NOT_REACHED:
        return False
    return not status.is_serving(WorkspaceOperation.UPDATE_READ)


def read_update_facts_in_workspace(
    mngr_caller: MngrCaller,
    workspace_routes: WorkspaceRoutesClient | None,
    agent_id: AgentId,
    workspace_address: str,
    settings: UpdateWorkspaceSettings,
    facts_cache: WorkspaceFactsCache,
    *,
    is_sign_in_checked: bool,
) -> UpdateWorkspaceFacts | None:
    """The detection sweep's one read of a workspace's updates; None when it did not answer.

    The facts cache's queued skip and dismissals are written into the workspace on the way, and what the
    workspace answers is folded back into the cache before the sweep acts on the row, so a dismissal made on
    another computer suppresses the record in the same pass that read it.
    """
    if not _is_read_by_command(workspace_routes, agent_id):
        logger.debug("Left the updates of {} unread: the update program is not run in it", agent_id)
        return None
    # CLEANUP: drop this command (and the ``read`` mode it runs) once OLDEST_IN_PLACE_UPDATABLE_VERSION
    # reaches the first template release that serves the workspace routes: until then it is how an update
    # running in a workspace on an older template is read.
    command_call = read_update_facts(
        mngr_caller,
        workspace_address,
        settings,
        is_sign_in_checked=is_sign_in_checked,
        fact_write_arguments=facts_cache.pending_update_fact_arguments(agent_id),
    )
    if command_call.reach is not UpdateCommandReach.ANSWERED or command_call.payload is None:
        return None
    facts = parse_update_workspace_facts(command_call.payload)
    facts_cache.adopt_update_facts(agent_id, facts.skipped_target, facts.dismissals)
    return facts
