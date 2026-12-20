"""Starts, schedules, and closes out update runs; every action is one run of the workspace's update command.

The workspace owns its schedule: arming writes a file and a cron line into it, and its own
dispatcher starts the run inside the window. The liveness poll here is the app's only reader of
an in-flight run: it moves the row and lands the verdict.
"""

import shlex
import threading
from collections.abc import Callable
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from enum import auto
from typing import Final
from typing import Protocol
from typing import assert_never

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backup_env_store import has_canonical_env
from imbue.minds.desktop_client.in_workspace_mngr import FAILURE_DETAIL_MAX_CHARS
from imbue.minds.desktop_client.in_workspace_mngr import build_in_workspace_command
from imbue.minds.desktop_client.kernel_fix import KernelFixRunner
from imbue.minds.desktop_client.minds_config import EffectiveAutoUpdate
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.minds_config import WorkspaceAutoUpdateOverride
from imbue.minds.desktop_client.ui_models import UiWorkspaceUpdate
from imbue.minds.desktop_client.update_apply_window import UpdateAgentLiveness
from imbue.minds.desktop_client.update_apply_window import UpdateApplyWindowManager
from imbue.minds.desktop_client.update_status import FAILURE_UPDATE_VERDICTS
from imbue.minds.desktop_client.update_status import LANDED_UPDATE_VERDICTS
from imbue.minds.desktop_client.update_status import UpdateActivity
from imbue.minds.desktop_client.update_status import UpdateArmOutcome
from imbue.minds.desktop_client.update_status import UpdateDispatchFailure
from imbue.minds.desktop_client.update_status import UpdateRunStatus
from imbue.minds.desktop_client.update_status import UpdateVerdict
from imbue.minds.desktop_client.update_workspace_calls import UpdateStartWait
from imbue.minds.desktop_client.update_workspace_calls import arm_update_in_workspace
from imbue.minds.desktop_client.update_workspace_calls import cancel_update_schedule_in_workspace
from imbue.minds.desktop_client.update_workspace_calls import read_update_facts_in_workspace
from imbue.minds.desktop_client.update_workspace_calls import skip_update_in_workspace
from imbue.minds.desktop_client.update_workspace_calls import start_update_in_workspace
from imbue.minds.desktop_client.update_workspace_command import UpdateCommandCall
from imbue.minds.desktop_client.update_workspace_command import UpdateCommandReach
from imbue.minds.desktop_client.update_workspace_command import UpdateCommandResult
from imbue.minds.desktop_client.update_workspace_command import UpdateWorkspaceFacts
from imbue.minds.desktop_client.update_workspace_command import UpdateWorkspaceSettings
from imbue.minds.desktop_client.update_workspace_command import parse_update_command_result
from imbue.minds.desktop_client.update_workspace_command import resolve_update_window_zone
from imbue.minds.desktop_client.update_workspace_command import utc_update_window
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.desktop_client.workspace_lifecycle import MindHostActionOutcome
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_update_state import WorkspaceUpdateDetector
from imbue.minds.desktop_client.workspace_update_state import WorkspaceUpdateStateStore
from imbue.minds.errors import MindError
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.workspace_programs.workspace_command_contract import WORKSPACE_LAYOUT
from imbue.minds.workspace_programs.workspace_command_contract import WorkspaceLayoutIfPresent
from imbue.minds.workspace_programs.workspace_command_contract import command_argv
from imbue.minds.workspace_programs.workspace_command_contract import workspace_layout_open_arguments
from imbue.mngr.errors import MngrError
from imbue.mngr.primitives import AgentId

# One warm ``mngr exec`` per in-flight run per pass; tight enough that a dead
# agent's row unlocks in seconds rather than at the detection sweep's next wake.
_RUN_POLL_INTERVAL_SECONDS: Final[float] = 20.0

# A lifecycle read can catch an agent idle at a turn boundary, so one WAITING
# sample is not evidence.
_WAITING_POLLS_BEFORE_SURFACING: Final[int] = 2

# APPLYING is polled too: the probe runs over ``mngr exec``, which works while
# the interface is down, and each sighting keeps the apply window extended.
_POLLED_ACTIVITIES: Final[frozenset[UpdateActivity]] = frozenset(
    {UpdateActivity.RUNNING, UpdateActivity.WAITING, UpdateActivity.APPLYING, UpdateActivity.FINISHING}
)

# What a run reads as while its agent is working, before or after the apply: the states it may stop to wait from.
_MOVING_ACTIVITIES: Final[frozenset[UpdateActivity]] = frozenset({UpdateActivity.RUNNING, UpdateActivity.FINISHING})

# A stalled run's lead rarely comes back, so its row is probed at about the detection sweep's pace, not every pass.
_POLLS_BETWEEN_STALLED_PROBES: Final[int] = 15

# A run's own record starts after the app's claim, give or take the gap between the laptop's
# clock and the workspace's; one under the run's chat name that started earlier than this is an
# earlier run's, whose chat had the same name (update chats are named for their target).
_EARLIER_RUN_RECORD_MARGIN: Final[timedelta] = timedelta(minutes=5)

# The new chat's page opens with the provider chooser up (the chat app's ``open=providers`` key).
SIGN_IN_CHAT_PATH: Final[str] = "/?open=providers"

