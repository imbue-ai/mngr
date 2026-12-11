"""The machine-readable status contract between a workspace's update files and the app.

The enums ``ui_models`` puts on the wire live here so the wire contract does not
import the detection module (and the discovery resolver behind it). The skill
writes ``data/.state/update-apply/run.json``, which the app polls over ``mngr
exec``: the run's start facts, its in-flight facts, and one terminal verdict. A
new run's start overwrites it, so it always describes the latest run. The app's
in-workspace update program writes ``schedule.json`` and ``last-dispatch.json``
beside it and answers with an ``UpdateArmOutcome``; their parsed forms live here
too.
"""

import json
from datetime import datetime
from datetime import timezone
from enum import auto
from typing import Final

from loguru import logger
from pydantic import Field

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update


class UpdateVerdict(UpperCaseStrEnum):
    """How an update run ended. Exactly one is recorded per run."""

    UPDATED = auto()
    """The workspace is now on the target ref and healthy."""
    UPDATED_WITH_REBUILD_ITEMS = auto()
    """Applied, but something the agent could not finish needs a person."""
    ALREADY_CURRENT = auto()
    """Nothing to apply. Not a failure, unlike REFUSED: a no-op is an ordinary outcome
    for a workspace read from a stale label or with no readable version."""
    NEEDS_RECREATION = auto()
    """The target cannot be applied in place. Surfaced like any other failure: the run's own chat says why."""
    STUCK = auto()
    """A fault stopped the run and its lead could not recover from it, or the lead's chat was deleted."""
    REFUSED = auto()
    """Nothing was applied -- e.g. no target was admissible, or the apply rolled back."""
    NEEDS_DECISION = auto()
    """Nothing was applied: the update cannot keep something the user built. The worker's branch is kept,
    and the user's answer in the run's own chat is what lands it."""


# The verdicts the user has to be told went wrong: the run ended short, after its lead's best effort.
FAILURE_UPDATE_VERDICTS: Final[frozenset[UpdateVerdict]] = frozenset(
    {UpdateVerdict.STUCK, UpdateVerdict.REFUSED, UpdateVerdict.NEEDS_RECREATION}
)

# The verdicts after which the workspace serves the new build.
LANDED_UPDATE_VERDICTS: Final[frozenset[UpdateVerdict]] = frozenset(
    {UpdateVerdict.UPDATED, UpdateVerdict.UPDATED_WITH_REBUILD_ITEMS}
)


class UpdateAvailability(UpperCaseStrEnum):
    """Where a workspace's version stands against the app's ceiling, as far as both can be read."""

    UP_TO_DATE = auto()
    """A positive read on both sides, and the workspace is at the ceiling."""
    OUT_OF_DATE = auto()
    """A positive read on both sides, and the workspace is on an earlier minor release than the ceiling, or
    sorts below it at all when the app is on the alpha channel."""
    PATCH_AVAILABLE = auto()
    """A positive read on both sides, and the workspace sorts below the ceiling within its minor release, on a
    channel other than alpha: never prompted for, but may be updated or scheduled by hand."""
    SECURITY_UPDATE = auto()
    """A positive read on both sides, the workspace sorts below the security floor, and the ceiling does not:
    prompted for however small the gap, since the update carries a security fix the workspace lacks."""
    UNKNOWN = auto()
    """No comparable version on one side or the other; no update UI, no dispatch."""
    APP_BEHIND = auto()
    """The workspace is NEWER than this app's ceiling -- there is nothing to run here."""
    NEEDS_RECREATION = auto()
    """A positive read that the workspace predates the oldest release that can be updated in place:
    the user must create a new workspace and migrate into it."""


class KernelSecurityStatus(UpperCaseStrEnum):
    """Whether the kernel a workspace's machine is running carries the fix the app's floor names."""

    FIXED = auto()
    """The machine runs a kernel at or above the floor."""
    VULNERABLE = auto()
    """A positive read of a kernel below the floor."""
    UNKNOWN = auto()
    """Not read: a machine the app does not probe, one that is stopped, or a read that did not answer."""


