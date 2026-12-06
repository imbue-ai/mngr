from pathlib import Path

import pytest

from imbue.minds.desktop_client.backup_failure_watch import BackupFailureWatch
from imbue.minds.desktop_client.backup_failure_watch import BackupHealth
from imbue.minds.desktop_client.backup_failure_watch import forget_backup_failure_watch
from imbue.minds.desktop_client.backup_failure_watch import note_backup_health_read
from imbue.minds.desktop_client.backup_failure_watch import watch_after_health_read
from imbue.mngr.primitives import AgentId

_START = 1_000_000.0
_WAIT = 600.0


def test_the_first_failing_read_starts_the_count_and_raises_nothing() -> None:
    watch, is_raised = watch_after_health_read(BackupFailureWatch(), BackupHealth.FAILING, _START, _WAIT)

    assert (watch, is_raised) == (BackupFailureWatch(failing_since=_START, is_notice_raised=False), False)


def test_a_failing_read_raises_the_entry_once_the_wait_has_passed_and_only_once() -> None:
    counting = BackupFailureWatch(failing_since=_START)

    just_short, is_raised_early = watch_after_health_read(counting, BackupHealth.FAILING, _START + _WAIT - 1, _WAIT)
    raised, is_raised = watch_after_health_read(just_short, BackupHealth.FAILING, _START + _WAIT, _WAIT)
    still_raised, is_raised_again = watch_after_health_read(raised, BackupHealth.FAILING, _START + 2 * _WAIT, _WAIT)

    assert (is_raised_early, is_raised, is_raised_again) == (False, True, False)
    assert raised == still_raised == BackupFailureWatch(failing_since=_START, is_notice_raised=True)


@pytest.mark.parametrize("is_notice_raised", [False, True])
def test_an_undecided_read_changes_nothing(is_notice_raised: bool) -> None:
    counting = BackupFailureWatch(failing_since=_START, is_notice_raised=is_notice_raised)

    assert watch_after_health_read(counting, BackupHealth.UNDECIDED, _START + 2 * _WAIT, _WAIT) == (counting, False)


def test_a_healthy_read_forgets_everything_and_an_off_read_keeps_that_the_entry_was_raised() -> None:
    raised = BackupFailureWatch(failing_since=_START, is_notice_raised=True)

    after_healthy, _ = watch_after_health_read(raised, BackupHealth.HEALTHY, _START + _WAIT, _WAIT)
    after_off, _ = watch_after_health_read(raised, BackupHealth.OFF, _START + _WAIT, _WAIT)

    assert after_healthy == BackupFailureWatch()
    assert after_off == BackupFailureWatch(failing_since=None, is_notice_raised=True)


def test_what_is_kept_of_a_workspace_is_one_file_that_goes_when_nothing_is_left_to_keep(tmp_path: Path) -> None:
    agent_id = AgentId()
    record_path = tmp_path / f"{agent_id}.json"

    is_raised_first = note_backup_health_read(tmp_path, agent_id, BackupHealth.FAILING, _START, _WAIT)
    assert record_path.exists()
    is_raised_later = note_backup_health_read(tmp_path, agent_id, BackupHealth.FAILING, _START + _WAIT, _WAIT)
    note_backup_health_read(tmp_path, agent_id, BackupHealth.HEALTHY, _START + _WAIT + 1, _WAIT)

    assert (is_raised_first, is_raised_later) == (False, True)
    assert not record_path.exists()


def test_a_record_that_cannot_be_read_starts_the_count_afresh(tmp_path: Path) -> None:
    agent_id = AgentId()
    (tmp_path / f"{agent_id}.json").write_text("not a record")

    is_raised = note_backup_health_read(tmp_path, agent_id, BackupHealth.FAILING, _START + 10 * _WAIT, _WAIT)

    assert not is_raised
    assert BackupFailureWatch.model_validate_json((tmp_path / f"{agent_id}.json").read_text()) == BackupFailureWatch(
        failing_since=_START + 10 * _WAIT
    )


def test_forgetting_a_workspace_drops_its_record_and_is_nothing_for_one_with_none(tmp_path: Path) -> None:
    records_dir = tmp_path / "records"
    kept_id = AgentId()
    note_backup_health_read(records_dir, kept_id, BackupHealth.FAILING, _START, _WAIT)
    assert [path.stem for path in records_dir.iterdir()] == [str(kept_id)]

    forget_backup_failure_watch(records_dir, kept_id)
    forget_backup_failure_watch(records_dir, AgentId())

    assert list(records_dir.iterdir()) == []
