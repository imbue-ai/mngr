"""Whether each workspace is behind the app's template pin, and what is being done about it.

Detection is a positive read: OUT_OF_DATE only when both sides parse as ``minds-v*``
and the workspace is on an earlier minor release, or sorts below at all on the alpha
channel; PATCH_AVAILABLE when it sorts below within the same minor release on any
other channel, which is never prompted for; SECURITY_UPDATE when the
workspace sorts below the hardcoded security floor and the app's ceiling does not, which
is prompted for even when the gap is only a patch; NEEDS_RECREATION when the
workspace's own version sorts below the hardcoded in-place cutoff, whatever the app is
pinned to, or when the forward has recorded the workspace's machine as one that keeps its
gateway (the marker beside the machine store, read where the kernel is); anything else is
UNKNOWN, never reported as behind but still dispatchable (the agent reads
the workspace's own upstream). The version comes from the workspace's own git. The
create-time label never moves after an update, so it is used only when it sorts below
the in-place cutoff: no update can have taken such a workspace past it. The git read
is an ``mngr exec``, so it only ever runs in the background sweep, never on a render path.

The machine's kernel is a second axis the same sweep reads, for the machines the app
holds root on (``kernel_security``): a kernel below the app's kernel security floor is
reported beside the template verdict, with the restart that applies the fix offered
where the app can run it. Updating the template changes nothing about the kernel.

How much of this the sweep does inside a workspace goes by the workspace's template
(``_UpdateSweepKind``). All of it holds for a workspace on a template from before
workspaces held their own update settings. One that holds them arms its own updates,
and its row is composed in the front end from the workspace's own routes: the sweep
arms, refreshes and queues nothing for it, and keeps only the version its status names
and its run's record, for the kernel fix and the apply window. One that is too new for
this build is asked for its status and nothing else.
"""

import threading
import time
from collections.abc import Callable
from collections.abc import Mapping
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from enum import auto
from typing import Final
from typing import Generic
from typing import TypeVar

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.kernel_security import KERNEL_SECURITY_FLOOR_PACKAGE_VERSION
from imbue.minds.desktop_client.kernel_security import KernelProbe
from imbue.minds.desktop_client.kernel_security import KernelProbeTransport
from imbue.minds.desktop_client.kernel_security import classify_kernel
from imbue.minds.desktop_client.kernel_security import is_kernel_fix_offered
from imbue.minds.desktop_client.minds_version import parse_minds_version
from imbue.minds.desktop_client.ui_models import UiUpdateRowState
from imbue.minds.desktop_client.ui_models import UiWorkspaceKernel
from imbue.minds.desktop_client.ui_models import UiWorkspaceUpdate
from imbue.minds.desktop_client.update_channel import ReleaseChannel
from imbue.minds.desktop_client.update_channel import is_every_release_offered
from imbue.minds.desktop_client.update_status import FAILURE_UPDATE_VERDICTS
from imbue.minds.desktop_client.update_status import IN_FLIGHT_ACTIVITIES
from imbue.minds.desktop_client.update_status import KernelFixActivity
from imbue.minds.desktop_client.update_status import KernelSecurityStatus
from imbue.minds.desktop_client.update_status import LANDED_UPDATE_VERDICTS
from imbue.minds.desktop_client.update_status import UpdateActivity
from imbue.minds.desktop_client.update_status import UpdateAvailability
from imbue.minds.desktop_client.update_status import UpdateDetectionFacts
from imbue.minds.desktop_client.update_status import UpdateDispatchFailure
from imbue.minds.desktop_client.update_status import UpdateLastDispatch
from imbue.minds.desktop_client.update_status import UpdateRunFacts
from imbue.minds.desktop_client.update_status import UpdateRunStatus
from imbue.minds.desktop_client.update_status import UpdateScheduleFacts
from imbue.minds.desktop_client.update_status import UpdateScheduleRecord
from imbue.minds.desktop_client.update_status import UpdateStartedBy
from imbue.minds.desktop_client.update_status import UpdateUnknownReason
from imbue.minds.desktop_client.update_status import UpdateVerdict
from imbue.minds.desktop_client.update_status import describe_skip_reason
from imbue.minds.desktop_client.update_status import parse_update_run_record
from imbue.minds.desktop_client.update_status import parse_update_skip_reason
from imbue.minds.desktop_client.update_workspace_command import UpdateWorkspaceFacts
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.desktop_client.workspace_facts_cache import is_run_dismissed
from imbue.minds.desktop_client.workspace_routes import READ_UPDATE
from imbue.minds.desktop_client.workspace_routes import WorkspaceRouteReach
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateAction
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateRun
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateSchedule
from imbue.minds.desktop_client.workspace_routes import WorkspaceUpdateState
from imbue.minds.desktop_client.workspace_routes import call_workspace_route
from imbue.minds.desktop_client.workspace_routes import is_workspace_too_new
from imbue.minds.desktop_client.workspace_version import read_workspace_current_version
from imbue.minds.errors import MindError
from imbue.minds.errors import WorkspaceFactsCacheError
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.workspace_programs.update_dispatcher import current_window
from imbue.mngr.errors import MngrError
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostState

# The mngr agent label stamped at create time with the resolved template ref.
ORIGINAL_MINDS_VERSION_LABEL: Final[str] = "original_minds_version"

# The oldest template release an update can still be applied to in place. A
# workspace below it is badged as needing recreation without a run being sent
# in to find that out.
OLDEST_IN_PLACE_UPDATABLE_VERSION: Final[str] = "minds-v0.3.10"

# The oldest template release with no known security issue. A workspace below
# it is prompted to update however small the gap, but only by a build whose
# ceiling is at or above it: a build that cannot deliver the fix does not claim
# to. Raised to a release's own tag by the release that fixes a security issue
# (docs/deploy/ops/app-release.md), never lowered. It stays above the in-place
# cutoff, so a workspace that needs recreating is missing the fix as well.
SECURITY_FLOOR_VERSION: Final[str] = "minds-v0.9.0"

_SECONDS_PER_DAY: Final[int] = 24 * 60 * 60


class UpdateDetection(FrozenModel):
    """One workspace's verdict against the app's ceiling, and why it is UNKNOWN when it is."""

    availability: UpdateAvailability = Field(description="The detection verdict")
    unknown_reason: UpdateUnknownReason | None = Field(
        default=None, description="Which side had no version; None whenever the verdict is not UNKNOWN"
    )


def is_below_in_place_update_floor(workspace_ref: str | None) -> bool:
    """Whether a workspace's own version predates everything an in-place update supports.

    A fact about the workspace alone, not about this build, so it is answerable
    without a ceiling -- and it gates every mutation that checks the running
    release's template code out onto the workspace, not only the full update.
    An unreadable version is never below the floor: refusing on a version nobody
    could read would strand ordinary workspaces.
    """
    workspace_version = parse_minds_version(workspace_ref)
    cutoff_version = parse_minds_version(OLDEST_IN_PLACE_UPDATABLE_VERSION)
    assert cutoff_version is not None
    return workspace_version is not None and workspace_version < cutoff_version


def derive_update_detection(
    workspace_ref: str | None,
    ceiling_ref: str | None,
    *,
    channel: ReleaseChannel,
    is_machine_recreation_required: bool = False,
) -> UpdateDetection:
    """Classify one workspace against the in-place cutoff, its machine, and the app's template ceiling.

    The two reasons for recreation are checked first and need only the
    workspace's side: a template below the in-place cutoff, and a machine the
    forward recorded as one that keeps its gateway; both are facts about the
    workspace, not about this build. Past them, both sides must parse as
    ``minds-v*``; a branch ceiling (dev build) makes every workspace UNKNOWN. With
    neither side readable the missing ceiling is reported, since it explains every
    row at once. A workspace below the security floor is SECURITY_UPDATE when the
    ceiling is not, whatever the size of the gap. Otherwise only a newer minor
    release is prompted for: a workspace behind by patch or prerelease alone is
    PATCH_AVAILABLE, except on a ``channel`` that is offered every release.
    """
    workspace_version = parse_minds_version(workspace_ref)
    ceiling_version = parse_minds_version(ceiling_ref)
    security_floor_version = parse_minds_version(SECURITY_FLOOR_VERSION)
    assert security_floor_version is not None
    if is_machine_recreation_required or is_below_in_place_update_floor(workspace_ref):
        return UpdateDetection(availability=UpdateAvailability.NEEDS_RECREATION)
    if ceiling_version is None:
        return UpdateDetection(
            availability=UpdateAvailability.UNKNOWN, unknown_reason=UpdateUnknownReason.NO_APP_VERSION
        )
    if workspace_version is None:
        return UpdateDetection(
            availability=UpdateAvailability.UNKNOWN, unknown_reason=UpdateUnknownReason.NO_MACHINE_VERSION
        )
    if workspace_version < security_floor_version and not ceiling_version < security_floor_version:
        return UpdateDetection(availability=UpdateAvailability.SECURITY_UPDATE)
    if workspace_version < ceiling_version:
        if workspace_version.is_same_minor_release(ceiling_version) and not is_every_release_offered(channel):
            return UpdateDetection(availability=UpdateAvailability.PATCH_AVAILABLE)
        return UpdateDetection(availability=UpdateAvailability.OUT_OF_DATE)
    if ceiling_version < workspace_version:
        return UpdateDetection(availability=UpdateAvailability.APP_BEHIND)
    return UpdateDetection(availability=UpdateAvailability.UP_TO_DATE)


def is_workspace_readable(host_state: HostState | None) -> bool:
    """Whether an in-workspace ``--no-start`` read can answer for a host in this state.

    Unknown counts as readable: a resolver with no host-state data must not leave every workspace unbadged.
    """
    return host_state is None or host_state is HostState.RUNNING


def topology_signature(host_state_by_agent: Mapping[AgentId, HostState | None]) -> frozenset[tuple[str, bool]]:
    """Everything a detection sweep's conclusions depend on, as one comparable value.

    Keyed on readability rather than raw host state so STOPPING -> STOPPED and a
    host missing from one partial snapshot do not read as a machine that moved.
    """
    return frozenset(
        (str(agent_id), is_workspace_readable(host_state)) for agent_id, host_state in host_state_by_agent.items()
    )


