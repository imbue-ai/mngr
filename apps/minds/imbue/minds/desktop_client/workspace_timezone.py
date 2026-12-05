"""Read and change a workspace's timezone from Imbue Studio, over ``mngr exec``.

The zone lives in the workspace (``workspace_programs/workspace_timezone.py`` owns the files and
describes when the app offers a switch), so every computer and the web chrome see one setting.

Unlike the facts in ``WorkspaceFactsCache``, the zone is read live and set only on a running
workspace: a set must reach the running container's clock, and a queued "follow this computer"
could not say which computer's zone it meant by the time it flushed.
"""

from collections.abc import Iterable
from datetime import datetime
from datetime import timedelta
from typing import Final
from typing import assert_never
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfoNotFoundError

from loguru import logger
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.in_workspace_mngr import exec_log_detail
from imbue.minds.desktop_client.in_workspace_mngr import exec_verdict_detail
from imbue.minds.desktop_client.in_workspace_mngr import inner_stdout_from_exec_result
from imbue.minds.desktop_client.in_workspace_mngr import is_exec_cut_off_on_reached_host
from imbue.minds.desktop_client.in_workspace_mngr import jsonl_events
from imbue.minds.desktop_client.workspace_program_command import build_workspace_program_command
from imbue.minds.desktop_client.workspace_program_command import extract_marker_json
from imbue.minds.errors import MindError
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.workspace_programs import workspace_timezone
from imbue.minds.workspace_programs.workspace_timezone import CHOSEN_BY_USER_FLAG
from imbue.minds.workspace_programs.workspace_timezone import SET_FLAG
from imbue.minds.workspace_programs.workspace_timezone import TIMEZONE_RESULT_MARKER
from imbue.minds.workspace_programs.workspace_timezone import TimezoneSetOutcome
from imbue.minds.workspace_programs.workspace_timezone import parse_timezone_set_outcome
from imbue.mngr.primitives import AgentId

_TIMEZONE_EXEC_TIMEOUT_SECONDS: Final[float] = 60.0

# The instants two zones are compared at: now, and daily for a year. Monthly samples would miss
# zones that share offsets but change them a few days apart (Asia/Jerusalem and Europe/Athens).
_EQUIVALENCE_SAMPLE_COUNT: Final[int] = 367
_EQUIVALENCE_SAMPLE_SPACING: Final[timedelta] = timedelta(days=1)

# The zones the settings page offers: one per clock a person is likely to live on, named the way
# people say it. Each is a canonical tz name, which every zoneinfo database ships (Debian moves
# the old aliases, like ``America/Mendoza``, out to ``tzdata-legacy``). No two keep the same clock.
_CURATED_TIMEZONES: Final[tuple[tuple[str, str], ...]] = (
    ("Pacific/Honolulu", "Hawaii"),
    ("America/Anchorage", "Alaska"),
    ("America/Los_Angeles", "Pacific Time — Los Angeles, Seattle"),
    ("America/Phoenix", "Arizona"),
    ("America/Denver", "Mountain Time — Denver, Calgary"),
    ("America/Chicago", "Central Time — Chicago, Winnipeg"),
    ("America/Mexico_City", "Mexico City"),
    ("America/New_York", "Eastern Time — New York, Toronto"),
    ("America/Bogota", "Bogotá, Lima"),
    ("America/Halifax", "Atlantic Time — Halifax"),
    ("America/Santiago", "Santiago"),
    ("America/St_Johns", "Newfoundland"),
    ("America/Sao_Paulo", "São Paulo, Buenos Aires"),
    ("Etc/UTC", "UTC"),
    ("Europe/London", "London, Dublin, Lisbon"),
    ("Africa/Lagos", "West Africa — Lagos"),
    ("Europe/Paris", "Central European Time — Paris, Berlin, Madrid"),
    ("Africa/Johannesburg", "Johannesburg"),
    ("Africa/Cairo", "Cairo"),
    ("Europe/Athens", "Eastern European Time — Athens, Kyiv"),
    ("Asia/Jerusalem", "Jerusalem"),
    ("Europe/Moscow", "Moscow, Istanbul, Riyadh, Nairobi"),
    ("Asia/Tehran", "Tehran"),
    ("Asia/Dubai", "Dubai"),
    ("Asia/Kabul", "Kabul"),
    ("Asia/Karachi", "Karachi, Tashkent"),
    ("Asia/Kolkata", "India"),
    ("Asia/Kathmandu", "Kathmandu"),
    ("Asia/Dhaka", "Dhaka"),
    ("Asia/Yangon", "Yangon"),
    ("Asia/Bangkok", "Bangkok, Jakarta, Hanoi"),
    ("Asia/Shanghai", "China, Singapore, Perth"),
    ("Asia/Tokyo", "Tokyo, Seoul"),
    ("Australia/Darwin", "Darwin"),
    ("Australia/Adelaide", "Adelaide"),
    ("Australia/Brisbane", "Brisbane"),
    ("Australia/Sydney", "Sydney, Melbourne"),
    ("Pacific/Auckland", "Auckland"),
)


