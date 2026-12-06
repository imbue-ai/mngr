from pathlib import Path

import pytest

from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.backup_failure_watch import BackupHealth
from imbue.minds.desktop_client.backup_run_notice import BACKUP_RUN_NOTICE_AFTER_SECONDS
from imbue.minds.desktop_client.backup_run_notice import BACKUP_RUN_NOTICE_BODY
from imbue.minds.desktop_client.backup_run_notice import BACKUP_RUN_NOTICE_TITLE
from imbue.minds.desktop_client.backup_run_notice import BACKUP_RUN_OUT_OF_STORAGE_NOTICE_BODY
from imbue.minds.desktop_client.backup_run_notice import BACKUP_RUN_OUT_OF_STORAGE_NOTICE_TITLE
from imbue.minds.desktop_client.backup_run_notice import BackupRunFailureNotifier
from imbue.minds.desktop_client.backup_run_notice import backup_run_health
from imbue.minds.desktop_client.testing import RecordingNotificationDispatcher
from imbue.minds.desktop_client.testing import SettableSecondsClock
from imbue.minds.desktop_client.testing import make_notification_feed_for_test
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupRunState
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupRuns
from imbue.mngr.primitives import AgentId

_FAILING = WorkspaceBackupRuns(state=WorkspaceBackupRunState.FAILING)
_OUT_OF_STORAGE = WorkspaceBackupRuns(state=WorkspaceBackupRunState.OUT_OF_STORAGE)
_STALE = WorkspaceBackupRuns(state=WorkspaceBackupRunState.STALE)
_RUNNING = WorkspaceBackupRuns(state=WorkspaceBackupRunState.RUNNING)
_NONE_YET = WorkspaceBackupRuns(state=WorkspaceBackupRunState.NONE_YET)
_UP_TO_DATE = WorkspaceBackupRuns(state=WorkspaceBackupRunState.UP_TO_DATE)
_MINUTE = 60.0
_START = 1_000_000.0


def _notifier(
    tmp_path: Path, clock: SettableSecondsClock, dispatcher: RecordingNotificationDispatcher
) -> BackupRunFailureNotifier:
    """A notifier over ``tmp_path``'s records, as the app builds one each time it starts."""
    return BackupRunFailureNotifier(
        records_dir=tmp_path / "backup_run_watch",
        notification_feed=make_notification_feed_for_test(dispatcher=dispatcher, is_main_window_focused=False),
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={}),
        get_now_seconds=clock,
    )


def _read_every_minute(
    notifier: BackupRunFailureNotifier,
    clock: SettableSecondsClock,
    agent_id: AgentId,
    reads: list[WorkspaceBackupRuns | None],
) -> None:
    """Hand the notifier one read a minute, as the record sync's mirror does."""
    for runs in reads:
        notifier.note_run_read(agent_id, runs)
        clock.now += _MINUTE


@pytest.mark.parametrize(
    ("runs", "expected_health"),
    [
        (_UP_TO_DATE, BackupHealth.HEALTHY),
        (_FAILING, BackupHealth.FAILING),
        (_OUT_OF_STORAGE, BackupHealth.FAILING),
        (_STALE, BackupHealth.FAILING),
        (_RUNNING, BackupHealth.UNDECIDED),
        (_NONE_YET, BackupHealth.UNDECIDED),
        (None, BackupHealth.OFF),
    ],
)
def test_each_run_state_is_read_as_failing_healthy_undecided_or_off(
    runs: WorkspaceBackupRuns | None, expected_health: BackupHealth
) -> None:
    assert backup_run_health(runs) is expected_health