# A schedule file is stamped by the workspace's clock while the arm runs, before the app records how
# the arm's exec ended: up to the arm's own timeout earlier, give or take the clocks' skew.
_ARM_LANDED_MARGIN: Final[timedelta] = timedelta(minutes=10)


class _KernelFacts(FrozenModel):
    """The kernel half of a workspace's update state: the machine's last probe, and the app's own restart onto the fix."""

    transport: KernelProbeTransport | None = Field(
        default=None, description="How the machine is reached as root; None for a machine the app does not probe"
    )
    probe: KernelProbe | None = Field(default=None, description="The last answered probe; None until one answers")
    activity: KernelFixActivity = Field(default=KernelFixActivity.IDLE)
    failure: str = Field(default="", description="Why the last restart onto the fix did not land; '' when none")
    is_fix_landed: bool = Field(default=False, description="Whether the app's own restart landed the fix")

    @property
    def status(self) -> KernelSecurityStatus:
        return classify_kernel(self.probe, KERNEL_SECURITY_FLOOR_PACKAGE_VERSION)


def _is_landed_arm_of(
    schedule: UpdateScheduleRecord | None, previous: UpdateScheduleFacts, run: UpdateRunFacts
) -> bool:
    """Whether ``schedule`` is new to the row and was armed by the attempt whose failure the row records."""
    if schedule is None or schedule.armed_at is None or run.dispatch_failure is None:
        return False
    if previous.record is not None and previous.record.armed_at == schedule.armed_at:
        return False
    return (
        run.dispatch_attempted_at is not None and schedule.armed_at >= run.dispatch_attempted_at - _ARM_LANDED_MARGIN
    )


def _started_by(run: UpdateRunFacts, schedule: UpdateScheduleFacts) -> UpdateStartedBy | None:
    """How the row's run was started: its record's own word, else the dispatch that created its chat."""
    if run.record.started_by is not None:
        return run.record.started_by
    dispatch = schedule.last_dispatch
    if dispatch is not None and dispatch.chat_agent_name == run.record.chat_agent_name:
        return dispatch.started_by
    return None


def _chat_agent_id(run: UpdateRunFacts, schedule: UpdateScheduleFacts) -> str:
    if run.is_chat_gone:
        return ""
    if run.chat_agent_id:
        return run.chat_agent_id
    dispatch = schedule.last_dispatch
    if dispatch is not None and dispatch.chat_agent_name == run.record.chat_agent_name:
        return dispatch.chat_id
    return ""


def _without_outcome(record: UpdateRunStatus) -> UpdateRunStatus:
    """``record`` with how its run ended cleared, as a dismissed badge leaves it."""
    return record.model_copy_update(
        to_update(record.field_ref().verdict, None),
        to_update(record.field_ref().detail, ""),
        to_update(record.field_ref().in_place_compatible_ref, ""),
    )


def _compose_kernel(detected: UpdateDetectionFacts, kernel: _KernelFacts) -> UiWorkspaceKernel:
    """The kernel slice as the reader sees it; whether the fix is offered needs the template version too."""
    status = kernel.status
    return UiWorkspaceKernel(
        status=status,
        running_kernel=kernel.probe.running_kernel if kernel.probe is not None else "",
        fixed_version=KERNEL_SECURITY_FLOOR_PACKAGE_VERSION,
        is_fix_offered=is_kernel_fix_offered(
            status, kernel.transport, kernel.probe, detected.current_version, KERNEL_SECURITY_FLOOR_PACKAGE_VERSION
        ),
        activity=kernel.activity,
        failure=kernel.failure,
        is_fix_landed=kernel.is_fix_landed,
    )


@pure
def next_update_window(now: float, start_minute_utc: int, length_minutes: int) -> tuple[float, float]:
    """``(opens_at, closes_at)``, in seconds since the epoch, of the daily update window ``now`` is inside, else of
    the next one to open."""
    window = current_window(now, start_minute_utc, length_minutes)
    if window is not None:
        return window
    opens_at = now - now % _SECONDS_PER_DAY + start_minute_utc * 60
    if opens_at <= now:
        opens_at += _SECONDS_PER_DAY
    return opens_at, opens_at + length_minutes * 60


def _schedule_window(schedule: UpdateScheduleRecord | None, now: float) -> tuple[float | None, float | None]:
    if schedule is None:
        return None, None
    return next_update_window(now, schedule.window_start_minute_utc, schedule.window_length_minutes)


def _needs_sign_in(run: UpdateRunFacts, schedule_facts: UpdateScheduleFacts) -> bool:
    return run.is_sign_in_refused or schedule_facts.is_sign_in_skip_standing


def _compose(
    detected: UpdateDetectionFacts, run: UpdateRunFacts, schedule_facts: UpdateScheduleFacts, kernel: _KernelFacts
) -> UiWorkspaceUpdate:
    """One workspace's four slices as the one model every reader sees."""
    is_waiting = run.activity is UpdateActivity.WAITING
    schedule = schedule_facts.record
    window_opens_at, window_closes_at = _schedule_window(schedule, time.time())
    return UiWorkspaceUpdate(
        availability=detected.availability,
        unknown_reason=detected.unknown_reason,
        current_version=detected.current_version,
        supported_version=detected.supported_version,
        is_workspace_readable=detected.is_readable,
        activity=run.activity,
        run_started_at=run.record.started_at,
        is_hold_recorded=is_waiting and run.record.is_holding,
        hold_detail=run.record.hold_detail if is_waiting and run.record.is_holding else "",
        target_override=run.target_override,
        verdict=run.record.verdict,
        verdict_detail=run.record.detail,
        in_place_compatible_ref=run.record.in_place_compatible_ref,
        is_scheduled=schedule is not None,
        override_ref=schedule.override_ref if schedule is not None else "",
        is_schedule_auto_armed=schedule.is_auto_armed if schedule is not None else False,
        schedule_window_opens_at=window_opens_at,
        schedule_window_closes_at=window_closes_at,
        last_skip_reason=describe_skip_reason(schedule.last_skip_reason) if schedule is not None else "",
        needs_sign_in=_needs_sign_in(run, schedule_facts),
        is_decision_pending=run.record.verdict is UpdateVerdict.NEEDS_DECISION,
        started_by=_started_by(run, schedule_facts),
        success_note_version=run.success_note_version,
        chat_agent_name=run.record.chat_agent_name,
        chat_agent_id=_chat_agent_id(run, schedule_facts),
        is_chat_gone=run.is_chat_gone,
        dispatch_failure=run.dispatch_failure.message if run.dispatch_failure is not None else "",
        dispatch_failure_detail=run.dispatch_failure.detail if run.dispatch_failure is not None else "",
        dispatch_failure_code=run.dispatch_failure.code if run.dispatch_failure is not None else "",
        kernel=_compose_kernel(detected, kernel),
    )


class UpdateRowSlices(FrozenModel):
    """The slices the sweep keeps of one workspace's updates, which the state of its row is built from."""

    detected: UpdateDetectionFacts = Field(description="The workspace's version against the newest it may take")
    run: UpdateRunFacts = Field(description="The latest run, and what was asked for since")
    schedule: UpdateScheduleFacts = Field(description="The armed schedule and the last dispatch, as last read")


def _run_on_show(run: UpdateRunFacts, schedule_facts: UpdateScheduleFacts) -> WorkspaceUpdateRun | None:
    """The row's run in the shape a workspace's own update read answers it; None with nothing of a run to show."""
    record = run.record
    is_anything_of_a_run_there = (
        run.activity is not UpdateActivity.IDLE
        or bool(record.chat_agent_name)
        or record.started_at is not None
        or record.verdict is not None
        or bool(run.success_note_version)
    )
    if not is_anything_of_a_run_there:
        return None
    dispatch = schedule_facts.last_dispatch
    dispatch_of_run = dispatch if dispatch is not None and dispatch.chat_agent_name == record.chat_agent_name else None
    is_holding = run.activity is UpdateActivity.WAITING and record.is_holding
    return WorkspaceUpdateRun(
        started_at=record.started_at.timestamp() if record.started_at is not None else None,
        chat_agent_name=record.chat_agent_name,
        chat_id=_chat_agent_id(run, schedule_facts),
        is_chat_gone=run.is_chat_gone,
        started_by=_started_by(run, schedule_facts),
        target_ref=dispatch_of_run.target_ref if dispatch_of_run is not None else "",
        override_ref=run.target_override,
        is_holding=is_holding,
        hold_detail=record.hold_detail if is_holding else "",
        verdict=record.verdict,
        verdict_detail=record.detail,
        in_place_compatible_ref=record.in_place_compatible_ref,
        updated_to=run.success_note_version,
    )


def _allowed_actions(
    detected: UpdateDetectionFacts, run: UpdateRunFacts, *, is_scheduled: bool, is_update_skipped: bool
) -> tuple[WorkspaceUpdateAction, ...]:
    """What may be asked of the row as it stands, decided as a workspace's own update read decides it."""
    # A fresh run would set aside the work a pending decision is about, and a schedule armed during a run
    # outlives it.
    is_run_startable = (
        run.activity not in IN_FLIGHT_ACTIVITIES and run.record.verdict is not UpdateVerdict.NEEDS_DECISION
    )
    is_outcome_showing = run.record.verdict is not None or run.activity is UpdateActivity.STALLED
    is_allowed_by_action = {
        WorkspaceUpdateAction.START: is_run_startable,
        WorkspaceUpdateAction.SCHEDULE: is_run_startable,
        WorkspaceUpdateAction.CANCEL_SCHEDULE: is_scheduled,
        WorkspaceUpdateAction.SKIP: parse_minds_version(detected.supported_version) is not None
        and not is_update_skipped,
        WorkspaceUpdateAction.DISMISS_OUTCOME: is_outcome_showing or run.dispatch_failure is not None,
        WorkspaceUpdateAction.DISMISS_NOTE: bool(run.success_note_version),
    }
    return tuple(action for action, is_allowed in is_allowed_by_action.items() if is_allowed)


# A frame of facts replaces the last one whole, so nothing orders two row states the way a workspace's own
# answers are ordered. One fixed time keeps a frame that says nothing new equal to the last, which is what
# lets the publisher leave it unsent.
_HANDED_OVER_AS_OF: Final[float] = 0.0