class KernelFixActivity(UpperCaseStrEnum):
    """What the app is doing to move a machine onto the fixed kernel right now."""

    IDLE = auto()
    INSTALLING = auto()
    """Installing the kernel package inside the machine; nothing running is disturbed."""
    RESTARTING = auto()
    """The machine is going down and coming back on the new kernel; every chat's process ends."""
    VERIFYING = auto()
    """The machine is back; the app is reading which kernel it booted."""


class UpdateUnknownReason(UpperCaseStrEnum):
    """Which side of the comparison had no version, when the answer is UNKNOWN.

    A branch-pinned build reads UNKNOWN for every machine, and must not be told as the machine being unreadable.
    """

    NO_APP_VERSION = auto()
    """This build names no supported release, so nothing can be compared against it."""
    NO_CHANNEL_VERSION = auto()
    """The workspace holds its own update settings and has read no version for its release channel. Only the
    front end says so, of a workspace whose row it composes from the workspace's own routes."""
    NO_MACHINE_VERSION = auto()
    """No ``minds-v*`` version could be read for the machine itself."""
    NEWER_WORKSPACE = auto()
    """The workspace is too new for the client to read its update state; the name is ``NEWER_WORKSPACE_CODE``. Only
    the front end says so, of a workspace whose row it composes from the workspace's own routes."""


class UpdateActivity(UpperCaseStrEnum):
    """What an update run for this workspace is currently doing, as the app can tell."""

    IDLE = auto()
    """No run in flight."""
    STARTING = auto()
    """The app is still spawning the run's chat; it does not exist in the workspace yet."""
    RUNNING = auto()
    """The run's chat exists and is preparing in its own branch and worktree; the live workspace is untouched."""
    WAITING = auto()
    """The run's chat agent is alive but idle: its record says it is holding
    for the user, or the poll read it idle across consecutive polls. An agent
    whose chat is busy (a turn in flight or a background task pending) is not idle."""
    APPLYING = auto()
    """The merge-and-reveal is landing. The system-interface outage this causes is expected."""
    FINISHING = auto()
    """The apply has landed and the run's chat is finishing its checks before it records a verdict."""
    STALLED = auto()
    """A probe found no live update agent and no apply under way: the run is gone without a verdict.

    Not final: a later probe that finds the run's lead back, with no verdict recorded, reports it RUNNING again."""


# Named once so the surfaces' read and the store's run-slot claim cannot disagree about what "in flight" means.
IN_FLIGHT_ACTIVITIES: Final[frozenset[UpdateActivity]] = frozenset(
    {
        UpdateActivity.STARTING,
        UpdateActivity.RUNNING,
        UpdateActivity.WAITING,
        UpdateActivity.APPLYING,
        UpdateActivity.FINISHING,
    }
)


class UpdateSkipReason(UpperCaseStrEnum):
    """Why an update window closed without its scheduled run starting, as the workspace's dispatcher recorded it.

    Every one leaves the schedule armed for the next window.
    """

    UPDATE_IN_FLIGHT = auto()
    LEASE_HELD = auto()
    NEEDS_SIGN_IN = auto()
    DISPATCH_FAILED = auto()
    WINDOW_CLOSED = auto()


# Shown on the Updates tab; each names the condition, not the code path. Window-relative
# rather than "last night": the window is configurable to any hours.
SKIP_REASON_MESSAGES: Final[dict[UpdateSkipReason, str]] = {
    UpdateSkipReason.UPDATE_IN_FLIGHT: "An update was already running in this workspace during the last update window.",
    UpdateSkipReason.LEASE_HELD: "An agent was already updating this workspace during the last update window.",
    UpdateSkipReason.NEEDS_SIGN_IN: "No AI account was signed in to this workspace during the last update window.",
    UpdateSkipReason.DISPATCH_FAILED: "The update couldn't be started during the last update window.",
    UpdateSkipReason.WINDOW_CLOSED: "The last update window closed before the update could start.",
}


# Every route that sets an update window refuses an empty one in these words.
EMPTY_UPDATE_WINDOW_MESSAGE: Final[str] = "The update window needs a start and end that differ."