class WorkspaceTimezoneError(MindError):
    """Raised when a workspace's timezone could not be read or set."""

    ...


class WorkspaceTimezoneUnreachableError(WorkspaceTimezoneError):
    """Raised when the workspace could not be reached to set its timezone (it is stopped, or offline)."""

    ...


class WorkspaceTimezoneUnknownZoneError(WorkspaceTimezoneError, ValueError):
    """Raised when the workspace's zoneinfo database does not know the requested zone."""

    ...


class WorkspaceTimezoneFacts(FrozenModel):
    """What a workspace says about its timezone."""

    timezone_on_file: str = Field(description="The zone the workspace applies at every boot; '' when none is on file")
    is_chosen_by_user: bool = Field(description="Whether the user chose the zone, rather than it being inherited")
    container_timezone: str = Field(description="The zone the running container reports; '' when it reports none")

    @property
    def effective_timezone(self) -> str:
        """The zone the workspace runs on: the one on file, else what the container reports."""
        return self.timezone_on_file or self.container_timezone


def build_workspace_timezone_command(zone_to_set: str | None, is_chosen_by_user: bool) -> str:
    """The exec command that reads the workspace's timezone, setting ``zone_to_set`` first when given."""
    if zone_to_set is None:
        return build_workspace_program_command(workspace_timezone, ())
    flags = (SET_FLAG, zone_to_set, CHOSEN_BY_USER_FLAG) if is_chosen_by_user else (SET_FLAG, zone_to_set)
    return build_workspace_program_command(workspace_timezone, flags)


@pure
def parse_workspace_timezone_facts(payload: dict[str, object]) -> WorkspaceTimezoneFacts:
    timezone_on_file = payload.get("timezone")
    container_timezone = payload.get("container_timezone")
    return WorkspaceTimezoneFacts(
        timezone_on_file=timezone_on_file if isinstance(timezone_on_file, str) else "",
        is_chosen_by_user=payload.get("is_chosen_by_user") is True,
        container_timezone=container_timezone if isinstance(container_timezone, str) else "",
    )


def _run_workspace_timezone_program(
    agent_id: AgentId,
    command: str,
    mngr_caller: MngrCaller,
    backend_resolver: BackendResolverInterface,
) -> tuple[dict[str, object] | None, MngrCallResult]:
    """The program's answer (None when it gave none), beside the exec's result, which says why it gave none."""
    result = mngr_caller.call(
        ["exec", build_agent_address(agent_id, backend_resolver), command, "--no-start", "--format", "jsonl"],
        timeout=_TIMEZONE_EXEC_TIMEOUT_SECONDS,
    )
    return extract_marker_json(inner_stdout_from_exec_result(result.stdout), TIMEZONE_RESULT_MARKER), result


@pure
def _may_program_have_run(result: MngrCallResult) -> bool:
    """Whether the program may have run although it gave no answer: the exec reached the workspace, or ran out of time."""
    is_run_in_workspace = any(event.get("event") == "exec_result" for event in jsonl_events(result.stdout))
    return result.is_timed_out or is_run_in_workspace or is_exec_cut_off_on_reached_host(result.stdout)


def read_workspace_timezone(
    agent_id: AgentId,
    mngr_caller: MngrCaller,
    backend_resolver: BackendResolverInterface,
) -> WorkspaceTimezoneFacts | None:
    """The workspace's timezone facts, or None when the workspace could not be read (stopped, offline)."""
    payload, result = _run_workspace_timezone_program(
        agent_id, build_workspace_timezone_command(None, False), mngr_caller, backend_resolver
    )
    if payload is None:
        logger.debug("Could not read the timezone of {}: {}", agent_id, exec_log_detail(result))
        return None
    return parse_workspace_timezone_facts(payload)