# The window opens only once the user's client is connected to the workspace, which the
# press that asked for it has just navigated into; the workspace's layout CLI refuses until then.
_SIGN_IN_OPEN_ATTEMPTS: Final[int] = 15
_SIGN_IN_OPEN_INTERVAL_SECONDS: Final[int] = 2
_SIGN_IN_OPENED_SENTINEL: Final[str] = "MINDS_SIGN_IN_CHAT_OPENED"
_SIGN_IN_TIMEOUT_SECONDS: Final[float] = 90.0
_SIGN_IN_OPEN_ARGS: Final[tuple[str, ...]] = tuple(
    workspace_layout_open_arguments("chat", SIGN_IN_CHAT_PATH, WorkspaceLayoutIfPresent.NEW)
)
# CLEANUP: drop this script (and the branch that runs it) once update-self's floor, the oldest
# release the app updates from, reaches minds-v0.8.6, the first to ship ``workspace-layout``.
_LEGACY_LAYOUT_SCRIPT: Final[str] = "system/scripts/layout.py"


class UpdateDispatchOutcome(UpperCaseStrEnum):
    """What a call to :meth:`WorkspaceUpdateService.dispatch_update` did."""

    DISPATCHED = auto()
    ALREADY_RUNNING = auto()
    """An update was already under way there; the row now reports that one."""
    KERNEL_RESTART_IN_FLIGHT = auto()
    """The app is restarting the machine onto a new kernel, which would end the run's agent."""
    NEEDS_SIGN_IN = auto()
    """The workspace has no signed-in AI account its update chat could run on."""
    UNSUPPORTED = auto()
    """The workspace predates the update-self skill; there is nothing to run."""
    START_FAILED = auto()
    """The command could not reach the workspace, and its host would not start; the start says why."""
    UNREACHABLE = auto()
    """The command could not reach the workspace, even after it was started."""
    SPAWN_FAILED = auto()
    """The workspace could not create the update chat; its words say why."""
    UNCONFIRMED = auto()
    """The command was cut off in the workspace, so whether the chat was made is unknown.

    A chat that was made records its run, which the sweep adopts.
    """


# What each outcome that did not dispatch tells the user; the route answers with it
# and the run slice records it, so the Updates tab says the same thing whether it stayed open.
DISPATCH_REFUSAL_MESSAGE_BY_OUTCOME: Final[dict[UpdateDispatchOutcome, str]] = {
    UpdateDispatchOutcome.ALREADY_RUNNING: "An update is already running in this workspace.",
    UpdateDispatchOutcome.KERNEL_RESTART_IN_FLIGHT: (
        "This workspace's machine is restarting for a kernel security update. Try again once it is back."
    ),
    UpdateDispatchOutcome.NEEDS_SIGN_IN: "Sign in to an AI account in this workspace, then try again.",
    # The surfaces offer this case's two remedies as buttons, keyed on the outcome.
    UpdateDispatchOutcome.UNSUPPORTED: "This workspace is too old to update itself.",
    UpdateDispatchOutcome.START_FAILED: (
        "Couldn't start this workspace to run the update. Try again. If this persists, report a bug."
    ),
    UpdateDispatchOutcome.UNREACHABLE: "Couldn't reach this workspace to start the update. Try again in a moment.",
    UpdateDispatchOutcome.SPAWN_FAILED: (
        "Couldn't start the update agent in this workspace. Try again. If this persists, report a bug."
    ),
    UpdateDispatchOutcome.UNCONFIRMED: (
        "Couldn't confirm the update started in this workspace. If it did, it will show here shortly."
    ),
}

# Recorded for a dispatch that raised rather than returned: no outcome names what went wrong.
_DISPATCH_RAISED_FAILURE: Final[UpdateDispatchFailure] = UpdateDispatchFailure(
    message="Something went wrong starting the update. Try again. If this persists, report a bug.",
    code="DISPATCH_RAISED",
)


class UpdateDispatch(FrozenModel):
    """What a dispatch did, and what the workspace, mngr, or the host start said when it did not go out."""

    outcome: UpdateDispatchOutcome = Field(description="What the dispatch did")
    failure_detail: str = Field(
        default="",
        description="What the workspace, mngr, or the host start said about a failed dispatch, bounded; '' when "
        "none said anything, and for every outcome that is not a failure",
    )

    @property
    def log_description(self) -> str:
        """This dispatch in one log line: the outcome, and its failure detail when there is one."""
        if not self.failure_detail:
            return self.outcome.value
        return f"{self.outcome.value}: {self.failure_detail}"


class UpdateScheduleOutcome(UpperCaseStrEnum):
    """What a call to :meth:`WorkspaceUpdateService.schedule_update` did."""

    ARMED = auto()
    NEEDS_SIGN_IN = auto()
    NO_CRON = auto()
    UNSUPPORTED = auto()
    NOT_RUNNING = auto()
    """The command could not reach the workspace (stopped, or unreachable): a schedule needs it running, through
    quiet hours too."""
    UNREACHABLE = auto()
    """The command gave no answer: cut off in the workspace, or mngr said nothing, so whether it ran is unknown."""
    FAILED = auto()


SCHEDULE_REFUSAL_MESSAGE_BY_OUTCOME: Final[dict[UpdateScheduleOutcome, str]] = {
    UpdateScheduleOutcome.NEEDS_SIGN_IN: "Sign in to an AI account in this workspace so it can update itself.",
    UpdateScheduleOutcome.NO_CRON: "This workspace can't run scheduled updates. Update it now instead.",
    UpdateScheduleOutcome.UNSUPPORTED: DISPATCH_REFUSAL_MESSAGE_BY_OUTCOME[UpdateDispatchOutcome.UNSUPPORTED],
    UpdateScheduleOutcome.NOT_RUNNING: (
        "Couldn't reach this workspace to schedule its update. Make sure it's running, then try again. It has to "
        "be running during quiet hours too."
    ),
    UpdateScheduleOutcome.UNREACHABLE: (
        "Couldn't confirm the update was scheduled in this workspace. Try again in a moment."
    ),
    UpdateScheduleOutcome.FAILED: (
        "Couldn't schedule the update in this workspace. Try again. If this persists, report a bug."
    ),
}