# CLEANUP: drop this function, with ``UpdateRowSlices`` and the row state the facts hand over, once
# OLDEST_IN_PLACE_UPDATABLE_VERSION reaches the first template release whose workspaces hold their own update
# settings: until then it is what gives a workspace on an older template its row.
def build_update_row_state(
    slices: UpdateRowSlices,
    *,
    is_auto_update_enabled: bool,
    is_update_skipped: bool,
    is_backup_configured: bool,
    now: float,
) -> UiUpdateRowState:
    """What the sweep keeps of a workspace on a template from before workspaces held their own update settings,
    in the shape such a workspace's own update read would answer, so that the front end composes every row
    from one shape.

    ``is_auto_update_enabled`` is the workspace's own setting over its account's, and ``is_update_skipped``
    whether the user skipped this build's ceiling for it.
    """
    detected, run, schedule_facts = slices.detected, slices.run, slices.schedule
    schedule = schedule_facts.record
    dispatch = schedule_facts.last_dispatch
    needs_sign_in = _needs_sign_in(run, schedule_facts)
    window_opens_at, window_closes_at = _schedule_window(schedule, now)
    # A release a run already went out for is not armed again, and neither is one whose arm was refused.
    will_self_arm = (
        is_auto_update_enabled
        and detected.availability in (UpdateAvailability.OUT_OF_DATE, UpdateAvailability.SECURITY_UPDATE)
        and detected.is_readable
        and not needs_sign_in
        and not (is_update_skipped and schedule is None)
        and run.dispatch_failure is None
        and (dispatch.target_ref if dispatch is not None else "") != detected.supported_version
    )
    return UiUpdateRowState(
        state=WorkspaceUpdateState(
            as_of=_HANDED_OVER_AS_OF,
            installed_version=detected.current_version,
            settings=None,
            channel_version=None,
            activity=run.activity,
            run=_run_on_show(run, schedule_facts),
            start_failure=None,
            schedule=WorkspaceUpdateSchedule(
                target_ref=schedule.target_ref,
                override_ref=schedule.override_ref,
                is_auto_armed=schedule.is_auto_armed,
                window_opens_at=window_opens_at,
                window_closes_at=window_closes_at,
                last_skip_reason=parse_update_skip_reason(schedule.last_skip_reason),
                last_skip_code=schedule.last_skip_reason,
            )
            if schedule is not None
            else None,
            needs_sign_in=needs_sign_in,
            is_update_skipped=is_update_skipped,
            will_self_arm=will_self_arm,
            is_backup_configured=is_backup_configured,
            allowed_actions=_allowed_actions(
                detected, run, is_scheduled=schedule is not None, is_update_skipped=is_update_skipped
            ),
            run_record=None,
            last_start=None,
        ),
        availability=detected.availability,
        unknown_reason=detected.unknown_reason,
        supported_version=detected.supported_version,
        is_current=detected.is_readable,
        dispatch_failure=run.dispatch_failure,
    )


OnUpdateStateChangedCallback = Callable[[], None]


class WorkspaceUpdateFactsOfStore(FrozenModel):
    """What the store keeps of one workspace for the front end, which composes the workspace's row from it."""

    row_slices: UpdateRowSlices | None = Field(
        description="What the row's state is built from; None for a workspace whose update state the front end "
        "reads for itself"
    )
    is_applying: bool = Field(description="Whether the workspace's run is seen applying")
    kernel: UiWorkspaceKernel = Field(description="The kernel slice as the reader sees it")
    is_machine_recreation_required: bool = Field(
        description="Whether the workspace's machine keeps its gateway, so the workspace needs recreating"
    )


