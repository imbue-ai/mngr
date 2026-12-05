"""Unit tests for the in-workspace timezone program, against a staged workspace and /etc."""

import os
import stat
from pathlib import Path

import pytest

from imbue.minds.desktop_client.testing import StagedTimezonePaths
from imbue.minds.desktop_client.testing import stage_timezone_paths
from imbue.minds.workspace_programs.workspace_timezone import TimezoneSetOutcome
from imbue.minds.workspace_programs.workspace_timezone import USER_TIMEZONE_SOURCE_CHOSEN_BY_USER
from imbue.minds.workspace_programs.workspace_timezone import ZONEINFO_DIR
from imbue.minds.workspace_programs.workspace_timezone import parse_timezone_set_outcome
from imbue.minds.workspace_programs.workspace_timezone import read_workspace_timezone_facts
from imbue.minds.workspace_programs.workspace_timezone import set_workspace_timezone


def _set(paths: StagedTimezonePaths, zone_name: str, is_chosen_by_user: bool) -> tuple[TimezoneSetOutcome, str]:
    return set_workspace_timezone(
        zone_name,
        is_chosen_by_user,
        user_timezone_path=str(paths.user_timezone),
        user_timezone_source_path=str(paths.user_timezone_source),
        localtime_path=str(paths.localtime),
        timezone_name_path=str(paths.timezone_name),
        zoneinfo_dir=ZONEINFO_DIR,
    )


def _facts(paths: StagedTimezonePaths) -> dict[str, object]:
    return read_workspace_timezone_facts(
        str(paths.user_timezone), str(paths.user_timezone_source), str(paths.timezone_name)
    )


def test_a_workspace_with_no_timezone_files_reads_as_inherited_and_unknown(
    staged_timezone_paths: StagedTimezonePaths,
) -> None:
    assert _facts(staged_timezone_paths) == {"timezone": "", "is_chosen_by_user": False, "container_timezone": ""}


def test_a_zone_the_user_chose_is_applied_to_the_container_and_recorded_as_theirs(
    staged_timezone_paths: StagedTimezonePaths,
) -> None:
    assert _set(staged_timezone_paths, "Europe/Paris", is_chosen_by_user=True) == (TimezoneSetOutcome.APPLIED, "")

    assert os.readlink(staged_timezone_paths.localtime) == f"{ZONEINFO_DIR}/Europe/Paris"
    assert staged_timezone_paths.timezone_name.read_text() == "Europe/Paris\n"
    assert staged_timezone_paths.user_timezone.read_text() == "Europe/Paris\n"
    assert staged_timezone_paths.user_timezone_source.read_text() == f"{USER_TIMEZONE_SOURCE_CHOSEN_BY_USER}\n"
    for written in (
        staged_timezone_paths.timezone_name,
        staged_timezone_paths.user_timezone,
        staged_timezone_paths.user_timezone_source,
    ):
        assert stat.S_IMODE(written.stat().st_mode) == 0o644, written
    assert _facts(staged_timezone_paths) == {
        "timezone": "Europe/Paris",
        "is_chosen_by_user": True,
        "container_timezone": "Europe/Paris",
    }


def test_following_the_computer_again_drops_the_users_choice(staged_timezone_paths: StagedTimezonePaths) -> None:
    _set(staged_timezone_paths, "Europe/Paris", is_chosen_by_user=True)

    assert _set(staged_timezone_paths, "America/Chicago", is_chosen_by_user=False) == (TimezoneSetOutcome.APPLIED, "")

    assert not staged_timezone_paths.user_timezone_source.exists()
    assert _facts(staged_timezone_paths) == {
        "timezone": "America/Chicago",
        "is_chosen_by_user": False,
        "container_timezone": "America/Chicago",
    }


@pytest.mark.parametrize("zone_name", ["Mars/Olympus_Mons", "../../etc/passwd", "Europe"])
def test_a_zone_the_database_cannot_apply_changes_nothing(
    staged_timezone_paths: StagedTimezonePaths, zone_name: str
) -> None:
    outcome, error = _set(staged_timezone_paths, zone_name, is_chosen_by_user=True)

    assert outcome is TimezoneSetOutcome.UNKNOWN_ZONE
    assert zone_name in error
    assert os.readlink(staged_timezone_paths.localtime) == f"{ZONEINFO_DIR}/UTC"
    assert not staged_timezone_paths.user_timezone.exists()
    assert not staged_timezone_paths.user_timezone_source.exists()


def test_a_container_that_cannot_take_the_zone_keeps_the_files_as_they_were(
    staged_timezone_paths: StagedTimezonePaths, tmp_path: Path
) -> None:
    _set(staged_timezone_paths, "Europe/Paris", is_chosen_by_user=False)
    # The same workspace, with an /etc the link cannot be written into.
    unwritable = stage_timezone_paths(tmp_path, tmp_path / "missing_etc")

    outcome, error = _set(unwritable, "Asia/Tokyo", is_chosen_by_user=True)

    assert outcome is TimezoneSetOutcome.FAILED
    assert "Asia/Tokyo" in error
    assert staged_timezone_paths.user_timezone.read_text() == "Europe/Paris\n"
    assert not staged_timezone_paths.user_timezone_source.exists()


@pytest.mark.parametrize("blocked_name", ["localtime", "timezone"])
def test_a_swap_that_fails_leaves_no_scratch_files_behind(
    staged_timezone_paths: StagedTimezonePaths, blocked_name: str
) -> None:
    etc_dir = staged_timezone_paths.localtime.parent
    blocked = etc_dir / blocked_name
    blocked.unlink(missing_ok=True)
    # A directory at the destination makes the rename fail once the scratch exists.
    blocked.mkdir()

    outcome, _error = _set(staged_timezone_paths, "Europe/Paris", is_chosen_by_user=True)

    assert outcome is TimezoneSetOutcome.FAILED
    assert {entry.name for entry in etc_dir.iterdir()} <= {"localtime", "timezone"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("applied", TimezoneSetOutcome.APPLIED),
        ("unknown_zone", TimezoneSetOutcome.UNKNOWN_ZONE),
        ("not_requested", TimezoneSetOutcome.NOT_REQUESTED),
        ("something_newer", TimezoneSetOutcome.FAILED),
        (None, TimezoneSetOutcome.FAILED),
    ],
)
def test_an_outcome_parses_by_name_and_anything_else_reads_as_failed(
    raw: object, expected: TimezoneSetOutcome
) -> None:
    assert parse_timezone_set_outcome(raw) is expected