def format_update_window(window: tuple[int, int]) -> str:
    """Render an hour window the way a person reads a clock."""
    return f"{_format_hour(window[0])}-{_format_hour(window[1])}"


def _format_hour(hour: int) -> str:
    suffix = "AM" if hour < 12 else "PM"
    display_hour = hour % 12 or 12
    return f"{display_hour}:00 {suffix}"


class UpdateStartedBy(UpperCaseStrEnum):
    """How an update run was started, as the in-workspace command stamped it."""

    SCHEDULED = auto()
    """The workspace's own cron tick dispatched it inside the update window."""
    IMMEDIATE = auto()
    """The user pressed "Update now" (or "Update all")."""


class UpdateArmOutcome(UpperCaseStrEnum):
    """What one run of the in-workspace update command came to, in its own words."""

    ARMED = auto()
    """The schedule file is written; the workspace's cron tick starts the run inside the window."""
    CREATED = auto()
    """The update chat was created and is starting."""
    ALREADY_RUNNING = auto()
    """An update is already in flight there; the existing run is the answer."""
    NEEDS_SIGN_IN = auto()
    """The workspace has no signed-in AI account its chats could run on."""
    CHAT_APP_UNREACHABLE = auto()
    """The workspace's chat app did not answer, and the bare create behind it failed too."""
    CREATE_FAILED = auto()
    """The workspace's chat app answered, but did not create the chat; its words are the detail."""
    # CLEANUP: drop NO_CRON and TOO_OLD_TO_UPDATE (and the update program's checks that answer them,
    # ``_readiness_refusal`` and ``is_cron_available``) once ``OLDEST_IN_PLACE_UPDATABLE_VERSION`` is a
    # release from mid-August 2026 or later, every one of which ships both cron and the update-self skill.
    NO_CRON = auto()
    """The workspace has no cron program, so nothing inside it could start a scheduled run."""
    TOO_OLD_TO_UPDATE = auto()
    """The workspace predates the update-self skill; there is nothing to run."""


def parse_update_skip_reason(recorded_reason: str) -> UpdateSkipReason | None:
    """A recorded skip as its reason; None for none, or for one only a newer build knows."""
    if not recorded_reason:
        return None
    try:
        return UpdateSkipReason(recorded_reason)
    except ValueError:
        # Debug, not warning: this runs on every composed read of the row, not once per record.
        logger.debug("Dropping an update-schedule skip reason this build does not know: {!r}", recorded_reason)
        return None


def describe_skip_reason(recorded_reason: str) -> str:
    """The Updates tab's line for a recorded skip; '' for none, or for one only a newer build knows."""
    reason = parse_update_skip_reason(recorded_reason)
    return SKIP_REASON_MESSAGES[reason] if reason is not None else ""


class UpdateDispatchFailure(FrozenModel):
    """Why an asked-for run never went out: the app's sentence, and what the machine, mngr, or the host start said."""

    message: str = Field(description="One plain-English sentence saying what did not happen")
    detail: str = Field(
        default="",
        description="Bounded verbatim output from the machine, mngr, or the host start; '' when there was none",
    )
    code: str = Field(
        default="",
        description="Which failure this was (an UpdateDispatchOutcome or UpdateScheduleOutcome value, or DISPATCH_RAISED), "
        "for a surface that offers the remedy for one or decides whether it asks for a bug report",
    )