class WorkspaceUpdateStateStore(MutableModel):
    """Thread-safe per-workspace update state.

    Detection, run, and schedule facts are separate slices composed on read: a sweep
    landing mid-run cannot reset the activity, a verdict cannot erase the versions, and the
    schedule is only ever what the workspace's own file last said.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    facts_cache: WorkspaceFactsCache = Field(
        frozen=True,
        description="The per-workspace facts cache holding what the user dismissed, so a re-read run "
        "record does not restore it (the workspace's own dismissals file converges through it)",
    )

    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _detected_by_agent: dict[str, UpdateDetectionFacts] = PrivateAttr(default_factory=dict)
    _run_by_agent: dict[str, UpdateRunFacts] = PrivateAttr(default_factory=dict)
    _schedule_by_agent: dict[str, UpdateScheduleFacts] = PrivateAttr(default_factory=dict)
    _kernel_by_agent: dict[str, _KernelFacts] = PrivateAttr(default_factory=dict)
    # The workspaces whose update state the front end reads through their own routes. Of these the store keeps
    # the kernel, the detection the kernel fix is offered by, and at most the run, which the apply window asks
    # about.
    _front_end_read_agent_ids: set[str] = PrivateAttr(default_factory=set)
    _on_change_callbacks: list[OnUpdateStateChangedCallback] = PrivateAttr(default_factory=list)

    def add_on_change_callback(self, callback: OnUpdateStateChangedCallback) -> None:
        """Register a callback fired whenever any workspace's composed state changes."""
        with self._lock:
            self._on_change_callbacks.append(callback)

    def _fire_on_change(self) -> None:
        with self._lock:
            callbacks = list(self._on_change_callbacks)
        for callback in callbacks:
            try:
                callback()
            except (OSError, RuntimeError, ValueError) as e:
                logger.warning("An update-state change callback failed: {}", e)

    def record_detection(
        self,
        agent_id: AgentId,
        *,
        detection: UpdateDetection,
        current_version: str,
        supported_version: str,
        is_readable: bool,
        is_machine_recreation_required: bool = False,
    ) -> bool:
        """Store one workspace's detection result; return whether it changed.

        ``is_readable`` is whether this sweep could read the workspace, which is what it
        takes for the sweep to arm it. ``is_machine_recreation_required`` is what the
        forward recorded of the workspace's machine, which the detection was derived with.
        """
        detected = UpdateDetectionFacts(
            availability=detection.availability,
            unknown_reason=detection.unknown_reason,
            current_version=current_version,
            supported_version=supported_version,
            is_readable=is_readable,
            is_machine_recreation_required=is_machine_recreation_required,
        )
        with self._lock:
            is_changed = self._detected_by_agent.get(str(agent_id)) != detected
            self._detected_by_agent[str(agent_id)] = detected
        if is_changed:
            self._fire_on_change()
        return is_changed

    def leave_to_front_end(self, agent_id: AgentId, *, is_run_kept: bool) -> None:
        """The front end reads this workspace's update state through the workspace's own routes from here on.

        The schedule is dropped: nothing in the backend acts on it for such a workspace. The detection stays,
        since whether the kernel fix is offered depends on the workspace's version. ``is_run_kept`` keeps the
        run, which is how the apply window knows an update is applying there.
        """
        aid_str = str(agent_id)
        with self._lock:
            is_changed = (
                aid_str not in self._front_end_read_agent_ids
                or aid_str in self._schedule_by_agent
                or (not is_run_kept and aid_str in self._run_by_agent)
            )
            self._front_end_read_agent_ids.add(aid_str)
            self._schedule_by_agent.pop(aid_str, None)
            if not is_run_kept:
                self._run_by_agent.pop(aid_str, None)
        if is_changed:
            self._fire_on_change()

    def take_back_from_front_end(self, agent_id: AgentId) -> None:
        """The sweep keeps this workspace's whole update state again, and hands it to the front end."""
        aid_str = str(agent_id)
        with self._lock:
            is_changed = aid_str in self._front_end_read_agent_ids
            self._front_end_read_agent_ids.discard(aid_str)
        if is_changed:
            self._fire_on_change()

    def forget(self, agent_id: AgentId) -> None:
        """Drop the in-memory slices for a workspace the sweep no longer sees.

        The schedule file in the workspace is left alone: absence from a sweep is not
        evidence of destruction, and the row shows the file again once it is readable.
        """
        aid_str = str(agent_id)
        with self._lock:
            is_present = (
                aid_str in self._detected_by_agent
                or aid_str in self._run_by_agent
                or aid_str in self._schedule_by_agent
                or aid_str in self._kernel_by_agent
            )
            self._detected_by_agent.pop(aid_str, None)
            self._run_by_agent.pop(aid_str, None)
            self._schedule_by_agent.pop(aid_str, None)
            self._kernel_by_agent.pop(aid_str, None)
            self._front_end_read_agent_ids.discard(aid_str)
        if is_present:
            self._fire_on_change()

    def record_kernel_probe(
        self, agent_id: AgentId, *, transport: KernelProbeTransport | None, probe: KernelProbe | None
    ) -> None:
        """Store what the sweep read of the machine's kernel; a probe that did not answer keeps the last one.

        The app's own restart is left alone: a sweep landing mid-restart reads the
        machine before or after the restart, and the restart's own verification is
        what ends it.
        """
        aid_str = str(agent_id)
        with self._lock:
            previous = self._kernel_by_agent.get(aid_str, _KernelFacts())
            facts = previous.model_copy_update(
                to_update(previous.field_ref().transport, transport),
                to_update(previous.field_ref().probe, probe if probe is not None else previous.probe),
            )
            is_changed = facts != previous
            self._kernel_by_agent[aid_str] = facts
        if is_changed:
            self._fire_on_change()

    def try_begin_kernel_fix(self, agent_id: AgentId) -> bool:
        """Claim the machine's restart onto the fixed kernel, returning whether this caller won it.

        A run in flight holds the row as well: the restart would end its agent mid-run.
        """
        aid_str = str(agent_id)
        with self._lock:
            facts = self._kernel_by_agent.get(aid_str, _KernelFacts())
            if facts.activity is not KernelFixActivity.IDLE:
                return False
            if self._run_by_agent.get(aid_str, UpdateRunFacts()).activity in IN_FLIGHT_ACTIVITIES:
                return False
            self._kernel_by_agent[aid_str] = facts.model_copy_update(
                to_update(facts.field_ref().activity, KernelFixActivity.INSTALLING),
                to_update(facts.field_ref().failure, ""),
                to_update(facts.field_ref().is_fix_landed, False),
            )
        self._fire_on_change()
        return True

    def set_kernel_fix_activity(self, agent_id: AgentId, activity: KernelFixActivity) -> None:
        """Move the claimed restart on to its next step."""
        aid_str = str(agent_id)
        with self._lock:
            facts = self._kernel_by_agent.get(aid_str, _KernelFacts())
            self._kernel_by_agent[aid_str] = facts.model_copy_update(to_update(facts.field_ref().activity, activity))
        self._fire_on_change()

    def end_kernel_fix(self, agent_id: AgentId, *, probe: KernelProbe | None, failure: str) -> None:
        """End the claimed restart: with the probe that verified it, or why it did not land."""
        aid_str = str(agent_id)
        with self._lock:
            facts = self._kernel_by_agent.get(aid_str, _KernelFacts())
            landed_probe = probe if probe is not None else facts.probe
            self._kernel_by_agent[aid_str] = facts.model_copy_update(
                to_update(facts.field_ref().activity, KernelFixActivity.IDLE),
                to_update(facts.field_ref().probe, landed_probe),
                to_update(facts.field_ref().failure, failure),
                to_update(
                    facts.field_ref().is_fix_landed,
                    not failure
                    and classify_kernel(landed_probe, KERNEL_SECURITY_FLOOR_PACKAGE_VERSION)
                    is KernelSecurityStatus.FIXED,
                ),
            )
        self._fire_on_change()

    def record_schedule(
        self,
        agent_id: AgentId,
        *,
        schedule: UpdateScheduleRecord | None,
        last_dispatch: UpdateLastDispatch | None,
        is_signed_in: bool | None,
    ) -> None:
        """Store what the workspace's schedule file and last dispatch said; None clears a workspace with neither.

        A workspace that could not be read (stopped) is recorded with neither: it has no cron to
        run a schedule, so nothing is shown as scheduled there. A read that found an account
        signed in ends a sign-in refusal the last Schedule or Update now met, and one that found
        the schedule an unanswered arm wrote ends that arm's failure.
        """
        facts = UpdateScheduleFacts(record=schedule, last_dispatch=last_dispatch, is_signed_in=is_signed_in)
        aid_str = str(agent_id)
        with self._lock:
            previous = self._schedule_by_agent.get(aid_str, UpdateScheduleFacts())
            is_changed = previous != facts
            self._schedule_by_agent[aid_str] = facts
            run = self._run_by_agent.get(aid_str)
            if is_signed_in is True and run is not None and run.is_sign_in_refused:
                run = run.model_copy_update(to_update(run.field_ref().is_sign_in_refused, False))
                self._run_by_agent[aid_str] = run
                is_changed = True
            if run is not None and _is_landed_arm_of(schedule, previous, run):
                self._run_by_agent[aid_str] = run.model_copy_update(to_update(run.field_ref().dispatch_failure, None))
                is_changed = True
        if is_changed:
            self._fire_on_change()

    def record_armed_schedule(self, agent_id: AgentId, schedule: UpdateScheduleRecord) -> None:
        """An arm landed: the row is scheduled now, ahead of the sweep's next read, and no longer refused."""
        aid_str = str(agent_id)
        with self._lock:
            previous = self._schedule_by_agent.get(aid_str, UpdateScheduleFacts())
            self._schedule_by_agent[aid_str] = previous.model_copy_update(
                to_update(previous.field_ref().record, schedule),
                to_update(previous.field_ref().is_signed_in, None),
            )
            run = self._run_by_agent.get(aid_str, UpdateRunFacts())
            self._run_by_agent[aid_str] = run.model_copy_update(
                to_update(run.field_ref().is_sign_in_refused, False),
                to_update(run.field_ref().dispatch_failure, None),
            )
        self._fire_on_change()

    def clear_schedule(self, agent_id: AgentId) -> None:
        """A cancel landed: the row is no longer scheduled."""
        aid_str = str(agent_id)
        with self._lock:
            previous = self._schedule_by_agent.get(aid_str)
            if previous is None or previous.record is None:
                return
            self._schedule_by_agent[aid_str] = previous.model_copy_update(to_update(previous.field_ref().record, None))
        self._fire_on_change()

    def record_sign_in_refusal(self, agent_id: AgentId, *, is_refused: bool) -> None:
        """Note whether the last arm or start was refused for want of a signed-in account."""
        aid_str = str(agent_id)
        with self._lock:
            run = self._run_by_agent.get(aid_str, UpdateRunFacts())
            if run.is_sign_in_refused == is_refused:
                return
            self._run_by_agent[aid_str] = run.model_copy_update(
                to_update(run.field_ref().is_sign_in_refused, is_refused)
            )
        self._fire_on_change()

    def set_activity(
        self, agent_id: AgentId, activity: UpdateActivity, *, only_from: frozenset[UpdateActivity] | None = None
    ) -> bool:
        """Move a workspace's run activity; a run starting from IDLE sheds the previous run's outcome.

        ``only_from`` makes the move conditional under the lock, for the poll that
        decides from a reading up to a probe old; the return says whether it was taken.
        """
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str, UpdateRunFacts())
            if only_from is not None and facts.activity not in only_from:
                return False
            is_new_run = activity is not UpdateActivity.IDLE and facts.activity is UpdateActivity.IDLE
            # The badge must not keep saying "failed" over a run under way again.
            record = (
                UpdateRunStatus(chat_agent_name=facts.record.chat_agent_name, started_at=facts.record.started_at)
                if is_new_run
                else facts.record
            )
            self._run_by_agent[aid_str] = facts.model_copy_update(
                to_update(facts.field_ref().activity, activity),
                to_update(facts.field_ref().record, record),
                to_update(facts.field_ref().dispatch_failure, None if is_new_run else facts.dispatch_failure),
            )
        self._fire_on_change()
        return True

    def end_apply(self, agent_id: AgentId) -> bool:
        """Move an APPLYING row back to its agent's work: FINISHING once its record says the apply landed, else RUNNING.

        Nothing for a row that is not APPLYING; the return says whether it moved.
        """
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str)
            if facts is None or facts.activity is not UpdateActivity.APPLYING:
                return False
            activity = UpdateActivity.FINISHING if facts.record.is_landed else UpdateActivity.RUNNING
            self._run_by_agent[aid_str] = facts.model_copy_update(to_update(facts.field_ref().activity, activity))
        self._fire_on_change()
        return True

    def try_begin_run(self, agent_id: AgentId, *, target_override: str) -> bool:
        """Claim the run slot for ``agent_id``, returning whether this caller won it.

        Check and STARTING write share one lock: a dispatch spends minutes before
        it spawns, and more than one caller dispatches. The claim is the run's start;
        anything the run record reports from before it is an earlier run's. The
        chat's name is the workspace's to pick, so the claim names none until
        :meth:`adopt_dispatched_chat`. The app's own kernel restart holds the row
        too: it stops the machine the run would be spawned in.
        """
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str, UpdateRunFacts())
            if facts.activity in IN_FLIGHT_ACTIVITIES:
                return False
            if self._kernel_by_agent.get(aid_str, _KernelFacts()).activity is not KernelFixActivity.IDLE:
                return False
            self._run_by_agent[aid_str] = facts.model_copy_update(
                to_update(facts.field_ref().activity, UpdateActivity.STARTING),
                to_update(facts.field_ref().record, UpdateRunStatus(started_at=datetime.now(timezone.utc))),
                to_update(facts.field_ref().target_override, target_override),
                to_update(facts.field_ref().dispatch_failure, None),
                to_update(facts.field_ref().chat_agent_id, ""),
                to_update(facts.field_ref().is_chat_gone, False),
            )
        self._fire_on_change()
        return True

    def adopt_dispatched_chat(self, agent_id: AgentId, *, chat_agent_name: str, chat_agent_id: str) -> bool:
        """The claimed run's chat exists in the workspace.

        Taken from STARTING only; the row goes RUNNING under the chat's name, so the poll
        matches the run's own record to it. Returns whether it was taken.
        """
        return self._adopt_chat(agent_id, chat_agent_name, chat_agent_id, "", is_claimed_run=True, started_at=None)

    def adopt_run_under_way(
        self,
        agent_id: AgentId,
        *,
        chat_agent_name: str,
        chat_agent_id: str,
        run_started_at: datetime | None,
        recurrence_id: str,
    ) -> bool:
        """The run already under way in the workspace is this row's now, as :meth:`adopt_dispatched_chat` takes it.

        Without the claim's target or start: those were the press's. ``run_started_at`` is when the
        run under way began, as the workspace said (None when it did not): a record under the same
        chat name from before it is an earlier run's.
        """
        return self._adopt_chat(
            agent_id, chat_agent_name, chat_agent_id, recurrence_id, is_claimed_run=False, started_at=run_started_at
        )

    def _adopt_chat(
        self,
        agent_id: AgentId,
        chat_agent_name: str,
        chat_agent_id: str,
        recurrence_id: str,
        *,
        is_claimed_run: bool,
        started_at: datetime | None,
    ) -> bool:
        """``started_at`` is the run's start for a run under way; a claimed run keeps its claim's."""
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str, UpdateRunFacts())
            if facts.activity is not UpdateActivity.STARTING:
                return False
            self._run_by_agent[aid_str] = facts.model_copy_update(
                to_update(facts.field_ref().activity, UpdateActivity.RUNNING),
                to_update(
                    facts.field_ref().record,
                    facts.record.model_copy_update(
                        to_update(facts.record.field_ref().chat_agent_name, chat_agent_name),
                        to_update(facts.record.field_ref().recurrence_id, recurrence_id),
                        to_update(
                            facts.record.field_ref().started_at,
                            facts.record.started_at if is_claimed_run else started_at,
                        ),
                    ),
                ),
                to_update(facts.field_ref().chat_agent_id, chat_agent_id),
                to_update(facts.field_ref().is_chat_gone, False),
                to_update(facts.field_ref().is_sign_in_refused, False),
                to_update(facts.field_ref().target_override, facts.target_override if is_claimed_run else ""),
            )
        self._fire_on_change()
        return True

    def run_recurrence_id(self, agent_id: AgentId) -> str:
        """The recurrence of the Updates chat the row's run is, as its watch or its record named it; '' for none.

        Kept off the composed row, which the app's pages read: only the app matches runs by it.
        """
        with self._lock:
            facts = self._run_by_agent.get(str(agent_id))
        return facts.record.recurrence_id if facts is not None else ""

    def note_chat_agent_id(self, agent_id: AgentId, chat_agent_id: str) -> None:
        """Remember the in-flight run's chat id, as the poll's listing names it, so its chat can be opened."""
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str)
            if facts is None or not chat_agent_id or facts.chat_agent_id == chat_agent_id:
                return
            self._run_by_agent[aid_str] = facts.model_copy_update(
                to_update(facts.field_ref().chat_agent_id, chat_agent_id)
            )
        self._fire_on_change()

    def note_chat_gone(self, agent_id: AgentId) -> None:
        """The poll found the in-flight run's chat deleted: there is nothing left to open."""
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str)
            if facts is None or facts.is_chat_gone:
                return
            self._run_by_agent[aid_str] = facts.model_copy_update(to_update(facts.field_ref().is_chat_gone, True))
        self._fire_on_change()

    def observe_run_record_chat(self, agent_id: AgentId, status: UpdateRunStatus, chat_agent_id: str) -> None:
        """Give an out-of-flight row holding ``status`` the chat the workspace listed for it ('' when it lists none).

        In-flight rows are the poll's: until a dispatched run's agent writes its record, ``run.json`` still names
        an earlier run's chat.
        """
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str)
            if facts is None or facts.activity in IN_FLIGHT_ACTIVITIES:
                return
            if (facts.record.started_at, facts.record.chat_agent_name) != (status.started_at, status.chat_agent_name):
                return
            new_facts = facts.model_copy_update(
                to_update(facts.field_ref().chat_agent_id, chat_agent_id),
                to_update(facts.field_ref().is_chat_gone, not chat_agent_id),
            )
            if new_facts == facts:
                return
            self._run_by_agent[aid_str] = new_facts
        self._fire_on_change()

    def release_failed_claim(self, agent_id: AgentId, failure: UpdateDispatchFailure | None) -> bool:
        """Hand back a run slot whose dispatch never went out, recording why; return whether it was released.

        Taken only from STARTING: a spawn that timed out after creating the chat
        has a live run the poll may already have entered as RUNNING, and writing
        IDLE over it would let a retry start a second update. Such a run is not
        a failure, so nothing is recorded either.
        """
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str, UpdateRunFacts())
            if facts.activity is not UpdateActivity.STARTING:
                return False
            self._run_by_agent[aid_str] = facts.model_copy_update(
                to_update(facts.field_ref().activity, UpdateActivity.IDLE),
                to_update(facts.field_ref().dispatch_failure, failure),
                to_update(facts.field_ref().dispatch_attempted_at, facts.record.started_at),
            )
        self._fire_on_change()
        return True

    def record_skipped_dispatch(self, agent_id: AgentId, failure: UpdateDispatchFailure) -> bool:
        """Record why a run asked for was declined before it claimed the slot; return whether it was recorded.

        Nothing for a row with a run in flight: that run is the answer to the request.
        """
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str, UpdateRunFacts())
            if facts.activity in IN_FLIGHT_ACTIVITIES:
                return False
            self._run_by_agent[aid_str] = facts.model_copy_update(
                to_update(facts.field_ref().dispatch_failure, failure),
                to_update(facts.field_ref().dispatch_attempted_at, datetime.now(timezone.utc)),
            )
        self._fire_on_change()
        return True

    def adopt_run_record(self, agent_id: AgentId, status: UpdateRunStatus) -> None:
        """The poll read the in-flight run's own record: it becomes the row's, and its verdict ends the run.

        Nothing for a row that is not in flight; a verdict landing there is the sweep's to observe. A record
        with no recurrence id keeps the one the run's watch named: an older writer drops it mid-run.
        """
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str)
            if facts is None or facts.activity not in IN_FLIGHT_ACTIVITIES:
                return
            if not status.recurrence_id:
                status = status.model_copy_update(
                    to_update(status.field_ref().recurrence_id, facts.record.recurrence_id)
                )
            new_facts = facts.with_record(status)
            if new_facts == facts:
                return
            self._run_by_agent[aid_str] = new_facts
        self._fire_on_change()

    def observe_run_record(self, agent_id: AgentId, status: UpdateRunStatus) -> None:
        """Fold the workspace's own run record (``run.json``) into an out-of-flight row.

        How a run the app did not dispatch, or one that finished while it was
        closed, becomes visible. In-flight rows are the poll's. A verdict lands
        without the watched-run close-out: the sweep just re-read the version.
        ``started_at`` dedups re-reads.
        """
        aid_str = str(agent_id)
        # The one directory glob is paid off the lock the composed reads take; the
        # read that decides is under it, since a dismissal writes the store and
        # clears the row together, and an older store beside the cleared row would
        # restore what was just dismissed.
        self.facts_cache.load()
        with self._lock:
            facts = self._run_by_agent.get(aid_str, UpdateRunFacts())
            if facts.activity in IN_FLIGHT_ACTIVITIES:
                return
            dismissals = self.facts_cache.read(agent_id)
            is_same_run = status.started_at is not None and status.started_at == facts.record.started_at
            is_outcome_dismissed = is_run_dismissed(dismissals.outcome_run_started_at, status.started_at)
            # A landed run's note is dismissed on its own, so a relaunch still earns it under a dismissed badge.
            if is_outcome_dismissed and (
                is_same_run or status.started_at is None or status.verdict not in LANDED_UPDATE_VERDICTS
            ):
                return
            if status.verdict is None:
                # A verdictless record with no chat name would lock the row for
                # good: the liveness probe could never match its agent.
                if is_same_run or not status.chat_agent_name:
                    return
                new_facts = facts.model_copy_update(
                    to_update(
                        facts.field_ref().activity,
                        UpdateActivity.FINISHING if status.is_landed else UpdateActivity.RUNNING,
                    ),
                    to_update(facts.field_ref().record, status),
                    to_update(facts.field_ref().target_override, ""),
                )
            else:
                if is_same_run and facts.record.verdict is status.verdict:
                    return
                new_facts = facts.model_copy_update(to_update(facts.field_ref().target_override, "")).with_record(
                    status
                )
                if new_facts.success_note_version and is_run_dismissed(
                    dismissals.note_run_started_at, new_facts.success_note_run_started_at
                ):
                    new_facts = new_facts.model_copy_update(
                        to_update(new_facts.field_ref().success_note_version, ""),
                        to_update(new_facts.field_ref().success_note_at, None),
                        to_update(new_facts.field_ref().success_note_run_started_at, None),
                    )
                if is_outcome_dismissed:
                    new_facts = new_facts.model_copy_update(
                        to_update(new_facts.field_ref().record, _without_outcome(new_facts.record))
                    )
            # An earlier run's record re-read after a failed attempt says nothing about that attempt.
            is_newer_than_failed_attempt = (
                status.started_at is not None
                and facts.dispatch_attempted_at is not None
                and status.started_at >= facts.dispatch_attempted_at
            )
            if is_newer_than_failed_attempt:
                new_facts = new_facts.model_copy_update(to_update(new_facts.field_ref().dispatch_failure, None))
            # The held chat id is the earlier run's, even under the same (reused) chat name; the last
            # dispatch names this one's.
            if not is_same_run:
                new_facts = new_facts.model_copy_update(
                    to_update(new_facts.field_ref().chat_agent_id, ""),
                    to_update(new_facts.field_ref().is_chat_gone, False),
                )
            self._run_by_agent[aid_str] = new_facts
        self._fire_on_change()

    def dismiss_success_note(self, agent_id: AgentId) -> None:
        """Clear the "Updated to X" note for a workspace (the user dismissed it).

        The run that earned the note is persisted, so neither this launch's sweep
        nor a later one re-earns it from the same record. The write shares the
        lock hold: a sweep landing between the memory clear and the write would
        read a store that does not know about the dismissal yet.
        """
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str)
            if facts is None or not facts.success_note_version:
                return
            if facts.success_note_run_started_at is not None:
                self.facts_cache.dismiss_note(agent_id, facts.success_note_run_started_at)
            else:
                logger.warning(
                    "Clearing {}'s update note without remembering it: the run that earned it has no readable "
                    "start to key the dismissal on, so the next launch will show the note again",
                    agent_id,
                )
            self._run_by_agent[aid_str] = facts.model_copy_update(
                to_update(facts.field_ref().success_note_version, ""),
                to_update(facts.field_ref().success_note_at, None),
                to_update(facts.field_ref().success_note_run_started_at, None),
            )
        self._fire_on_change()

    def dismiss_run_outcome(self, agent_id: AgentId) -> None:
        """Clear how the last run ended, or why the last one asked for never went out (the user acknowledged it).

        STALLED draws the same "Update didn't finish" badge as a verdict, so it is
        dismissible too and goes back to IDLE. The dismissed run's start is
        persisted so the sweep's re-read of the record, in this launch or a
        later one, does not restore it. A failed dispatch is held only in
        memory, so there is nothing of it to persist.
        """
        aid_str = str(agent_id)
        with self._lock:
            facts = self._run_by_agent.get(aid_str)
            if facts is None:
                return
            is_run_outcome_showing = facts.record.verdict is not None or facts.activity is UpdateActivity.STALLED
            if not is_run_outcome_showing and facts.dispatch_failure is None:
                return
            record = facts.record
            if is_run_outcome_showing:
                if record.started_at is not None:
                    self.facts_cache.dismiss_outcome(agent_id, record.started_at)
                else:
                    logger.warning(
                        "Clearing {}'s update outcome without remembering it: the run has no readable start to key "
                        "the dismissal on, so the next launch will report the outcome again",
                        agent_id,
                    )
            self._run_by_agent[aid_str] = facts.model_copy_update(
                to_update(
                    facts.field_ref().activity,
                    UpdateActivity.IDLE if facts.activity is UpdateActivity.STALLED else facts.activity,
                ),
                to_update(facts.field_ref().record, _without_outcome(record) if is_run_outcome_showing else record),
                to_update(facts.field_ref().dispatch_failure, None),
            )
        self._fire_on_change()

    def get(self, agent_id: AgentId) -> UiWorkspaceUpdate:
        """The composed state for one workspace (all-unknown defaults when unseen)."""
        aid_str = str(agent_id)
        with self._lock:
            detected = self._detected_by_agent.get(aid_str, UpdateDetectionFacts())
            run = self._run_by_agent.get(aid_str, UpdateRunFacts())
            schedule = self._schedule_by_agent.get(aid_str, UpdateScheduleFacts())
            kernel = self._kernel_by_agent.get(aid_str, _KernelFacts())
        return _compose(detected, run, schedule, kernel)

    def facts_snapshot(self) -> dict[str, WorkspaceUpdateFactsOfStore]:
        """What the front end composes each workspace's row from, for every workspace any writer has touched."""
        with self._lock:
            facts_by_agent: dict[str, WorkspaceUpdateFactsOfStore] = {}
            for aid_str in self._known_agent_ids_locked():
                detected = self._detected_by_agent.get(aid_str, UpdateDetectionFacts())
                run = self._run_by_agent.get(aid_str, UpdateRunFacts())
                is_front_end_read = aid_str in self._front_end_read_agent_ids
                facts_by_agent[aid_str] = WorkspaceUpdateFactsOfStore(
                    row_slices=None
                    if is_front_end_read
                    else UpdateRowSlices(
                        detected=detected,
                        run=run,
                        schedule=self._schedule_by_agent.get(aid_str, UpdateScheduleFacts()),
                    ),
                    is_applying=run.activity is UpdateActivity.APPLYING,
                    kernel=_compose_kernel(detected, self._kernel_by_agent.get(aid_str, _KernelFacts())),
                    is_machine_recreation_required=detected.is_machine_recreation_required,
                )
            return facts_by_agent

    def _known_agent_ids_locked(self) -> set[str]:
        """Every workspace any writer has touched. Must hold ``self._lock``."""
        return (
            set(self._detected_by_agent)
            | set(self._run_by_agent)
            | set(self._schedule_by_agent)
            | set(self._kernel_by_agent)
            | self._front_end_read_agent_ids
        )

    def snapshot(self) -> dict[str, UiWorkspaceUpdate]:
        """The composed state for every workspace any writer has touched."""
        with self._lock:
            agent_ids = self._known_agent_ids_locked()
            return {
                aid_str: _compose(
                    self._detected_by_agent.get(aid_str, UpdateDetectionFacts()),
                    self._run_by_agent.get(aid_str, UpdateRunFacts()),
                    self._schedule_by_agent.get(aid_str, UpdateScheduleFacts()),
                    self._kernel_by_agent.get(aid_str, _KernelFacts()),
                )
                for aid_str in agent_ids
            }


