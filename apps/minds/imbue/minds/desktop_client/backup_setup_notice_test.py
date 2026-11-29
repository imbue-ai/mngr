from pathlib import Path

import pytest
from pydantic import Field

from imbue.imbue_common.mutable_model import MutableModel
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.backup_setup_notice import BACKUP_SETUP_NOTICE_AFTER_SECONDS
from imbue.minds.desktop_client.backup_setup_notice import BACKUP_SETUP_NOTICE_TITLE
from imbue.minds.desktop_client.backup_setup_notice import BackupSetupFailureNotifier
from imbue.minds.desktop_client.backup_setup_notice import BackupSetupWatch
from imbue.minds.desktop_client.backup_setup_notice import watch_after_setup_read
from imbue.minds.desktop_client.testing import RecordingNotificationDispatcher
from imbue.minds.desktop_client.testing import make_notification_feed_for_test
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupSetupState
from imbue.mngr.primitives import AgentId

_FAILED = WorkspaceBackupSetupState.FAILED
_AWAITING = WorkspaceBackupSetupState.AWAITING_STORAGE
_INITIALIZING = WorkspaceBackupSetupState.INITIALIZING
_READY = WorkspaceBackupSetupState.READY
_NONE = WorkspaceBackupSetupState.NONE
_MINUTE = 60.0
_START = 1_000_000.0


class _SettableClock(MutableModel):
    """A clock the test moves by hand."""

    now: float = Field(default=_START, description="The current reading")

    def __call__(self) -> float:
        return self.now


def _notifier(
    tmp_path: Path, clock: _SettableClock, dispatcher: RecordingNotificationDispatcher
) -> BackupSetupFailureNotifier:
    """A notifier over ``tmp_path``'s records, as the app builds one each time it starts."""
    return BackupSetupFailureNotifier(
        records_dir=tmp_path / "backup_setup_watch",
        notification_feed=make_notification_feed_for_test(dispatcher=dispatcher, is_main_window_focused=False),
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={}),
        get_now_seconds=clock,
    )


def _read_every_minute(
    notifier: BackupSetupFailureNotifier,
    clock: _SettableClock,
    agent_id: AgentId,
    states: list[WorkspaceBackupSetupState],
) -> None:
    """Hand the notifier one read a minute, as the record sync's mirror does."""
    for state in states:
        notifier.note_setup_read(agent_id, state)
        clock.now += _MINUTE


def test_the_first_failing_read_starts_the_count_and_raises_nothing() -> None:
    watch, is_raised = watch_after_setup_read(BackupSetupWatch(), _FAILED, _START)

    assert (watch, is_raised) == (BackupSetupWatch(failing_since=_START, is_notice_raised=False), False)


@pytest.mark.parametrize(
    "states_in_the_hour",
    [
        pytest.param([_FAILED] * 60, id="failed"),
        pytest.param([_AWAITING] * 60, id="awaiting-storage"),
        pytest.param([_FAILED, _INITIALIZING, _INITIALIZING, _AWAITING, _INITIALIZING] * 12, id="tried-again-between"),
    ],
)
def test_one_entry_is_raised_once_a_setup_has_failed_for_an_hour_and_it_opens_the_backup_page(
    tmp_path: Path, states_in_the_hour: list[WorkspaceBackupSetupState]
) -> None:
    clock = _SettableClock()
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    notifier = _notifier(tmp_path, clock, dispatcher)
    agent_id = AgentId()

    _read_every_minute(notifier, clock, agent_id, states_in_the_hour)

    # Fifty-nine minutes after the first failing read: nothing yet.
    assert dispatcher.dispatched == []

    _read_every_minute(notifier, clock, agent_id, [_FAILED, _FAILED, _AWAITING, _FAILED])

    assert [(request.subtitle, request.url) for request in dispatcher.dispatched] == [
        (BACKUP_SETUP_NOTICE_TITLE, f"/workspace/{agent_id}/backups")
    ]


@pytest.mark.parametrize("ending_state", [_READY, _NONE])
def test_a_read_of_ready_or_of_backups_turned_off_ends_the_count(
    tmp_path: Path, ending_state: WorkspaceBackupSetupState
) -> None:
    clock = _SettableClock()
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    notifier = _notifier(tmp_path, clock, dispatcher)
    agent_id = AgentId()

    _read_every_minute(notifier, clock, agent_id, [_FAILED] * 40 + [ending_state] + [_FAILED] * 40)

    # Eighty minutes of failing reads, and no hour of them without the setup having been ready or off.
    assert dispatcher.dispatched == []
    assert clock.now - _START > BACKUP_SETUP_NOTICE_AFTER_SECONDS


def test_no_second_entry_is_raised_until_a_read_has_said_ready(tmp_path: Path) -> None:
    clock = _SettableClock()
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    notifier = _notifier(tmp_path, clock, dispatcher)
    agent_id = AgentId()

    _read_every_minute(notifier, clock, agent_id, [_FAILED] * 61)
    assert len(dispatcher.dispatched) == 1

    # It goes on failing for hours, and backups are turned off and on again without ever being ready.
    _read_every_minute(notifier, clock, agent_id, [_FAILED] * 120 + [_NONE] + [_AWAITING] * 120)
    assert len(dispatcher.dispatched) == 1

    # Once it has been ready, a new hour of failing is told again.
    _read_every_minute(notifier, clock, agent_id, [_READY] + [_FAILED] * 61)
    assert len(dispatcher.dispatched) == 2


def test_restarting_the_app_neither_repeats_an_entry_nor_starts_the_hour_afresh(tmp_path: Path) -> None:
    clock = _SettableClock()
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    agent_id = AgentId()

    _read_every_minute(_notifier(tmp_path, clock, dispatcher), clock, agent_id, [_FAILED] * 40)
    assert dispatcher.dispatched == []

    # The app is started again: the forty minutes already counted still count.
    restarted = _notifier(tmp_path, clock, dispatcher)
    _read_every_minute(restarted, clock, agent_id, [_FAILED] * 21)
    assert len(dispatcher.dispatched) == 1

    # And again: the entry that was raised is not raised a second time.
    _read_every_minute(_notifier(tmp_path, clock, dispatcher), clock, agent_id, [_FAILED] * 120)
    assert len(dispatcher.dispatched) == 1


def test_each_workspace_is_counted_by_itself(tmp_path: Path) -> None:
    clock = _SettableClock()
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    notifier = _notifier(tmp_path, clock, dispatcher)
    failing_id = AgentId()
    healthy_id = AgentId()

    for _ in range(61):
        notifier.note_setup_read(failing_id, _FAILED)
        notifier.note_setup_read(healthy_id, _READY)
        clock.now += _MINUTE

    assert [request.url for request in dispatcher.dispatched] == [f"/workspace/{failing_id}/backups"]
    # Nothing is kept for a workspace whose setup is fine.
    assert [path.stem for path in (tmp_path / "backup_setup_watch").iterdir()] == [str(failing_id)]