class UpdateRunStatus(FrozenModel):
    """One parsed ``run.json``: the latest run's start facts, its in-flight facts, and its verdict once it has one."""

    chat_agent_name: str = Field(default="", description="Name of the run's chat agent inside the workspace")
    started_at: datetime | None = Field(default=None, description="When the run began (UTC), None if unreadable")
    worker_agent_name: str = Field(
        default="",
        description="Name of the background worker the run's chat has handed its work to; '' when none is recorded",
    )
    is_holding: bool = Field(
        default=False, description="Whether the run has stopped to wait for the user; False while it is moving"
    )
    hold_detail: str = Field(default="", description="One line naming what the run is waiting on, for the Updates tab")
    apply_phase: str = Field(
        default="",
        description="The apply's last completed phase while it is landing (mirrored from the apply's own marker "
        "on every restamp); '' when no apply is under way",
    )
    apply_updated_at: datetime | None = Field(
        default=None, description="When the apply last moved (UTC); None when no apply is under way or unreadable"
    )
    applied_at: datetime | None = Field(
        default=None,
        description="When this run's apply went live (UTC); None before it lands, for a rolled-back apply, "
        "or from a workspace whose skill predates the field",
    )
    verdict: UpdateVerdict | None = Field(default=None, description="The terminal verdict, None while the run goes")
    detail: str = Field(default="", description="One-line human-readable summary, for the Updates tab")
    resulting_ref: str = Field(default="", description="Ref the workspace is on now (success verdicts)")
    in_place_compatible_ref: str = Field(
        default="",
        description="On REFUSED/NEEDS_RECREATION, the newest ref that could still be applied in place, if any",
    )
    verdict_at: datetime | None = Field(default=None, description="When the verdict landed (UTC), None until it has")
    started_by: UpdateStartedBy | None = Field(
        default=None, description="How the run was started; None when the record does not say (an older template)"
    )
    recurrence_id: str = Field(
        default="",
        description="The recurrence of the Updates chat the run is, which tells it from every other run under that "
        "name; '' when the record does not say (an older template, or an update in a chat of its own)",
    )

    @property
    def is_apply_in_progress(self) -> bool:
        """Whether the record says the apply is landing right now."""
        return bool(self.apply_phase)

    @property
    def is_landed(self) -> bool:
        """Whether the record says this run's apply went live."""
        return self.applied_at is not None