# A slow backstop: versions change only when an update lands (which fires its
# own refresh) or a workspace starts (a topology change).
_DETECTION_INTERVAL_SECONDS: Final[float] = 300.0

# How soon a workspace whose status has never answered is asked again. A new workspace's host is readable
# before its shell serves, and until its status answers nothing says whether the front end reads its updates.
_UNANSWERED_RETRY_SECONDS: Final[float] = 15.0

# After this many early asks an unanswered workspace is left to the backstop sweep.
_MAX_UNANSWERED_RETRIES: Final[int] = 20

# Bounds how long a quit waits for this strand.
_SHUTDOWN_CHECK_INTERVAL_SECONDS: Final[float] = 1.0

# Each read is an ``mngr exec`` that may spawn its own warm process, so this
# bounds processes rather than just threads.
_MAX_CONCURRENT_VERSION_READS: Final[int] = 4

# How long the read of a self-arming workspace's run record may take: its shell answering from its own files.
_RUN_RECORD_READ_TIMEOUT_SECONDS: Final[float] = 30.0


ReadT = TypeVar("ReadT")


class _CachedRead(FrozenModel, Generic[ReadT]):
    """One successful read from a machine (its git version, its kernel), and when it landed."""

    value: ReadT = Field(description="What was read")
    read_at_monotonic: float = Field(description="``time.monotonic()`` when the read landed")
    is_reread_due: bool = Field(
        default=False,
        description="Set once the machine has been unreadable since the read; the next readable sweep re-reads "
        "whatever the interval says",
    )