class UpdateSchedule(FrozenModel):
    """What a schedule (or cancel) did, and the workspace's own words when it did not."""

    outcome: UpdateScheduleOutcome = Field(description="What the arm did")
    failure_detail: str = Field(default="", description="The workspace's or mngr's words about a refusal, bounded")


class UpdateSettingsSource(MutableModel):
    """The app's current update values, as each command carries them into a workspace."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    read_ceiling: Callable[[], str] = Field(frozen=True, description="The app's template ceiling")
    read_effective_auto_update: Callable[[AgentId], EffectiveAutoUpdate] = Field(
        frozen=True,
        description="What auto-update does for a workspace: its own setting over its owning account's switch and window",
    )
    read_zone: Callable[[], str] = Field(frozen=True, description="The app host's IANA time zone, '' if unknown")
    paths: InstallationPaths | None = Field(
        frozen=True, description="Workspace data paths; None when backups are not configurable at all"
    )

    def is_backup_configured(self, agent_id: AgentId) -> bool:
        """Whether this workspace has a canonical restic env, i.e. backups to fall back on.

        A presence check only: this rides every update frame, and the env's contents are a password.
        """
        return self.paths is not None and has_canonical_env(self.paths, agent_id)

    def settings_for(self, agent_id: AgentId) -> UpdateWorkspaceSettings:
        start_hour, end_hour = self.read_effective_auto_update(agent_id).window
        zone = resolve_update_window_zone(self.read_zone())
        return UpdateWorkspaceSettings(
            ceiling_ref=self.read_ceiling(),
            window=utc_update_window(start_hour, end_hour, zone, datetime.now(timezone.utc)),
            is_backup_configured=self.is_backup_configured(agent_id),
        )


def read_workspace_update_facts(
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

    The facts cache's queued skip and dismissals are written through on the way (spec 7.4), and what the
    workspace answers is adopted into the cache.
    """
    return read_update_facts_in_workspace(
        mngr_caller,
        workspace_routes,
        agent_id,
        workspace_address,
        settings,
        facts_cache,
        is_sign_in_checked=is_sign_in_checked,
    )


def _is_earlier_runs_record(status: UpdateRunStatus, run_started_at: datetime | None) -> bool:
    """Whether ``status``, under the in-flight run's chat name, started before that run was claimed."""
    if status.started_at is None or run_started_at is None:
        return False
    return status.started_at < run_started_at - _EARLIER_RUN_RECORD_MARGIN


def _is_records_run(status: UpdateRunStatus | None, state: UiWorkspaceUpdate, recurrence_id: str) -> bool:
    """Whether the workspace's run record is the row's own run, not an earlier one under the same chat name.

    ``recurrence_id`` is the row's run's recurrence ('' for none), which every update in the Updates chat
    has its own of, though not its own name. A run outside a recurring chat has none on either side, and its
    chat's name is its own.
    """
    if status is None:
        return False
    if status.recurrence_id and recurrence_id:
        return status.recurrence_id == recurrence_id
    # CLEANUP: once ``OLDEST_IN_PLACE_UPDATABLE_VERSION`` ships the template's update client and the update skill
    # that stamps the id, a record and a row of which only one carries a recurrence id are two runs: match by name
    # and time only where neither does.
    return (
        bool(state.chat_agent_name)
        and status.chat_agent_name == state.chat_agent_name
        and not _is_earlier_runs_record(status, state.run_started_at)
    )


@pure
def build_sign_in_chat_open_script() -> str:
    """The in-workspace bash that opens the sign-in chat, retried while the user's client connects."""
    current = build_in_workspace_command(command_argv(WORKSPACE_LAYOUT, _SIGN_IN_OPEN_ARGS))
    legacy = build_in_workspace_command(["python3", _LEGACY_LAYOUT_SCRIPT, *_SIGN_IN_OPEN_ARGS])
    open_window = f"{{ if [ -f {_LEGACY_LAYOUT_SCRIPT} ]; then {legacy}; else {current}; fi; }}"
    return (
        f"for attempt in $(seq 1 {_SIGN_IN_OPEN_ATTEMPTS}); do "
        f"if {open_window}; then echo {_SIGN_IN_OPENED_SENTINEL}; exit 0; fi; "
        f"sleep {_SIGN_IN_OPEN_INTERVAL_SECONDS}; done; exit 1"
    )


def _schedule_refusal_of_unanswered_call(call: UpdateCommandCall) -> UpdateSchedule:
    """What stopped a cancel or a skip that got no answer: the workspace was not reached, or it did not confirm."""
    outcome = (
        UpdateScheduleOutcome.NOT_RUNNING
        if call.reach is UpdateCommandReach.NOT_REACHED
        else UpdateScheduleOutcome.UNREACHABLE
    )
    return UpdateSchedule(outcome=outcome, failure_detail=call.failure_detail)


def _command_result(call: UpdateCommandCall) -> UpdateCommandResult | None:
    if call.reach is not UpdateCommandReach.ANSWERED or call.payload is None:
        return None
    return parse_update_command_result(call.payload)


class OnUpdateLandedCallback(Protocol):
    """Told when a run's verdict says an update landed: when the run started (None if unreadable) and when it ended."""

    def __call__(self, agent_id: AgentId, *, run_started_at: datetime | None, ended_at: datetime) -> None: ...