@pytest.mark.parametrize(
    "reads_in_the_hour",
    [
        pytest.param([_FAILING] * 60, id="failing"),
        pytest.param([_STALE] * 60, id="stale"),
        pytest.param([_FAILING, _RUNNING, _FAILING, _NONE_YET, _STALE] * 12, id="tried-again-between"),
    ],
)
def test_one_entry_is_raised_once_backups_have_failed_for_an_hour_and_it_opens_the_backup_page(
    tmp_path: Path, reads_in_the_hour: list[WorkspaceBackupRuns | None]
) -> None:
    clock = SettableSecondsClock(now=_START)
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    notifier = _notifier(tmp_path, clock, dispatcher)
    agent_id = AgentId()

    _read_every_minute(notifier, clock, agent_id, reads_in_the_hour)

    # Fifty-nine minutes after the first failing read: nothing yet.
    assert dispatcher.dispatched == []

    _read_every_minute(notifier, clock, agent_id, [_FAILING, _STALE, _FAILING])

    assert [(request.subtitle, request.body, request.url) for request in dispatcher.dispatched] == [
        (BACKUP_RUN_NOTICE_TITLE, BACKUP_RUN_NOTICE_BODY, f"/workspace/{agent_id}/backups")
    ]


def test_the_entry_of_backups_that_are_out_of_storage_says_so(tmp_path: Path) -> None:
    clock = SettableSecondsClock(now=_START)
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    notifier = _notifier(tmp_path, clock, dispatcher)
    agent_id = AgentId()

    # It is the read that raises the entry that words it, whatever the earlier ones said.
    _read_every_minute(notifier, clock, agent_id, [_FAILING] * 60 + [_OUT_OF_STORAGE])

    assert [(request.subtitle, request.body) for request in dispatcher.dispatched] == [
        (BACKUP_RUN_OUT_OF_STORAGE_NOTICE_TITLE, BACKUP_RUN_OUT_OF_STORAGE_NOTICE_BODY)
    ]


@pytest.mark.parametrize("ending_read", [_UP_TO_DATE, None])
def test_a_backup_that_succeeds_or_a_workspace_that_says_nothing_of_its_runs_ends_the_count(
    tmp_path: Path, ending_read: WorkspaceBackupRuns | None
) -> None:
    clock = SettableSecondsClock(now=_START)
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    notifier = _notifier(tmp_path, clock, dispatcher)
    agent_id = AgentId()

    _read_every_minute(notifier, clock, agent_id, [_FAILING] * 40 + [ending_read] + [_FAILING] * 40)

    # Eighty minutes of failing reads, and no hour of them in a row.
    assert dispatcher.dispatched == []
    assert clock.now - _START > BACKUP_RUN_NOTICE_AFTER_SECONDS


def test_no_second_entry_is_raised_until_a_backup_has_succeeded(tmp_path: Path) -> None:
    clock = SettableSecondsClock(now=_START)
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    notifier = _notifier(tmp_path, clock, dispatcher)
    agent_id = AgentId()

    _read_every_minute(notifier, clock, agent_id, [_FAILING] * 61)
    assert len(dispatcher.dispatched) == 1

    # It goes on failing for hours, and backups are turned off and on again without one succeeding.
    _read_every_minute(notifier, clock, agent_id, [_FAILING] * 120 + [None] + [_OUT_OF_STORAGE] * 120)
    assert len(dispatcher.dispatched) == 1

    # Once one has succeeded, a new hour of failing is told again.
    _read_every_minute(notifier, clock, agent_id, [_UP_TO_DATE] + [_FAILING] * 61)
    assert len(dispatcher.dispatched) == 2


def test_restarting_the_app_neither_repeats_an_entry_nor_starts_the_hour_afresh(tmp_path: Path) -> None:
    clock = SettableSecondsClock(now=_START)
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    agent_id = AgentId()

    _read_every_minute(_notifier(tmp_path, clock, dispatcher), clock, agent_id, [_FAILING] * 40)
    assert dispatcher.dispatched == []

    _read_every_minute(_notifier(tmp_path, clock, dispatcher), clock, agent_id, [_FAILING] * 21)
    assert len(dispatcher.dispatched) == 1

    _read_every_minute(_notifier(tmp_path, clock, dispatcher), clock, agent_id, [_FAILING] * 120)
    assert len(dispatcher.dispatched) == 1