class AutoUpdatePolicy(FrozenModel):
    """What auto-update does for one workspace: its own setting when it has one, else the app-wide one."""

    is_enabled: bool = Field(description="Whether the app arms this workspace's update itself when it falls behind")
    skipped_target_ref: str = Field(
        description="The release the user skipped for this workspace; '' when they skipped none"
    )


def should_auto_arm(
    state: UiWorkspaceUpdate, policy: AutoUpdatePolicy, ceiling_ref: str, last_dispatch: UpdateLastDispatch | None
) -> bool:
    """Whether the sweep arms this workspace's update for the user.

    Only a workspace offered its update (see :attr:`UiWorkspaceUpdate.is_update_offered`), with
    nothing armed or running, no decision pending, and this release not skipped. A release a run
    already went out for is not re-armed: the workspace is still behind, so that run failed or
    stalled, and only a newer ceiling is a reason to try again unwatched. Reading the failure
    dismisses it from the row, so the dispatch record, not the row, is what remembers the attempt.
    A failure still on the row holds the release back unless it is the last dispatch's run and that
    run aimed elsewhere: at an older ceiling, or at a version the user named.
    """
    if not policy.is_enabled or not state.is_update_offered or state.is_scheduled or state.is_run_in_flight:
        return False
    if state.is_decision_pending or policy.skipped_target_ref == ceiling_ref:
        return False
    if last_dispatch is not None and last_dispatch.target_ref == ceiling_ref:
        return False
    if state.verdict in FAILURE_UPDATE_VERDICTS or state.activity is UpdateActivity.STALLED:
        # A failure the last dispatch did not make says nothing of what it aimed at.
        return last_dispatch is not None and last_dispatch.chat_agent_name == state.chat_agent_name
    return True


class _UpdateSweepKind(UpperCaseStrEnum):
    """What the sweep does inside one workspace, decided from the workspace's status on every pass."""

    SWEPT = auto()
    """A template from before workspaces held their own update settings: the sweep reads its updates, keeps an
    armed schedule current, delivers queued skips and dismissals, and arms it under auto-update."""
    ARMS_ITSELF = auto()
    """The workspace names the update settings operation: it arms its own updates and the front end reads its
    update state, so the sweep only watches its run for the apply window."""
    TOO_NEW = auto()
    """The workspace's compatibility number is higher than this build knows: nothing is run inside it."""
    UNASKED = auto()
    """The workspace could not be asked, and no status of it has ever said it arms itself: nothing is run inside
    it this pass."""