def parse_update_epoch(value: object) -> datetime | None:
    """An epoch-seconds field as an aware UTC datetime, or None if it is not one."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def parse_update_run_status(text: str) -> UpdateRunStatus | None:
    """Parse one ``run.json``'s content, or None when it is not a readable record.

    Lenient per field: an unknown verdict (a newer skill) reads as "no verdict
    yet", so the liveness read still governs the row.
    """
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as e:
        logger.warning("Dropped an unparseable update run record: {}", e)
        return None
    return parse_update_run_record(raw)


def _parse_started_by(value: object) -> UpdateStartedBy | None:
    if value is None:
        return None
    try:
        return UpdateStartedBy(str(value).upper())
    except ValueError:
        logger.debug("Reading an update run record's unknown start kind {!r} as unknown", value)
        return None


def parse_update_run_record(raw: object) -> UpdateRunStatus | None:
    """Parse one already-decoded ``run.json`` object, or None when it is not one; lenient as above."""
    if not isinstance(raw, dict):
        logger.warning("Dropped an update run record that is not an object: {!r}", str(raw)[:200])
        return None
    record: dict[str, object] = {str(key): value for key, value in raw.items()}
    verdict: UpdateVerdict | None = None
    raw_verdict = record.get("verdict")
    if raw_verdict is not None:
        try:
            verdict = UpdateVerdict(str(raw_verdict))
        except ValueError:
            logger.warning("Reading an update run record with an unknown verdict {!r} as still running", raw_verdict)
    return UpdateRunStatus(
        chat_agent_name=str(record.get("chat_agent_name") or ""),
        started_at=parse_update_epoch(record.get("started_at")),
        worker_agent_name=str(record.get("worker_agent_name") or ""),
        is_holding=bool(record.get("is_holding", False)),
        hold_detail=str(record.get("hold_detail") or ""),
        apply_phase=str(record.get("apply_phase") or ""),
        apply_updated_at=parse_update_epoch(record.get("apply_updated_at")),
        applied_at=parse_update_epoch(record.get("applied_at")),
        verdict=verdict,
        detail=str(record.get("detail") or ""),
        resulting_ref=str(record.get("resulting_ref") or ""),
        in_place_compatible_ref=str(record.get("in_place_compatible_ref") or ""),
        verdict_at=parse_update_epoch(record.get("verdict_at")),
        started_by=_parse_started_by(record.get("started_by")),
        recurrence_id=str(record.get("recurrence_id") or ""),
    )


class UpdateScheduleRecord(FrozenModel):
    """One workspace's armed schedule, parsed from the file its in-workspace update command writes there.

    The app writes the ceiling, the window and the override; the workspace's
    dispatcher writes the chat it started this window and why the last window was skipped.
    """

    armed_at: datetime | None = Field(description="When the schedule was armed (UTC), None if unreadable")
    ceiling_ref: str = Field(description="The app's release ceiling the run targets unless an override names another")
    window_start_minute_utc: int = Field(description="Minutes past UTC midnight the window opens at")
    window_length_minutes: int = Field(description="How long the window stays open, in minutes")
    override_ref: str = Field(description="The exact version the user typed, '' for the ceiling")
    is_auto_armed: bool = Field(description="Whether auto-update armed it, rather than the user")
    marked_chat_name: str = Field(description="The update chat the dispatcher started this window; '' for none")
    pending_skip_reason: str = Field(description="Why the open window's run has not started yet; '' for none")
    last_skip_reason: str = Field(description="Why the last window closed without a start; '' for none")
    last_skip_at: datetime | None = Field(description="When that window closed (UTC), None for none")

    @property
    def target_ref(self) -> str:
        """The ref the scheduled run targets: the override when the user typed one, else the ceiling."""
        return self.override_ref or self.ceiling_ref


def _parse_minute_of_day(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 24 * 60:
        return None
    return value


def parse_update_schedule_record(raw: object) -> UpdateScheduleRecord | None:
    """Parse one already-decoded schedule file, or None when it is not a usable one.

    Lenient per field, as a file a newer app wrote must stay readable; only a window with no
    readable start or length is dropped, since nothing could say when it runs.
    """
    if not isinstance(raw, dict):
        logger.warning("Dropped an update schedule file that is not an object: {!r}", str(raw)[:200])
        return None
    record: dict[str, object] = {str(key): value for key, value in raw.items()}
    start_minute = _parse_minute_of_day(record.get("window_start_minute_utc"))
    length_minutes = _parse_minute_of_day(record.get("window_length_minutes"))
    if start_minute is None or length_minutes is None:
        logger.warning("Dropped an update schedule file with no readable window: {!r}", str(raw)[:200])
        return None
    return UpdateScheduleRecord(
        armed_at=parse_update_epoch(record.get("armed_at")),
        ceiling_ref=str(record.get("ceiling") or ""),
        window_start_minute_utc=start_minute,
        window_length_minutes=length_minutes,
        override_ref=str(record.get("override_ref") or ""),
        is_auto_armed=record.get("is_auto_armed") is True,
        marked_chat_name=str(record.get("marked_chat") or ""),
        pending_skip_reason=str(record.get("pending_skip_reason") or ""),
        last_skip_reason=str(record.get("last_skip_reason") or ""),
        last_skip_at=parse_update_epoch(record.get("last_skip_at")),
    )


class UpdateLastDispatch(FrozenModel):
    """The update chat the workspace's update program last created, as it recorded it."""

    chat_agent_name: str = Field(description="The chat's agent name")
    chat_id: str = Field(description="The chat's id, for opening it; '' when the create did not say")
    started_by: UpdateStartedBy | None = Field(description="Whether a schedule or a press started it")
    target_ref: str = Field(description="The release the run aimed at; '' when the record does not say")


def parse_update_last_dispatch(raw: object) -> UpdateLastDispatch | None:
    """Parse one already-decoded ``last-dispatch.json``, or None when it is not one."""
    if not isinstance(raw, dict):
        logger.warning("Dropped an update dispatch record that is not an object: {!r}", str(raw)[:200])
        return None
    record: dict[str, object] = {str(key): value for key, value in raw.items()}
    chat_agent_name = str(record.get("chat_agent_name") or "")
    if not chat_agent_name:
        return None
    return UpdateLastDispatch(
        chat_agent_name=chat_agent_name,
        chat_id=str(record.get("chat_id") or ""),
        started_by=_parse_started_by(record.get("started_by")),
        target_ref=str(record.get("target_ref") or ""),
    )