class WorkspaceUpdateService(MutableModel):
    """Starts, schedules, and closes out updates; the routes' and the sweep's shared engine."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    state_store: WorkspaceUpdateStateStore = Field(frozen=True, description="Detection, run, and schedule facts.")
    detector: WorkspaceUpdateDetector = Field(frozen=True, description="Re-read a version after a run.")
    apply_window: UpdateApplyWindowManager = Field(frozen=True, description="Probes whether a run is still alive.")
    mngr_caller: MngrCaller = Field(frozen=True, description="Runs every in-workspace command.")
    workspace_routes: WorkspaceRoutesClient | None = Field(
        default=None,
        frozen=True,
        description="Calls a workspace's own update routes; None runs the update program through mngr exec alone.",
    )
    start_wait: UpdateStartWait = Field(
        default_factory=UpdateStartWait,
        frozen=True,
        description="How long a start's outcome is waited for in a workspace that answers the start at once.",
    )
    backend_resolver: BackendResolverInterface = Field(frozen=True, description="Places each workspace's host.")
    settings_source: UpdateSettingsSource = Field(frozen=True, description="The app's current update values.")
    facts_cache: WorkspaceFactsCache = Field(
        frozen=True,
        description="Where a skipped release is recorded (queued for the workspace's own skipped-target file)",
    )
    minds_config: MindsConfig | None = Field(
        frozen=True,
        description="Where a workspace's own auto-update setting is kept; None when the app has no settings storage",
    )
    start_workspace: Callable[[AgentId], MindHostActionOutcome] = Field(
        frozen=True,
        description=(
            "Brings a workspace's host up when the command could not reach it, returning whether it is "
            "up and why not. The shared host lifecycle action, not a bare ``mngr start``: an update that wakes "
            "a machine the app had stopped must clear its unattended-recovery suppression, or the machine stays "
            "unrecoverable for the rest of the session. The machine stays up afterwards."
        ),
    )
    kernel_fix: KernelFixRunner = Field(
        frozen=True, description="Restarts a workspace's machine onto the fixed kernel, on the user's press."
    )
    # agent_id_str -> consecutive WAITING polls; only the poll thread touches it.
    _waiting_streak_by_agent: dict[str, int] = PrivateAttr(default_factory=dict)
    # agent_id_str -> passes since a STALLED row was last probed; only the poll thread touches it.
    _stalled_passes_by_agent: dict[str, int] = PrivateAttr(default_factory=dict)
    _poll_stop_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    _is_polling_started: bool = PrivateAttr(default=False)
    _on_update_landed_callbacks: list[OnUpdateLandedCallback] = PrivateAttr(default_factory=list)
    _callbacks_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    def add_on_update_landed_callback(self, callback: OnUpdateLandedCallback) -> None:
        """Register a callback told each run whose verdict says it landed an update.

        Not told of a run that landed nothing, nor of one that stalls without a verdict.
        """
        with self._callbacks_lock:
            self._on_update_landed_callbacks.append(callback)

    def is_backup_configured(self, agent_id: AgentId) -> bool:
        return self.settings_source.is_backup_configured(agent_id)

    def _address(self, agent_id: AgentId) -> str:
        return build_agent_address(agent_id, self.backend_resolver)

    def dispatch_update(self, agent_id: AgentId, *, target_override: str | None = None) -> UpdateDispatch:
        """Start an update run in ``agent_id`` now, returning what happened.

        ``target_override`` was confirmed at the app's version field when it was chosen. The run
        slot is claimed before any remote work, so a concurrent dispatch loses rather than starting
        a second update. Every non-dispatch exit releases it in ``finally``: a row left on STARTING
        is never polled, so nothing but an app restart could unlock it. The release records why the
        run never went out, on the row every surface reads: the caller that pressed the button may
        be gone by the time the answer comes back.
        """
        if not self.state_store.try_begin_run(agent_id, target_override=target_override or ""):
            is_kernel_restarting = self.state_store.get(agent_id).is_kernel_fix_in_flight
            return UpdateDispatch(
                outcome=UpdateDispatchOutcome.KERNEL_RESTART_IN_FLIGHT
                if is_kernel_restarting
                else UpdateDispatchOutcome.ALREADY_RUNNING
            )
        dispatch: UpdateDispatch | None = None
        try:
            dispatch = self._start_claimed_run(agent_id, target_override or "")
            return dispatch
        finally:
            match dispatch:
                case None:
                    self.state_store.release_failed_claim(agent_id, _DISPATCH_RAISED_FAILURE)
                case UpdateDispatch(outcome=UpdateDispatchOutcome.DISPATCHED):
                    pass
                case UpdateDispatch(outcome=UpdateDispatchOutcome.NEEDS_SIGN_IN):
                    # The row's sign-in state is the answer; a failure line beside it would say it twice.
                    self.state_store.release_failed_claim(agent_id, None)
                case UpdateDispatch(outcome=outcome, failure_detail=failure_detail):
                    self.state_store.release_failed_claim(
                        agent_id,
                        UpdateDispatchFailure(
                            message=DISPATCH_REFUSAL_MESSAGE_BY_OUTCOME[outcome],
                            detail=failure_detail,
                            code=outcome.value,
                        ),
                    )

    def _start_claimed_run(self, agent_id: AgentId, override_ref: str) -> UpdateDispatch:
        """Do the work of a dispatch that has already won the run slot.

        The command is tried against the host as it stands, and the host is started only when
        the command could not reach it: a start against a running host costs as much as the
        command itself. The command's own reach is the evidence, not discovery's possibly-stale
        host state.
        """
        settings = self.settings_source.settings_for(agent_id)
        call = self._start_now(agent_id, settings, override_ref)
        if call.reach is UpdateCommandReach.NOT_REACHED:
            start = self.start_workspace(agent_id)
            if not start.is_successful:
                return UpdateDispatch(
                    outcome=UpdateDispatchOutcome.START_FAILED,
                    # Led by its verdict, so the head is the part worth keeping.
                    failure_detail=(start.failure_reason or "")[:FAILURE_DETAIL_MAX_CHARS],
                )
            call = self._start_now(agent_id, settings, override_ref)
        match call.reach:
            case UpdateCommandReach.ANSWERED:
                result = _command_result(call)
                assert result is not None
                return self._dispatch_for_result(agent_id, result)
            case UpdateCommandReach.NOT_REACHED:
                return UpdateDispatch(outcome=UpdateDispatchOutcome.UNREACHABLE, failure_detail=call.failure_detail)
            case UpdateCommandReach.CUT_OFF | UpdateCommandReach.NO_ANSWER:
                return UpdateDispatch(outcome=UpdateDispatchOutcome.UNCONFIRMED, failure_detail=call.failure_detail)
            case _ as unreachable:
                assert_never(unreachable)

    def _start_now(self, agent_id: AgentId, settings: UpdateWorkspaceSettings, override_ref: str) -> UpdateCommandCall:
        return start_update_in_workspace(
            self.mngr_caller,
            self.workspace_routes,
            agent_id,
            self._address(agent_id),
            settings,
            override_ref,
            self.start_wait,
        )

    def _dispatch_for_result(self, agent_id: AgentId, result: UpdateCommandResult) -> UpdateDispatch:
        match result.outcome:
            case UpdateArmOutcome.CREATED:
                self.state_store.adopt_dispatched_chat(
                    agent_id, chat_agent_name=result.chat_agent_name, chat_agent_id=result.chat_id
                )
                return UpdateDispatch(outcome=UpdateDispatchOutcome.DISPATCHED)
            case UpdateArmOutcome.ALREADY_RUNNING:
                # The run under way is the answer to the press: the row reports it from here.
                if result.chat_agent_name:
                    self.state_store.adopt_run_under_way(
                        agent_id,
                        chat_agent_name=result.chat_agent_name,
                        chat_agent_id=result.chat_id,
                        run_started_at=result.run_started_at,
                        recurrence_id="",
                    )
                return UpdateDispatch(outcome=UpdateDispatchOutcome.ALREADY_RUNNING, failure_detail=result.detail)
            case UpdateArmOutcome.NEEDS_SIGN_IN:
                self.state_store.record_sign_in_refusal(agent_id, is_refused=True)
                return UpdateDispatch(outcome=UpdateDispatchOutcome.NEEDS_SIGN_IN)
            case UpdateArmOutcome.TOO_OLD_TO_UPDATE:
                return UpdateDispatch(outcome=UpdateDispatchOutcome.UNSUPPORTED)
            case (
                UpdateArmOutcome.CHAT_APP_UNREACHABLE
                | UpdateArmOutcome.CREATE_FAILED
                | UpdateArmOutcome.ARMED
                | UpdateArmOutcome.NO_CRON
                | None
            ):
                return UpdateDispatch(outcome=UpdateDispatchOutcome.SPAWN_FAILED, failure_detail=result.detail)
            case _ as unreachable:
                assert_never(unreachable)

    def watch_run(
        self,
        agent_id: AgentId,
        *,
        chat_agent_name: str,
        chat_agent_id: str,
        run_started_at: datetime | None,
        recurrence_id: str,
    ) -> bool:
        """Take the run on the front end's row of a workspace it reads for itself as this row's, and say whether
        it was taken.

        The row is in flight from here on, which is what holds recovery back while the run applies, and the
        poll follows the run to its end: it adopts the run's record once the run's agent has written one, and
        reports the run as stalled when the chat's agent is gone with no record. Nothing is taken for a row
        that already holds a run, or whose machine is restarting onto a new kernel.

        ``run_started_at`` is the run's start as the front end's row holds it, None where the workspace named
        none. The run may be one the front end found already under way, begun long before this call, so the
        moment the backend is told says nothing of which record under the chat's name is the run's own.
        ``recurrence_id`` is the run's recurrence as the workspace reported it ('' for none): every update in the
        Updates chat has its own, though not its own name.
        """
        if not self.state_store.try_begin_run(agent_id, target_override=""):
            return False
        return self.state_store.adopt_run_under_way(
            agent_id,
            chat_agent_name=chat_agent_name,
            chat_agent_id=chat_agent_id,
            run_started_at=run_started_at,
            recurrence_id=recurrence_id,
        )

    def schedule_update(self, agent_id: AgentId, *, override_ref: str, is_auto_armed: bool) -> UpdateSchedule:
        """Arm ``agent_id``'s update for its next window, through the workspace's own schedule file.

        Never starts a stopped workspace: the dispatcher that starts the run lives in the
        workspace's cron, so the workspace has to be running during the window anyway.
        """
        call = arm_update_in_workspace(
            self.mngr_caller,
            self.workspace_routes,
            agent_id,
            self._address(agent_id),
            self.settings_source.settings_for(agent_id),
            override_ref,
            is_auto_armed=is_auto_armed,
        )
        result = _command_result(call)
        if result is None:
            outcome = (
                UpdateScheduleOutcome.NOT_RUNNING
                if call.reach is UpdateCommandReach.NOT_REACHED
                else UpdateScheduleOutcome.UNREACHABLE
            )
            return UpdateSchedule(outcome=outcome, failure_detail=call.failure_detail)
        match result.outcome:
            case UpdateArmOutcome.ARMED:
                if result.schedule is not None:
                    self.state_store.record_armed_schedule(agent_id, result.schedule)
                else:
                    logger.warning("The arm of {} answered ARMED with no schedule file to show", agent_id)
                self.detector.request_pass()
                return UpdateSchedule(outcome=UpdateScheduleOutcome.ARMED)
            case UpdateArmOutcome.NEEDS_SIGN_IN:
                self.state_store.record_sign_in_refusal(agent_id, is_refused=True)
                return UpdateSchedule(outcome=UpdateScheduleOutcome.NEEDS_SIGN_IN, failure_detail=result.detail)
            case UpdateArmOutcome.NO_CRON:
                return UpdateSchedule(outcome=UpdateScheduleOutcome.NO_CRON, failure_detail=result.detail)
            case UpdateArmOutcome.TOO_OLD_TO_UPDATE:
                return UpdateSchedule(outcome=UpdateScheduleOutcome.UNSUPPORTED, failure_detail=result.detail)
            case (
                UpdateArmOutcome.CREATED
                | UpdateArmOutcome.ALREADY_RUNNING
                | UpdateArmOutcome.CHAT_APP_UNREACHABLE
                | UpdateArmOutcome.CREATE_FAILED
                | None
            ):
                return UpdateSchedule(outcome=UpdateScheduleOutcome.FAILED, failure_detail=result.detail)
            case _ as unreachable:
                assert_never(unreachable)

    def schedule_update_unwatched(
        self, agent_id: AgentId, *, override_ref: str, is_auto_armed: bool
    ) -> UpdateSchedule:
        """Arm ``agent_id``'s update for a caller nobody is waiting on, recording a refusal on the row.

        A sign-in refusal is the row's own state.
        """
        schedule = self.schedule_update(agent_id, override_ref=override_ref, is_auto_armed=is_auto_armed)
        if schedule.outcome in (UpdateScheduleOutcome.ARMED, UpdateScheduleOutcome.NEEDS_SIGN_IN):
            return schedule
        logger.info("Could not arm the update of {}: {}", agent_id, schedule.outcome.value)
        self.state_store.record_skipped_dispatch(
            agent_id,
            UpdateDispatchFailure(
                message=SCHEDULE_REFUSAL_MESSAGE_BY_OUTCOME[schedule.outcome],
                detail=schedule.failure_detail,
                code=schedule.outcome.value,
            ),
        )
        return schedule

    def arm_for_auto_update(self, agent_id: AgentId) -> None:
        """The sweep's auto-update arm, at the ceiling.

        Under auto-update the row says nothing of a behind workspace, so one whose arm keeps
        failing would never say so but for the refusal recorded on it.
        """
        self.schedule_update_unwatched(agent_id, override_ref="", is_auto_armed=True)

    def cancel_schedule(self, agent_id: AgentId) -> UpdateSchedule | None:
        """Delete the workspace's schedule file; None when it landed, else what stopped it."""
        call = cancel_update_schedule_in_workspace(
            self.mngr_caller, self.workspace_routes, agent_id, self._address(agent_id)
        )
        if call.reach is not UpdateCommandReach.ANSWERED:
            return _schedule_refusal_of_unanswered_call(call)
        self.state_store.clear_schedule(agent_id)
        # A sweep read that started before the cancel would put the file back on the row.
        self.detector.request_pass()
        return None

    def skip_update(self, agent_id: AgentId) -> UpdateSchedule | None:
        """Skip the current release for this workspace: remember it, cancel its schedule, and clear a decision.

        A decision its last run is waiting on is dismissed with it, since the user chose not to take
        this release. The skip is a per-workspace fact kept in the workspace itself (cached here
        while it is stopped); the sweep re-arms the workspace once the app's ceiling moves to a
        newer release.
        """
        ceiling = self.settings_source.read_ceiling()
        skipped_at = datetime.now(timezone.utc)
        skip = skip_update_in_workspace(self.workspace_routes, agent_id, ceiling, skipped_at.timestamp())
        if skip is None:
            # CLEANUP: drop this branch once SECURITY_FLOOR_VERSION reaches the first template release
            # that serves the workspace routes: a workspace on an older template has its schedule
            # cancelled by command and its skip written by the sweep's next read.
            refusal = self.cancel_schedule(agent_id)
            # Only once the cancel landed: a workspace still armed would run the update it was told to skip.
            if refusal is not None:
                return refusal
            # Queued on the cache and written into the workspace's own skipped-target file by the
            # sweep's next read, which the cancel above already requested.
            self.facts_cache.record_skip(agent_id, ceiling)
        elif skip.reach is not UpdateCommandReach.ANSWERED or skip.payload is None:
            return _schedule_refusal_of_unanswered_call(skip)
        else:
            # The workspace cancelled its schedule and recorded the skip in the one request.
            self.facts_cache.record_written_skip(agent_id, ceiling, skipped_at)
            self.state_store.clear_schedule(agent_id)
            # A sweep read that started before the skip would put the file back on the row.
            self.detector.request_pass()
        if self.state_store.get(agent_id).is_decision_pending:
            self.state_store.dismiss_run_outcome(agent_id)
        return None

    def set_auto_update_override(self, agent_id: AgentId, override: WorkspaceAutoUpdateOverride | None) -> bool:
        """Give this workspace its own auto-update setting, or put it back on the app's; whether it was stored.

        A schedule auto-update already armed is left in place, as turning the app-wide switch off leaves it.
        The sweep is asked to run so a workspace now under auto-update is armed, and its window refreshed.
        """
        if self.minds_config is None:
            return False
        self.minds_config.set_workspace_auto_update_override(str(agent_id), override)
        self.detector.request_pass()
        return True

    def open_sign_in_chat(self, agent_id: AgentId) -> bool:
        """Open a new chat window in the workspace with the provider chooser up; whether it opened.

        Retried inside the workspace while the user's client connects to it.
        """
        result = self.mngr_caller.call(
            [
                "exec",
                "--agent",
                self._address(agent_id),
                f"bash -c {shlex.quote(build_sign_in_chat_open_script())}",
                "--no-start",
            ],
            timeout=_SIGN_IN_TIMEOUT_SECONDS,
        )
        is_opened = _SIGN_IN_OPENED_SENTINEL in result.stdout
        if not is_opened:
            logger.warning(
                "Could not open a sign-in chat in {} (exit {}): {}", agent_id, result.returncode, result.stderr.strip()
            )
        return is_opened

    def handle_verdict(
        self,
        agent_id: AgentId,
        verdict: UpdateVerdict,
        resulting_ref: str,
        run_started_at: datetime | None,
        verdict_at: datetime | None,
    ) -> None:
        """Everything the app owes a terminal verdict: re-detect, report, tell the listeners if it landed.

        A record whose verdict time is unreadable is dated at this reading, the
        latest the verdict can have landed.
        """
        # The badge is stale the instant an update lands; drop the cached read and sweep now.
        self.detector.invalidate_cached_version(agent_id)
        self.detector.request_pass()
        if verdict in FAILURE_UPDATE_VERDICTS:
            # Error level so this reaches Sentry; the run's reasoning stays in the user's chat transcript.
            logger.error(
                "Update run in machine {} ended {}: resulting={}",
                agent_id,
                verdict.value,
                resulting_ref or "?",
            )
        elif verdict is UpdateVerdict.NEEDS_DECISION:
            logger.info("Update run in machine {} ended waiting on the user's decision; nothing was applied", agent_id)
        else:
            logger.info(
                "Update run in machine {} ended {}: now on {}",
                agent_id,
                verdict.value,
                resulting_ref or "?",
            )
        if verdict not in LANDED_UPDATE_VERDICTS:
            return
        ended_at = verdict_at if verdict_at is not None else datetime.now(timezone.utc)
        with self._callbacks_lock:
            landed_callbacks = list(self._on_update_landed_callbacks)
        for callback in landed_callbacks:
            callback(agent_id, run_started_at=run_started_at, ended_at=ended_at)

    def poll_in_flight_runs(self) -> None:
        """One pass over every in-flight run, one probe each.

        Authority order: a verdict naming this run's chat ends it; apply fields
        open or extend the window; then a workspace that works out its own run's
        state is taken at its word. For one probed by command, a recorded hold goes
        WAITING at once with its detail; otherwise the agent's lifecycle state
        decides (gone is STALLED, idle for consecutive polls is WAITING, moving
        again is RUNNING, or FINISHING once the record says the apply landed). An
        unanswered probe moves nothing.

        STARTING is not probed: the chat may not exist yet. STALLED is probed
        now and then, for a lead that came back.
        """
        snapshot = self.state_store.snapshot()
        for stale_id_str in set(self._waiting_streak_by_agent) - set(snapshot):
            del self._waiting_streak_by_agent[stale_id_str]
        for stale_id_str in set(self._stalled_passes_by_agent) - set(snapshot):
            del self._stalled_passes_by_agent[stale_id_str]
        # Every write below is an ``only_from`` transition: a verdict landing
        # during the probe postdates this pass's reading.
        for agent_id_str, state in snapshot.items():
            if state.activity is UpdateActivity.STALLED:
                self._waiting_streak_by_agent.pop(agent_id_str, None)
                self._poll_stalled_run(AgentId(agent_id_str), state)
                continue
            self._stalled_passes_by_agent.pop(agent_id_str, None)
            if state.activity not in _POLLED_ACTIVITIES:
                self._waiting_streak_by_agent.pop(agent_id_str, None)
                continue
            self._poll_one_run(AgentId(agent_id_str), state)

    def _poll_stalled_run(self, agent_id: AgentId, state: UiWorkspaceUpdate) -> None:
        """Report a stalled run as under way again once its lead is back, with no verdict recorded.

        Only an answered probe moves it: one in which the workspace itself says the run is under way, or,
        for a workspace probed by command, one that lists the lead running, or stopped where the workspace's
        watchdog restarts it. A verdict landing meanwhile is the sweep's to observe.
        """
        aid_str = str(agent_id)
        passes = self._stalled_passes_by_agent.get(aid_str, 0) + 1
        if passes < _POLLS_BETWEEN_STALLED_PROBES:
            self._stalled_passes_by_agent[aid_str] = passes
            return
        self._stalled_passes_by_agent[aid_str] = 0
        probe = self.apply_window.probe_run(agent_id)
        status = probe.run_status
        if not probe.is_probe_answered:
            return
        if probe.activity is not None:
            is_lead_back = probe.activity is not UpdateActivity.STALLED
            # A run seen applying goes on as preparing: the next pass opens its apply window.
            resumed_activity = UpdateActivity.RUNNING if probe.activity is UpdateActivity.APPLYING else probe.activity
        elif (
            status is None
            or not _is_records_run(status, state, self.state_store.run_recurrence_id(agent_id))
            or status.verdict is not None
        ):
            return
        else:
            is_lead_back = probe.agent_liveness is UpdateAgentLiveness.ALIVE or (
                probe.agent_liveness is UpdateAgentLiveness.STOPPED and probe.is_watchdog_installed
            )
            resumed_activity = UpdateActivity.FINISHING if status.is_landed else UpdateActivity.RUNNING
        if is_lead_back and self.state_store.set_activity(
            agent_id, resumed_activity, only_from=frozenset({UpdateActivity.STALLED})
        ):
            logger.info(
                "The stalled update run in machine {} is under way again; reporting it as {}",
                agent_id,
                resumed_activity,
            )

    def _poll_one_run(self, agent_id: AgentId, state: UiWorkspaceUpdate) -> None:
        aid_str = str(agent_id)
        probe = self.apply_window.probe_run(agent_id)
        status = probe.run_status
        is_records_run = _is_records_run(status, state, self.state_store.run_recurrence_id(agent_id))
        self.state_store.note_chat_agent_id(agent_id, probe.chat_agent_id)
        # In a listing, unlisted means deleted only for a chat the create named: one it did not may still be
        # landing.
        is_chat_listed_gone = (
            probe.is_probe_answered and probe.agent_liveness is UpdateAgentLiveness.GONE and bool(state.chat_agent_id)
        )
        if probe.is_chat_gone or is_chat_listed_gone:
            self.state_store.note_chat_gone(agent_id)
        if is_records_run:
            assert status is not None
            # The run's own record outranks the claim: its start is what the sweep dedups the file by,
            # its hold is what the Updates tab quotes, and its verdict ends the run.
            self.state_store.adopt_run_record(agent_id, status)
            if status.verdict is not None:
                self._waiting_streak_by_agent.pop(aid_str, None)
                self.apply_window.close_window(agent_id, reason="terminal verdict")
                self.handle_verdict(
                    agent_id, status.verdict, status.resulting_ref, status.started_at, status.verdict_at
                )
                return
        if probe.is_apply_in_progress:
            # Windowing on the poll's sighting means a normal apply is windowed
            # before its reveal ever fails a probe.
            self._waiting_streak_by_agent.pop(aid_str, None)
            self.apply_window.open_window(agent_id, apply_updated_at=probe.apply_updated_at)
            return
        if probe.activity is not None:
            self._waiting_streak_by_agent.pop(aid_str, None)
            if self.state_store.set_activity(
                agent_id, probe.activity, only_from=_POLLED_ACTIVITIES - {probe.activity}
            ):
                logger.info("Machine {} says its update run is {}; saying so", agent_id, probe.activity)
            return
        if is_records_run and status is not None and status.is_holding:
            # No debounce for a recorded hold.
            self._waiting_streak_by_agent.pop(aid_str, None)
            if self.state_store.set_activity(agent_id, UpdateActivity.WAITING, only_from=_MOVING_ACTIVITIES):
                logger.info("The update in machine {} is holding for the user; saying so", agent_id)
            return
        # The watchdog restarts a stopped lead only once that lead has put its run on the record.
        is_run_alive = probe.is_run_alive and (
            is_records_run or probe.agent_liveness is not UpdateAgentLiveness.STOPPED
        )
        if not is_run_alive:
            self._waiting_streak_by_agent.pop(aid_str, None)
            if self.state_store.set_activity(agent_id, UpdateActivity.STALLED, only_from=_POLLED_ACTIVITIES):
                logger.info("The update run in machine {} is gone with no verdict; unlocking the row", agent_id)
        elif probe.is_probe_answered and probe.is_agent_waiting:
            streak = self._waiting_streak_by_agent.get(aid_str, 0) + 1
            self._waiting_streak_by_agent[aid_str] = streak
            # Under the surfacing threshold the streak accrues and the row stays as it is; a hold the
            # record has since cleared already came off with the record's adoption above.
            if streak >= _WAITING_POLLS_BEFORE_SURFACING and self.state_store.set_activity(
                agent_id, UpdateActivity.WAITING, only_from=_MOVING_ACTIVITIES
            ):
                logger.info("The update agent in machine {} is waiting in its chat; saying so", agent_id)
        elif probe.is_probe_answered and probe.agent_liveness in (
            UpdateAgentLiveness.ALIVE,
            UpdateAgentLiveness.STOPPED,
        ):
            self._waiting_streak_by_agent.pop(aid_str, None)
            # Moving again. Once the record says the apply landed, the agent is finishing its
            # checks; without that, an apply no longer under way may have rolled back, so the
            # run is preparing. The window is left to close on its own (a verdict or its
            # deadline). A stopped lead that reached here is one the workspace's
            # watchdog is restarting.
            if is_records_run and status is not None and status.is_landed:
                self.state_store.set_activity(
                    agent_id,
                    UpdateActivity.FINISHING,
                    only_from=frozenset({UpdateActivity.RUNNING, UpdateActivity.WAITING, UpdateActivity.APPLYING}),
                )
            else:
                self.state_store.set_activity(
                    agent_id,
                    UpdateActivity.RUNNING,
                    only_from=frozenset({UpdateActivity.WAITING, UpdateActivity.APPLYING}),
                )
        else:
            # An unanswered probe is not evidence; the row and its streak stay put.
            pass

    def start_run_polling(self, concurrency_group: ConcurrencyGroup) -> None:
        """Start the liveness-poll strand. Idempotent."""
        if self._is_polling_started:
            return
        self._is_polling_started = True
        concurrency_group.start_new_thread(
            target=self._run_poll_loop,
            args=(concurrency_group,),
            name="update-run-poll",
            daemon=True,
            # The loop logs its own failures; a crash must not poison the root group.
            is_checked=False,
        )

    def stop_run_polling(self) -> None:
        """Stop the liveness-poll strand (it exits at its next wake)."""
        self._poll_stop_event.set()

    def _run_poll_loop(self, concurrency_group: ConcurrencyGroup) -> None:
        # Waits on the group's shutdown event so a quit does not wait out an interval.
        while not concurrency_group.shutdown_event.wait(timeout=_RUN_POLL_INTERVAL_SECONDS):
            if self._poll_stop_event.is_set():
                break
            try:
                self.poll_in_flight_runs()
            except (MindError, MngrError, OSError, RuntimeError, ValueError) as e:
                # One unprobeable machine must not end polling for the rest;
                # anything outside this set is a bug and kills the strand.
                logger.opt(exception=e).error("An update run-liveness poll failed; continuing")
        logger.debug("Exited the update run-liveness poll loop")