class WorkspaceUpdateDetector(MutableModel):
    """Background sweep that keeps every workspace's detection slice current.

    One pass per interval plus on-demand passes. Between them, a workspace whose status has
    never answered is asked again by itself, a bounded number of times. A workspace never read
    this session is UNKNOWN, unless its create-time label is below the in-place cutoff.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    store: WorkspaceUpdateStateStore = Field(frozen=True, description="Where detection results are published")
    backend_resolver: BackendResolverInterface = Field(
        frozen=True,
        description="Source of the active workspaces, their host states, the host each one is on, and their "
        "create-time labels",
    )
    mngr_caller: MngrCaller = Field(frozen=True, description="Runs the in-workspace git read")
    workspace_routes: WorkspaceRoutesClient | None = Field(
        default=None,
        frozen=True,
        description="Asks a workspace's own status route for its version and for whether it arms its own "
        "updates; None reads the version with git alone and sweeps every workspace",
    )
    concurrency_group: ConcurrencyGroup = Field(
        frozen=True, description="Parent group for the sweep strand and for each sweep's concurrent reads"
    )
    read_supported_version: Callable[[], str] = Field(
        frozen=True, description="The app's template ceiling (``default_workspace_template_ref``)"
    )
    read_release_channel: Callable[[], ReleaseChannel] = Field(
        frozen=True,
        description="The release channel the app takes its own updates from, which sets how far behind a "
        "workspace must be to be offered its update",
    )
    read_update_facts: Callable[[AgentId, bool], UpdateWorkspaceFacts | None] = Field(
        frozen=True,
        description="Runs the workspace's update command in its read mode: the run record, the schedule file "
        "(refreshed on the way with the app's current ceiling, window and zone), and the last dispatch, plus "
        "whether an account is signed in when the second argument asks. How a run the app did not dispatch -- "
        "scheduled, launched by hand, or finished while the app was closed -- reaches the row. None when the "
        "workspace did not answer.",
    )
    read_auto_update_policy: Callable[[AgentId], AutoUpdatePolicy] = Field(
        frozen=True, description="The app-wide auto-update setting and this workspace's skipped release"
    )
    arm_for_auto_update: Callable[[AgentId], None] = Field(
        frozen=True, description="Arms a workspace's update through the update service, as the user's Schedule does"
    )
    kernel_transport_for: Callable[[AgentId], KernelProbeTransport | None] = Field(
        frozen=True,
        description="How a workspace's machine is reached as root for its kernel probe; None for a machine the app "
        "does not probe (Imbue Cloud, Modal, the user's own Docker host)",
    )
    read_kernel_probe: Callable[[AgentId, KernelProbeTransport], KernelProbe | None] = Field(
        frozen=True,
        description="Runs the kernel probe as root on the workspace's machine, never starting a stopped one; None "
        "when it did not answer",
    )
    is_machine_recreation_required_for: Callable[[AgentId], bool] = Field(
        frozen=True,
        description="Whether the forward has recorded the workspace's machine as one that keeps its gateway for "
        "good (the marker beside its machine store), so the workspace takes the new permissions system only by "
        "being recreated",
    )
    is_machine_read_for: Callable[[AgentId], bool] = Field(
        frozen=True,
        description="Whether this computer knows as much as it can of the workspace's machine: for one that could "
        "run the doorway, whether the forward has finished a provisioning pass on it (before which a machine "
        "that keeps its gateway is not yet recorded as one) or recorded it as newer than this build. Auto-update "
        "arms nothing until it does.",
    )
    interval_seconds: float = Field(default=_DETECTION_INTERVAL_SECONDS, description="Seconds between backstop sweeps")
    unanswered_retry_seconds: float = Field(
        default=_UNANSWERED_RETRY_SECONDS,
        description="Seconds until a workspace whose status has never answered is asked again",
    )

    _wake_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    _stop_event: threading.Event = PrivateAttr(default_factory=threading.Event)
    _cache_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _cached_read_by_agent: dict[str, _CachedRead[str]] = PrivateAttr(default_factory=dict)
    _cached_kernel_by_agent: dict[str, _CachedRead[KernelProbe]] = PrivateAttr(default_factory=dict)
    # agent_id_str -> the kind its status last decided, for a pass in which it cannot be asked.
    _last_kind_by_agent: dict[str, _UpdateSweepKind] = PrivateAttr(default_factory=dict)
    # agent_id_str -> how many early asks are left for a readable workspace whose status has never answered.
    _unanswered_retries_left_by_agent: dict[str, int] = PrivateAttr(default_factory=dict)
    _signature_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _last_topology_signature: frozenset[tuple[str, bool]] | None = PrivateAttr(default=None)
    _is_started: bool = PrivateAttr(default=False)

    def start(self) -> None:
        """Start the sweep strand. Idempotent."""
        if self._is_started:
            return
        self._is_started = True
        self.concurrency_group.start_new_thread(
            target=self._run_loop,
            name="workspace-update-detector",
            daemon=True,
            # The loop logs its own failures; a crash must not poison the root group.
            is_checked=False,
        )

    def stop(self) -> None:
        """Stop the sweep strand (it exits at its next wake)."""
        self._stop_event.set()
        self._wake_event.set()

    def request_pass(self) -> None:
        """Ask for a sweep soon (a verdict landed, a workspace started). Thread-safe."""
        self._wake_event.set()

    def notify_topology_changed(self) -> None:
        """Wake a sweep only if the workspace set or a host's readability moved.

        Most resolver changes leave the workspace set alone, and waking a sweep on
        each turned the backstop into a continuous ``mngr exec`` loop. Runs on the
        discovery thread.
        """
        signature = topology_signature(self.backend_resolver.list_active_workspace_host_states())
        with self._signature_lock:
            if signature == self._last_topology_signature:
                return
            self._last_topology_signature = signature
        self._wake_event.set()

    def invalidate_cached_version(self, agent_id: AgentId) -> None:
        """Forget the cached read for a workspace whose version may have just moved."""
        with self._cache_lock:
            self._cached_read_by_agent.pop(str(agent_id), None)

    def invalidate_cached_kernel(self, agent_id: AgentId) -> None:
        """Forget the cached kernel probe of a machine that just restarted."""
        with self._cache_lock:
            self._cached_kernel_by_agent.pop(str(agent_id), None)

    def run_pass(self) -> None:
        """One synchronous detection sweep over every active workspace."""
        supported_version = self.read_supported_version()
        channel = self.read_release_channel()
        # Active, not known: the known set retains workspaces whose host was destroyed.
        host_state_by_agent = self.backend_resolver.list_active_workspace_host_states()
        self._detect_all(host_state_by_agent, supported_version, channel)
        active_id_strs = {str(agent_id) for agent_id in host_state_by_agent}
        for stale_id_str, state in self.store.snapshot().items():
            if stale_id_str in active_id_strs:
                continue
            # A crashed provider publishes an empty agent list; forgetting a run
            # on that would unlock the row mid-update and blind the apply window's
            # recovery guard. Only positive evidence ends a run.
            if state.is_run_in_flight:
                continue
            self.store.forget(AgentId(stale_id_str))
        with self._cache_lock:
            for stale_id_str in set(self._cached_read_by_agent) - active_id_strs:
                del self._cached_read_by_agent[stale_id_str]
            for stale_id_str in set(self._cached_kernel_by_agent) - active_id_strs:
                del self._cached_kernel_by_agent[stale_id_str]
            for stale_id_str in set(self._last_kind_by_agent) - active_id_strs:
                del self._last_kind_by_agent[stale_id_str]
            for stale_id_str in set(self._unanswered_retries_left_by_agent) - active_id_strs:
                del self._unanswered_retries_left_by_agent[stale_id_str]

    def run_unanswered_pass(self) -> None:
        """Ask again each workspace whose status has never answered, and nothing of any other workspace."""
        with self._cache_lock:
            owed_id_strs = {
                aid_str for aid_str, retries_left in self._unanswered_retries_left_by_agent.items() if retries_left > 0
            }
            for aid_str in owed_id_strs:
                self._unanswered_retries_left_by_agent[aid_str] -= 1
        if not owed_id_strs:
            return
        host_state_by_agent = {
            agent_id: host_state
            for agent_id, host_state in self.backend_resolver.list_active_workspace_host_states().items()
            if str(agent_id) in owed_id_strs
        }
        self._detect_all(host_state_by_agent, self.read_supported_version(), self.read_release_channel())

    def _is_unanswered_retry_owed(self) -> bool:
        with self._cache_lock:
            return any(retries_left > 0 for retries_left in self._unanswered_retries_left_by_agent.values())

    def _detect_all(
        self,
        host_state_by_agent: Mapping[AgentId, HostState | None],
        supported_version: str,
        channel: ReleaseChannel,
    ) -> None:
        """Detect every workspace, reading concurrently so no badge waits on discovery's unstable ordering.

        A read that raises ends the pass once every read has returned; the loop
        retries at the next wake.
        """
        items = tuple(host_state_by_agent.items())
        if len(items) <= 1:
            for agent_id, host_state in items:
                self._detect_one(agent_id, host_state, supported_version, channel)
            return
        read_slots = threading.Semaphore(_MAX_CONCURRENT_VERSION_READS)
        # No exit timeout: the group's default is shorter than a real sweep, and
        # a timed-out exit raises ConcurrencyGroupError, which would kill the
        # strand. The reads' own exec timeouts bound the wait.
        with self.concurrency_group.make_concurrency_group(
            "workspace-update-reads", exit_timeout_seconds=float("inf")
        ) as reads:
            for agent_id, host_state in items:
                reads.start_new_thread(
                    target=self._detect_one_within_slot,
                    args=(read_slots, agent_id, host_state, supported_version, channel),
                    name=f"workspace-update-read-{agent_id}",
                    daemon=True,
                )

    def _detect_one_within_slot(
        self,
        read_slots: threading.Semaphore,
        agent_id: AgentId,
        host_state: HostState | None,
        supported_version: str,
        channel: ReleaseChannel,
    ) -> None:
        """One concurrent read, held to the sweep's slot count."""
        with read_slots:
            self._detect_one(agent_id, host_state, supported_version, channel)

    def _sweep_kind(self, agent_id: AgentId, host_state: HostState | None) -> _UpdateSweepKind:
        """What this pass does inside the workspace, from the workspace's own status.

        A workspace that names the update settings operation arms its own updates. One whose host cannot
        answer, or whose status did not, keeps the kind it last had: a workspace that arms itself must not be
        swept because it was stopped, nor one that does not left unswept because its shell was restarting.
        That a workspace arms itself is kept across launches, in the facts cache: handed back to the sweep for
        being stopped when the app started, its update actions would go to the backend's handlers, which
        keep what they are told where such a workspace never reads it. A status that is too new says nothing
        of the update settings, so what is kept stays as the last status that could be read left it.
        With no routes client no workspace can be asked, and every one is swept.
        """
        if self.workspace_routes is None:
            return _UpdateSweepKind.SWEPT
        aid_str = str(agent_id)
        with self._cache_lock:
            last_kind = self._last_kind_by_agent.get(aid_str)
        if last_kind is None:
            last_kind = (
                _UpdateSweepKind.ARMS_ITSELF
                if self.store.facts_cache.is_holding_update_settings(agent_id)
                else _UpdateSweepKind.UNASKED
            )
        if not is_workspace_readable(host_state):
            # Nothing is asked of it, so its early asks are not spent: it is owed them afresh once it can answer.
            with self._cache_lock:
                self._unanswered_retries_left_by_agent.pop(aid_str, None)
            return last_kind
        status = self.workspace_routes.read_status(agent_id)
        if self.workspace_routes.is_status_too_new(agent_id, status):
            kind = _UpdateSweepKind.TOO_NEW
        elif status.reach is WorkspaceRouteReach.NOT_REACHED:
            if last_kind is _UpdateSweepKind.UNASKED:
                with self._cache_lock:
                    self._unanswered_retries_left_by_agent.setdefault(aid_str, _MAX_UNANSWERED_RETRIES)
            return last_kind
        elif status.is_holding_update_settings:
            kind = _UpdateSweepKind.ARMS_ITSELF
        else:
            kind = _UpdateSweepKind.SWEPT
        with self._cache_lock:
            self._last_kind_by_agent[aid_str] = kind
            self._unanswered_retries_left_by_agent.pop(aid_str, None)
        if kind is _UpdateSweepKind.TOO_NEW:
            return kind
        try:
            self.store.facts_cache.record_holding_update_settings(
                agent_id, is_holding=kind is _UpdateSweepKind.ARMS_ITSELF
            )
        except WorkspaceFactsCacheError as e:
            # The kind stands for this launch; only the next one starts without it.
            logger.warning("Could not keep whether {} holds its own update settings: {}", agent_id, e)
        return kind

    def _detect_one(
        self, agent_id: AgentId, host_state: HostState | None, supported_version: str, channel: ReleaseChannel
    ) -> None:
        kind = self._sweep_kind(agent_id, host_state)
        if kind in (_UpdateSweepKind.ARMS_ITSELF, _UpdateSweepKind.TOO_NEW):
            self._detect_front_end_read(agent_id, host_state, supported_version, channel, kind)
            return
        self.store.take_back_from_front_end(agent_id)
        # CLEANUP: drop the arming at the end of this method, with ``read_auto_update_policy``,
        # ``arm_for_auto_update`` and ``should_auto_arm``, once SECURITY_FLOOR_VERSION reaches the first template
        # release whose workspaces hold their own update settings. Drop the rest of the method and
        # ``read_update_facts`` once OLDEST_IN_PLACE_UPDATABLE_VERSION reaches that release: a workspace comes
        # to hold its own settings only by being updated, and until then this read is what gives one on an
        # older template its row.
        is_asked = kind is _UpdateSweepKind.SWEPT
        label_version = self.backend_resolver.get_agent_label(agent_id, ORIGINAL_MINDS_VERSION_LABEL)
        below_floor_label_version = label_version if is_below_in_place_update_floor(label_version) else None
        version = (self._read_git_version(agent_id, host_state) if is_asked else None) or below_floor_label_version
        # The version read asks the status afresh when its cached read cannot answer, which is where a workspace
        # updated since the kept status is found out: one that has come to arm itself, or become too new, is
        # not swept in this pass either.
        kind_by_the_fresh_status = self._sweep_kind(agent_id, host_state) if is_asked else kind
        if kind_by_the_fresh_status in (_UpdateSweepKind.ARMS_ITSELF, _UpdateSweepKind.TOO_NEW):
            self._detect_front_end_read(agent_id, host_state, supported_version, channel, kind_by_the_fresh_status)
            return
        # The run record and the schedule file ride the sweep: they are how a
        # scheduled or undispatched run, or a verdict written while the app was
        # closed, reaches the row. An unreadable host cannot answer ``--no-start``,
        # and a stopped one has no cron to run a schedule.
        is_host_readable = is_workspace_readable(host_state)
        # A row that says it needs a sign-in asks whether one has landed since, so it can stop saying so.
        facts = (
            self.read_update_facts(agent_id, self.store.get(agent_id).needs_sign_in)
            if is_host_readable and is_asked
            else None
        )
        # Read before the recreation record: once a finished pass is recorded, that record is the one it left.
        is_machine_read = self.is_machine_read_for(agent_id)
        is_machine_recreation_required = self.is_machine_recreation_required_for(agent_id)
        self.store.record_detection(
            agent_id,
            detection=derive_update_detection(
                version,
                supported_version or None,
                channel=channel,
                is_machine_recreation_required=is_machine_recreation_required,
            ),
            current_version=version or "",
            supported_version=supported_version,
            is_readable=facts is not None,
            is_machine_recreation_required=is_machine_recreation_required,
        )
        # For some machines the kernel probe is a command inside the workspace.
        if is_asked:
            self._detect_kernel(agent_id, host_state)
        if not is_host_readable:
            self.store.record_schedule(agent_id, schedule=None, last_dispatch=None, is_signed_in=None)
            return
        if facts is None:
            return
        if facts.run_status is not None:
            self.store.observe_run_record(agent_id, facts.run_status)
            # None: not looked up (the last dispatch names the run's chat), or the chats could not be listed.
            if facts.run_chat_id is not None:
                self.store.observe_run_record_chat(agent_id, facts.run_status, facts.run_chat_id)
        self.store.record_schedule(
            agent_id, schedule=facts.schedule, last_dispatch=facts.last_dispatch, is_signed_in=facts.is_signed_in
        )
        state = self.store.get(agent_id)
        if not should_auto_arm(state, self.read_auto_update_policy(agent_id), supported_version, facts.last_dispatch):
            return
        if is_machine_read:
            logger.info("Arming the update of {} under auto-update", agent_id)
            self.arm_for_auto_update(agent_id)
        else:
            logger.debug("Holding the auto-update arm of {} until this computer has read its machine", agent_id)

    def _detect_front_end_read(
        self,
        agent_id: AgentId,
        host_state: HostState | None,
        supported_version: str,
        channel: ReleaseChannel,
        kind: _UpdateSweepKind,
    ) -> None:
        """One pass over a workspace whose update state the front end reads through the workspace's routes.

        Nothing is armed, refreshed or queued. The version the status names is kept, since the kernel fix is
        offered by it, and the run record of a workspace that arms itself is read, since the apply window
        holds recovery back while an update applies. A workspace too new for this build is asked for its status
        and nothing else: its kernel is not probed either, which for some machines is a command inside it.
        """
        is_arming_itself = kind is _UpdateSweepKind.ARMS_ITSELF
        self.store.leave_to_front_end(agent_id, is_run_kept=is_arming_itself)
        version = self._cached_or_fresh(
            self._cached_read_by_agent, agent_id, host_state, lambda: self._read_status_version(agent_id)
        )
        is_machine_recreation_required = self.is_machine_recreation_required_for(agent_id)
        self.store.record_detection(
            agent_id,
            detection=derive_update_detection(
                version,
                supported_version or None,
                channel=channel,
                is_machine_recreation_required=is_machine_recreation_required,
            ),
            current_version=version or "",
            supported_version=supported_version,
            is_readable=False,
            is_machine_recreation_required=is_machine_recreation_required,
        )
        if not is_arming_itself:
            return
        is_host_readable = is_workspace_readable(host_state)
        if is_host_readable and is_workspace_too_new(self.workspace_routes, agent_id):
            return
        self._detect_kernel(agent_id, host_state)
        if not is_host_readable:
            return
        call = call_workspace_route(
            self.workspace_routes, agent_id, READ_UPDATE, None, _RUN_RECORD_READ_TIMEOUT_SECONDS
        )
        record = call.answer.run_record if call.answer is not None else None
        run_status = parse_update_run_record(record) if record is not None else None
        if run_status is not None:
            self.store.observe_run_record(agent_id, run_status)

    def _read_status_version(self, agent_id: AgentId) -> str | None:
        """The version the workspace's status names, asked afresh; None when it names none or did not answer."""
        if self.workspace_routes is None:
            return None
        status = self.workspace_routes.read_status(agent_id, is_fresh=True)
        return status.status.template_ref or None if status.status is not None else None

    def _detect_kernel(self, agent_id: AgentId, host_state: HostState | None) -> None:
        """Read the machine's kernel the way the version is read, for the machines the app holds root on."""
        transport = self.kernel_transport_for(agent_id)
        probe = (
            self._cached_or_fresh(
                self._cached_kernel_by_agent, agent_id, host_state, lambda: self.read_kernel_probe(agent_id, transport)
            )
            if transport is not None
            else None
        )
        self.store.record_kernel_probe(agent_id, transport=transport, probe=probe)

    def _read_git_version(self, agent_id: AgentId, host_state: HostState | None) -> str | None:
        """The workspace's own ``minds-v*`` tag, from the cache or a fresh exec.

        ``read_workspace_git_version`` would answer too, but runs a further exec for
        the upgrade-merge history that detection has no use for.
        """
        return self._cached_or_fresh(
            self._cached_read_by_agent,
            agent_id,
            host_state,
            lambda: self._read_current_version(agent_id),
        )

    def _read_current_version(self, agent_id: AgentId) -> str | None:
        """The version the workspace's status route names, else the one its git reports.

        The status is asked afresh: one kept from before an update would name the version it left.
        The git read stays for a workspace that serves no status, and for one whose status names
        no version. A workspace that status says is too new for this build is asked nothing more.
        """
        if self.workspace_routes is not None:
            status = self.workspace_routes.read_status(agent_id, is_fresh=True)
            if status.reach is WorkspaceRouteReach.NOT_REACHED or self.workspace_routes.is_status_too_new(
                agent_id, status
            ):
                return None
            if status.status is not None and status.status.template_ref:
                return status.status.template_ref
        return read_workspace_current_version(
            agent_address=build_agent_address(agent_id, self.backend_resolver), mngr_caller=self.mngr_caller
        )

    def _cached_or_fresh(
        self,
        cache: dict[str, _CachedRead[ReadT]],
        agent_id: AgentId,
        host_state: HostState | None,
        read: Callable[[], ReadT | None],
    ) -> ReadT | None:
        """One machine fact from its cache, or from ``read`` when the cache cannot answer for it.

        A read this session holds for as long as the machine is known: the fact
        moves only when something the app sees happens inside the machine (an
        update lands, the machine restarts), which invalidates the cache, so
        neither a stretch of unreadability (a stop, a start the app itself
        announced, a discovery gap) nor a read that failed (an exec timeout under
        slow discovery) is evidence that the last read is wrong.

        A machine that was unreadable is re-read as soon as it is readable again,
        whatever the cache's age. Only a successful read is cached: an empty read
        may be transient, and caching it would pin a machine that just came up at
        "unknown" for a whole interval.
        """
        aid_str = str(agent_id)
        with self._cache_lock:
            cached = cache.get(aid_str)
            if not is_workspace_readable(host_state):
                if cached is not None:
                    cache[aid_str] = cached.model_copy_update(to_update(cached.field_ref().is_reread_due, True))
                return cached.value if cached is not None else None
            is_fresh = cached is not None and time.monotonic() - cached.read_at_monotonic < self.interval_seconds
            if cached is not None and is_fresh and not cached.is_reread_due:
                return cached.value
        value = read()
        if value is None:
            return cached.value if cached is not None else None
        with self._cache_lock:
            cache[aid_str] = _CachedRead[ReadT](value=value, read_at_monotonic=time.monotonic())
        return value

    def _is_stopping(self) -> bool:
        return self._stop_event.is_set() or self.concurrency_group.is_shutting_down()

    def _wait_for_next_pass(self, sweep_due_at_monotonic: float) -> bool:
        """Sleep until a pass is due or we are stopping, and answer whether the pass now due is a whole sweep.

        A whole sweep is due at ``sweep_due_at_monotonic`` or when one is requested. Before then, the workspaces
        whose status has never answered are due an ask of their own. Sliced because a quit sets the group's
        event, not the private wake event.
        """
        retry_due_at_monotonic = (
            time.monotonic() + self.unanswered_retry_seconds if self._is_unanswered_retry_owed() else float("inf")
        )
        while not self._is_stopping():
            now = time.monotonic()
            if now >= sweep_due_at_monotonic:
                return True
            if now >= retry_due_at_monotonic:
                return False
            remaining = min(sweep_due_at_monotonic, retry_due_at_monotonic) - now
            if self._wake_event.wait(timeout=min(_SHUTDOWN_CHECK_INTERVAL_SECONDS, remaining)):
                self._wake_event.clear()
                return True
        return True

    def _run_loop(self) -> None:
        is_sweep_due = True
        sweep_due_at_monotonic = time.monotonic()
        while not self._is_stopping():
            try:
                if is_sweep_due:
                    self.run_pass()
                else:
                    self.run_unanswered_pass()
            # ``except*``: a sweep's reads run as a group, which reports their
            # failures as a ConcurrencyExceptionGroup; this tolerates the same
            # set inside one as it does bare, and re-raises anything else.
            except* (MindError, MngrError, OSError, RuntimeError, ValueError) as e:
                # One unreadable workspace must not freeze the badges; anything
                # outside this set is a bug and kills the strand.
                logger.warning("A workspace-update detection sweep failed; retrying at the next wake: {}", e)
            if is_sweep_due:
                sweep_due_at_monotonic = time.monotonic() + self.interval_seconds
            is_sweep_due = self._wait_for_next_pass(sweep_due_at_monotonic)
        logger.debug("Exited the workspace-update detection loop")