def set_workspace_timezone(
    agent_id: AgentId,
    zone_name: str,
    is_chosen_by_user: bool,
    mngr_caller: MngrCaller,
    backend_resolver: BackendResolverInterface,
) -> WorkspaceTimezoneFacts:
    """Switch a running workspace to ``zone_name`` and record who chose it; answers the facts after the change.

    Raises WorkspaceTimezoneUnreachableError when the workspace cannot be reached,
    WorkspaceTimezoneUnknownZoneError when its zoneinfo database lacks the zone, and
    WorkspaceTimezoneError when the workspace could not apply it, or the program may have run
    but did not say whether it had.
    """
    payload, result = _run_workspace_timezone_program(
        agent_id, build_workspace_timezone_command(zone_name, is_chosen_by_user), mngr_caller, backend_resolver
    )
    if payload is None:
        detail = exec_verdict_detail(result) or "the workspace did not answer"
        if _may_program_have_run(result):
            logger.warning("The timezone change in {} gave no answer: {}", agent_id, exec_log_detail(result))
            raise WorkspaceTimezoneError(f"The workspace did not confirm the timezone change: {detail}")
        raise WorkspaceTimezoneUnreachableError(f"Could not reach the workspace to set its timezone: {detail}")
    set_error = str(payload.get("set_error") or "")
    outcome = parse_timezone_set_outcome(payload.get("set_outcome"))
    match outcome:
        case TimezoneSetOutcome.APPLIED:
            return parse_workspace_timezone_facts(payload)
        case TimezoneSetOutcome.UNKNOWN_ZONE:
            raise WorkspaceTimezoneUnknownZoneError(set_error or f"The workspace does not know the zone {zone_name}")
        case TimezoneSetOutcome.FAILED | TimezoneSetOutcome.NOT_REQUESTED:
            raise WorkspaceTimezoneError(set_error or "The workspace could not apply the timezone")
        case _ as unreachable:
            assert_never(unreachable)


def _zone_or_none(zone_name: str) -> ZoneInfo | None:
    if not zone_name:
        return None
    try:
        return ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        logger.trace("{!r} is not a zone this machine knows: {}", zone_name, exc)
        return None


def are_timezones_equivalent(first_zone_name: str, second_zone_name: str, now: datetime) -> bool:
    """Whether two zones keep the same clock time, now and through the coming year.

    Two names for one place (``Asia/Kolkata`` and ``Asia/Calcutta``), or two places that share
    their rules (``America/Tijuana`` and ``America/Los_Angeles``), are equivalent: switching
    between them changes nothing a clock shows. A name the database does not know is equivalent
    only to itself.
    """
    if first_zone_name == second_zone_name:
        return True
    first_zone = _zone_or_none(first_zone_name)
    second_zone = _zone_or_none(second_zone_name)
    if first_zone is None or second_zone is None:
        return False
    for sample_idx in range(_EQUIVALENCE_SAMPLE_COUNT):
        instant = now + sample_idx * _EQUIVALENCE_SAMPLE_SPACING
        if instant.astimezone(first_zone).utcoffset() != instant.astimezone(second_zone).utcoffset():
            return False
    return True


def is_workspace_timezone_different_from_computer(
    workspace_zone_name: str, computer_zone_name: str, now: datetime
) -> bool:
    """Whether the workspace's clock reads differently from this computer's; False when either zone is unknown."""
    if not workspace_zone_name or not computer_zone_name:
        return False
    return not are_timezones_equivalent(workspace_zone_name, computer_zone_name, now)


class TimezoneChoice(FrozenModel):
    """One zone the settings page offers."""

    zone: str = Field(description="The tz name the workspace is set to")
    label: str = Field(description="What the list shows: its UTC offset now, then its name")


def _curated_zone_equivalent_to(zone_name: str, now: datetime) -> str | None:
    """The curated zone that keeps the same clock as ``zone_name``, or None when none does."""
    for curated_zone, _name in _CURATED_TIMEZONES:
        if are_timezones_equivalent(zone_name, curated_zone, now):
            return curated_zone
    return None


def describe_timezone(zone_name: str, now: datetime) -> str:
    """What a person calls ``zone_name``: the name of the curated zone with its clock, else the tz name itself."""
    curated_zone = _curated_zone_equivalent_to(zone_name, now) if zone_name else None
    if curated_zone is None:
        return zone_name
    return dict(_CURATED_TIMEZONES)[curated_zone]


def zone_to_select(zone_name: str, now: datetime) -> str:
    """The choice the list shows selected for a workspace on ``zone_name``: its curated equivalent, else itself."""
    if not zone_name:
        return ""
    return _curated_zone_equivalent_to(zone_name, now) or zone_name


@pure
def _format_utc_offset(offset: timedelta) -> str:
    total_minutes = int(offset.total_seconds()) // 60
    sign = "-" if total_minutes < 0 else "+"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def list_timezone_choices(zone_names_to_include: Iterable[str], now: datetime) -> tuple[TimezoneChoice, ...]:
    """The zones the settings page offers, by UTC offset now: the curated ones, plus any named zone (when real) none of them matches."""
    names_by_zone = dict(_CURATED_TIMEZONES)
    for zone_name in zone_names_to_include:
        if _zone_or_none(zone_name) is not None and _curated_zone_equivalent_to(zone_name, now) is None:
            names_by_zone[zone_name] = zone_name
    offset_by_zone = {zone: now.astimezone(ZoneInfo(zone)).utcoffset() or timedelta() for zone in names_by_zone}
    ordered_zones = sorted(names_by_zone, key=lambda zone: (offset_by_zone[zone], names_by_zone[zone]))
    return tuple(
        TimezoneChoice(zone=zone, label=f"({_format_utc_offset(offset_by_zone[zone])}) {names_by_zone[zone]}")
        for zone in ordered_zones
    )