class UpdateDetectionFacts(FrozenModel):
    """The detection-sweep half of a workspace's update state."""

    availability: UpdateAvailability = Field(default=UpdateAvailability.UNKNOWN)
    unknown_reason: UpdateUnknownReason | None = Field(default=None)
    current_version: str = Field(default="")
    supported_version: str = Field(default="")
    is_readable: bool = Field(default=False)
    is_machine_recreation_required: bool = Field(
        default=False,
        description="Whether the workspace's machine keeps the gateway it has, since it cannot be moved to the "
        "doorway, so the workspace takes the new permissions system only by being recreated",
    )


class UpdateRunFacts(FrozenModel):
    """A workspace's run as the app knows it: the run's own record, plus what only the app tracks."""

    activity: UpdateActivity = Field(default=UpdateActivity.IDLE)
    record: UpdateRunStatus = Field(
        default_factory=UpdateRunStatus,
        description="The run's own record (``run.json``), or the dispatch's claim until the poll has read one",
    )
    target_override: str = Field(default="")
    success_note_version: str = Field(default="")
    success_note_at: datetime | None = Field(default=None)
    # The note outlives the record once a newer run starts, so a dismissal must
    # name the run that earned it rather than the one on the record.
    success_note_run_started_at: datetime | None = Field(default=None)
    dispatch_failure: UpdateDispatchFailure | None = Field(
        default=None, description="Why the last run asked for never went out; None once one has, or was dismissed"
    )
    # A run record started after this is a run the failed attempt did not account for.
    dispatch_attempted_at: datetime | None = Field(default=None)
    chat_agent_id: str = Field(
        default="",
        description="The run's chat's id, for opening it: from the create, the poll's listing, or the sweep's",
    )
    is_chat_gone: bool = Field(
        default=False, description="Whether a listing found the run's chat deleted, so there is no chat left to open"
    )
    is_sign_in_refused: bool = Field(
        default=False, description="Whether the last arm or start was refused because no account is signed in"
    )

    def with_record(self, status: UpdateRunStatus) -> "UpdateRunFacts":
        """These facts with ``status`` as the run's record; a verdict ends the run and may earn the note.

        A record with no readable start keeps the one already held: ``started_at`` is what tells
        this run's record apart from the next's.
        """
        if status.started_at is None:
            status = status.model_copy_update(to_update(status.field_ref().started_at, self.record.started_at))
        if status.verdict is None:
            return self.model_copy_update(to_update(self.field_ref().record, status))
        is_note_earned = status.verdict in LANDED_UPDATE_VERDICTS
        completed_at = status.verdict_at if status.verdict_at is not None else datetime.now(timezone.utc)
        return self.model_copy_update(
            to_update(self.field_ref().activity, UpdateActivity.IDLE),
            to_update(self.field_ref().record, status),
            to_update(
                self.field_ref().success_note_version,
                status.resulting_ref if is_note_earned else self.success_note_version,
            ),
            to_update(self.field_ref().success_note_at, completed_at if is_note_earned else self.success_note_at),
            to_update(
                self.field_ref().success_note_run_started_at,
                status.started_at if is_note_earned else self.success_note_run_started_at,
            ),
        )


class UpdateScheduleFacts(FrozenModel):
    """The schedule half of a workspace's update state: its schedule file and its last dispatch, as last read."""

    record: UpdateScheduleRecord | None = Field(default=None, description="The armed schedule; None when none is")
    last_dispatch: UpdateLastDispatch | None = Field(default=None, description="The update chat last created there")
    is_signed_in: bool | None = Field(
        default=None, description="Whether an account is signed in, when the read asked; None when it did not"
    )

    @property
    def is_sign_in_skip_standing(self) -> bool:
        """Whether the dispatcher's last attempt found no account, and nothing has said one is signed in since."""
        if self.record is None or self.is_signed_in is True:
            return False
        reason = UpdateSkipReason.NEEDS_SIGN_IN.value
        return reason in (self.record.pending_skip_reason, self.record.last_skip_reason)
