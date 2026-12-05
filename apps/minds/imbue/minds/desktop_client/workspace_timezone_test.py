"""Unit tests for reading and setting a workspace's timezone from the app."""

from datetime import datetime
from datetime import timedelta
from datetime import timezone
from zoneinfo import ZoneInfo

import pytest

from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.testing import EXEC_CUT_OFF_REASON
from imbue.minds.desktop_client.testing import exec_error_stdout
from imbue.minds.desktop_client.testing import exec_result_stdout
from imbue.minds.desktop_client.testing import host_offline_exec_result
from imbue.minds.desktop_client.testing import timezone_program_answer
from imbue.minds.desktop_client.workspace_timezone import WorkspaceTimezoneError
from imbue.minds.desktop_client.workspace_timezone import WorkspaceTimezoneFacts
from imbue.minds.desktop_client.workspace_timezone import WorkspaceTimezoneUnknownZoneError
from imbue.minds.desktop_client.workspace_timezone import WorkspaceTimezoneUnreachableError
from imbue.minds.desktop_client.workspace_timezone import are_timezones_equivalent
from imbue.minds.desktop_client.workspace_timezone import build_workspace_timezone_command
from imbue.minds.desktop_client.workspace_timezone import describe_timezone
from imbue.minds.desktop_client.workspace_timezone import is_workspace_timezone_different_from_computer
from imbue.minds.desktop_client.workspace_timezone import list_timezone_choices
from imbue.minds.desktop_client.workspace_timezone import read_workspace_timezone
from imbue.minds.desktop_client.workspace_timezone import set_workspace_timezone
from imbue.minds.desktop_client.workspace_timezone import zone_to_select
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId

_NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)


def _resolver() -> StaticBackendResolver:
    return StaticBackendResolver(url_by_agent_and_service={})


def test_reading_answers_the_workspaces_facts_without_starting_it() -> None:
    caller = RecordingMngrCaller(result=timezone_program_answer(is_chosen_by_user=True))

    facts = read_workspace_timezone(AgentId.generate(), caller, _resolver())

    assert facts == WorkspaceTimezoneFacts(
        timezone_on_file="Asia/Tokyo", is_chosen_by_user=True, container_timezone="Asia/Tokyo"
    )
    (argv,) = caller.calls
    assert argv[0] == "exec"
    assert "--no-start" in argv


def test_a_workspace_that_cannot_be_reached_reads_as_unknown() -> None:
    assert (
        read_workspace_timezone(
            AgentId.generate(), RecordingMngrCaller(result=host_offline_exec_result()), _resolver()
        )
        is None
    )


def test_the_effective_zone_falls_back_to_what_the_container_reports() -> None:
    facts = WorkspaceTimezoneFacts(timezone_on_file="", is_chosen_by_user=False, container_timezone="Etc/UTC")

    assert facts.effective_timezone == "Etc/UTC"


def test_the_set_command_names_the_zone_and_marks_a_users_choice() -> None:
    chosen = build_workspace_timezone_command("Europe/Paris", True)
    inherited = build_workspace_timezone_command("Europe/Paris", False)
    read_only = build_workspace_timezone_command(None, False)

    assert "--set Europe/Paris --chosen-by-user;" in chosen
    assert "--set Europe/Paris;" in inherited
    assert "--set" not in read_only


def test_setting_answers_the_facts_after_the_change() -> None:
    caller = RecordingMngrCaller(
        result=timezone_program_answer(timezone="Europe/Paris", is_chosen_by_user=True, set_outcome="applied")
    )

    facts = set_workspace_timezone(AgentId.generate(), "Europe/Paris", True, caller, _resolver())

    assert facts.timezone_on_file == "Europe/Paris"
    assert facts.is_chosen_by_user is True


@pytest.mark.parametrize(
    ("result", "expected_error"),
    [
        (
            timezone_program_answer(set_outcome="unknown_zone", set_error="no such zone"),
            WorkspaceTimezoneUnknownZoneError,
        ),
        (timezone_program_answer(set_outcome="failed", set_error="read-only /etc"), WorkspaceTimezoneError),
        (timezone_program_answer(set_outcome="not_requested"), WorkspaceTimezoneError),
    ],
)
def test_a_set_that_did_not_apply_raises_why(result: MngrCallResult, expected_error: type[Exception]) -> None:
    with pytest.raises(expected_error):
        set_workspace_timezone(
            AgentId.generate(), "Europe/Paris", True, RecordingMngrCaller(result=result), _resolver()
        )


@pytest.mark.parametrize(
    "result",
    [
        # The program ran and died before answering.
        MngrCallResult(
            returncode=0,
            stdout=exec_result_stdout("", "Traceback (most recent call last):\n"),
            is_mngr_output=True,
        ),
        # The connection dropped mid-command.
        MngrCallResult(returncode=1, stdout=exec_error_stdout(EXEC_CUT_OFF_REASON), is_mngr_output=True),
        # The call ran out of time, perhaps after the command ran.
        MngrCallResult(returncode=-1, is_timed_out=True),
    ],
)
def test_a_set_that_may_have_run_but_gave_no_answer_is_not_called_unreachable(
    result: MngrCallResult,
) -> None:
    with pytest.raises(WorkspaceTimezoneError) as raised:
        set_workspace_timezone(
            AgentId.generate(), "Europe/Paris", True, RecordingMngrCaller(result=result), _resolver()
        )

    assert not isinstance(raised.value, WorkspaceTimezoneUnreachableError)


def test_an_unreachable_workspace_is_explained_in_mngrs_own_words() -> None:
    with pytest.raises(WorkspaceTimezoneUnreachableError, match="is offline"):
        set_workspace_timezone(
            AgentId.generate(),
            "Europe/Paris",
            True,
            RecordingMngrCaller(result=host_offline_exec_result()),
            _resolver(),
        )


@pytest.mark.parametrize(
    ("first", "second", "is_equivalent"),
    [
        ("Asia/Tokyo", "Asia/Tokyo", True),
        # Two names for one place.
        ("Asia/Kolkata", "Asia/Calcutta", True),
        # Two places with the same rules.
        ("America/Tijuana", "America/Los_Angeles", True),
        ("America/New_York", "America/Los_Angeles", False),
        # The same offset in winter, but not once London moves to summer time.
        ("Europe/London", "Africa/Abidjan", False),
        # The same offsets all year, but summer time starts two days apart in March.
        ("Asia/Jerusalem", "Europe/Athens", False),
        ("Not/AZone", "Asia/Tokyo", False),
    ],
)
def test_zones_are_equivalent_only_when_their_clocks_agree_all_year(
    first: str, second: str, is_equivalent: bool
) -> None:
    # Winter, when London's clock reads the same as Abidjan's.
    winter = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)

    assert are_timezones_equivalent(first, second, winter) is is_equivalent


def test_an_unknown_zone_on_either_side_is_never_a_difference() -> None:
    assert is_workspace_timezone_different_from_computer("", "Asia/Tokyo", _NOW) is False
    assert is_workspace_timezone_different_from_computer("Asia/Tokyo", "", _NOW) is False
    assert is_workspace_timezone_different_from_computer("Asia/Tokyo", "Europe/Paris", _NOW) is True


def _utc_offset_now(zone_name: str) -> timedelta:
    offset = _NOW.astimezone(ZoneInfo(zone_name)).utcoffset()
    assert offset is not None
    return offset


def test_the_choices_are_one_canonical_zone_per_clock_ordered_by_offset() -> None:
    choices = list_timezone_choices((), _NOW)
    zones = [choice.zone for choice in choices]

    assert len(zones) < 50
    assert "America/Mendoza" not in zones
    for first_idx, first_zone in enumerate(zones):
        for second_zone in zones[first_idx + 1 :]:
            assert not are_timezones_equivalent(first_zone, second_zone, _NOW), (first_zone, second_zone)
    offsets = [_utc_offset_now(zone) for zone in zones]
    assert offsets == sorted(offsets)


def test_a_choice_shows_its_offset_now_and_its_name() -> None:
    choices = {choice.zone: choice.label for choice in list_timezone_choices((), _NOW)}

    assert choices["Asia/Kolkata"] == "(UTC+05:30) India"
    assert choices["Etc/UTC"] == "(UTC+00:00) UTC"


def test_a_zone_in_use_is_added_to_the_choices_only_when_no_choice_keeps_its_clock() -> None:
    zones = [choice.zone for choice in list_timezone_choices(("US/Pacific", "Pacific/Chatham", "Not/AZone", ""), _NOW)]

    assert "US/Pacific" not in zones
    assert "Pacific/Chatham" in zones
    assert "Not/AZone" not in zones


def test_another_name_for_a_listed_clock_is_named_and_selected_as_that_choice() -> None:
    assert describe_timezone("America/Tijuana", _NOW) == "Pacific Time — Los Angeles, Seattle"
    assert zone_to_select("America/Tijuana", _NOW) == "America/Los_Angeles"
    assert describe_timezone("Pacific/Chatham", _NOW) == "Pacific/Chatham"
    assert zone_to_select("Pacific/Chatham", _NOW) == "Pacific/Chatham"
    assert describe_timezone("", _NOW) == ""
    assert zone_to_select("", _NOW) == ""
