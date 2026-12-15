"""Tests for the error-state reporters and the gate that dedupes them."""

from pathlib import Path
from uuid import uuid4

import pytest

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.error_notifications import ACCOUNT_SIGNED_OUT_TITLE
from imbue.minds.desktop_client.error_notifications import AccountSignedOutReporter
from imbue.minds.desktop_client.error_notifications import ErrorNotificationGate
from imbue.minds.desktop_client.error_notifications import FOLDER_SYNC_LARGE_GROWTH_TITLE
from imbue.minds.desktop_client.error_notifications import FolderSyncLargeGrowthReporter
from imbue.minds.desktop_client.error_notifications import WORKSPACE_RECOVERY_FAILED_TITLE
from imbue.minds.desktop_client.error_notifications import WorkspaceRecoveryFailureReporter
from imbue.minds.desktop_client.folder_sync import FolderSyncSpec
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncConflict
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncDirection
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.system_interface_health import HostRecoveryKind
from imbue.minds.desktop_client.system_interface_health import RecoveryFailureCause
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.testing import RecordingNotificationDispatcher
from imbue.minds.desktop_client.testing import SettableSecondsClock
from imbue.minds.desktop_client.testing import bring_stub_network_back
from imbue.minds.desktop_client.testing import build_stub_connectivity_detector
from imbue.minds.desktop_client.testing import make_notification_feed_for_test
from imbue.minds.desktop_client.ui_models import NotificationKind
from imbue.mngr.primitives import AgentId
from imbue.mngr_forward.ssh_tunnel import RemoteSSHInfo

_COOLDOWN_SECONDS = 600.0


def _make_gate(clock: SettableSecondsClock) -> ErrorNotificationGate:
    return ErrorNotificationGate(cooldown_seconds=_COOLDOWN_SECONDS, get_now_seconds=clock)


def test_gate_admits_only_the_first_report_of_an_episode() -> None:
    gate = _make_gate(SettableSecondsClock())
    key = f"episode-{uuid4().hex}"

    assert gate.admit_episode_start(key) is True
    assert gate.admit_episode_start(key) is False


def test_gate_does_not_readmit_an_ended_episode_within_the_cooldown() -> None:
    clock = SettableSecondsClock()
    gate = _make_gate(clock)
    key = f"episode-{uuid4().hex}"
    assert gate.admit_episode_start(key) is True
    gate.end_episode(key)

    clock.now += _COOLDOWN_SECONDS - 1
    is_admitted_within_cooldown = gate.admit_episode_start(key)
    # The refused report still opened the episode, so a later report in it stays silent too.
    gate.end_episode(key)
    clock.now += 2
    is_admitted_after_cooldown = gate.admit_episode_start(key)

    assert is_admitted_within_cooldown is False
    assert is_admitted_after_cooldown is True


def test_gate_keeps_keys_independent() -> None:
    gate = _make_gate(SettableSecondsClock())

    assert gate.admit_episode_start(f"episode-{uuid4().hex}") is True
    assert gate.admit_episode_start(f"episode-{uuid4().hex}") is True


def test_account_signed_out_reporter_appends_one_account_level_entry_and_banner() -> None:
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    feed = make_notification_feed_for_test(dispatcher=dispatcher, is_main_window_focused=False)
    reporter = AccountSignedOutReporter(notification_feed=feed)
    user_id = uuid4().hex
    email = f"{uuid4().hex}@example.com"

    reporter(user_id, email)

    entries = feed.reconcile((), {}).entries
    assert [(entry.kind, entry.title, entry.account_id, entry.workspace_agent_id) for entry in entries] == [
        (NotificationKind.SYSTEM_EVENT, ACCOUNT_SIGNED_OUT_TITLE, user_id, "")
    ]
    assert email in entries[0].body
    assert [(request.title, request.subtitle, request.url) for request in dispatcher.dispatched] == [
        (email, ACCOUNT_SIGNED_OUT_TITLE, f"/settings?tab=account&account={user_id}")
    ]


def test_account_signed_out_reporter_leaves_the_banner_to_the_toast_while_a_main_window_is_focused() -> None:
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    feed = make_notification_feed_for_test(dispatcher=dispatcher, is_main_window_focused=True)
    reporter = AccountSignedOutReporter(notification_feed=feed)

    reporter(uuid4().hex, f"{uuid4().hex}@example.com")

    assert len(feed.reconcile((), {}).entries) == 1
    assert dispatcher.dispatched == []


def _make_recovery_failure_setup(
    clock: SettableSecondsClock,
) -> tuple[SystemInterfaceHealthTracker, RecordingNotificationDispatcher, AgentId]:
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    tracker = SystemInterfaceHealthTracker()
    tracker.add_on_change_callback(
        WorkspaceRecoveryFailureReporter(
            notification_feed=make_notification_feed_for_test(dispatcher=dispatcher, is_main_window_focused=False),
            backend_resolver=StaticBackendResolver(url_by_agent_and_service={}),
            tracker=tracker,
            connectivity_detector=None,
            gate=_make_gate(clock),
        )
    )
    return tracker, dispatcher, AgentId()


def _fail_recovery(tracker: SystemInterfaceHealthTracker, agent_id: AgentId) -> None:
    tracker.mark_stuck(agent_id)
    tracker.mark_recovering(agent_id, HostRecoveryKind.START)
    assert (
        tracker.mark_recovery_failed(agent_id, f"start failed {uuid4().hex}", RecoveryFailureCause.STEP_FAILED) is True
    )


def test_recovery_failure_reporter_notifies_once_per_outage_and_lands_on_the_workspace() -> None:
    tracker, dispatcher, agent_id = _make_recovery_failure_setup(SettableSecondsClock())

    _fail_recovery(tracker, agent_id)
    # A retry that fails again inside the same outage re-fires RECOVERY_FAILED.
    tracker.mark_recovering(agent_id, HostRecoveryKind.RESTART)
    tracker.mark_recovery_failed(agent_id, f"restart failed {uuid4().hex}", RecoveryFailureCause.STEP_FAILED)

    assert [(request.subtitle, request.url) for request in dispatcher.dispatched] == [
        (WORKSPACE_RECOVERY_FAILED_TITLE, f"/workspace/{agent_id}")
    ]
    assert dispatcher.dispatched[0].title == str(agent_id)[:8]


def test_recovery_failure_reporter_asks_for_no_restart_of_a_host_key_this_device_does_not_trust() -> None:
    """The card a host-key failure opens offers no restart, so the notification leading to it asks for none."""
    tracker, dispatcher, agent_id = _make_recovery_failure_setup(SettableSecondsClock())
    other_agent_id = AgentId()

    _fail_recovery(tracker, other_agent_id)
    tracker.mark_stuck(agent_id)
    tracker.mark_recovering(agent_id, HostRecoveryKind.RESTART)
    tracker.mark_recovery_failed(agent_id, "host key mismatch", RecoveryFailureCause.HOST_KEY_MISMATCH)

    bodies_by_url = {request.url: request.body for request in dispatcher.dispatched}
    assert set(bodies_by_url) == {f"/workspace/{other_agent_id}", f"/workspace/{agent_id}"}
    assert "restart" in bodies_by_url[f"/workspace/{other_agent_id}"]
    assert "restart" not in bodies_by_url[f"/workspace/{agent_id}"]


def test_recovery_failure_reporter_stays_silent_for_stuck_and_recovering() -> None:
    tracker, dispatcher, agent_id = _make_recovery_failure_setup(SettableSecondsClock())

    tracker.mark_stuck(agent_id)
    tracker.mark_recovering(agent_id, HostRecoveryKind.START)
    tracker.record_probe_success(agent_id)

    assert dispatcher.dispatched == []


def test_recovery_failure_reporter_notifies_a_new_outage_once_the_cooldown_has_passed() -> None:
    clock = SettableSecondsClock()
    tracker, dispatcher, agent_id = _make_recovery_failure_setup(clock)

    _fail_recovery(tracker, agent_id)
    tracker.record_probe_success(agent_id)
    clock.now += _COOLDOWN_SECONDS / 2
    # A workspace that flaps back into failure soon after is not announced again.
    _fail_recovery(tracker, agent_id)
    tracker.record_probe_success(agent_id)
    clock.now += _COOLDOWN_SECONDS
    _fail_recovery(tracker, agent_id)

    assert len(dispatcher.dispatched) == 2


def test_folder_sync_large_growth_is_a_read_feed_entry_that_names_the_folder() -> None:
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    feed = make_notification_feed_for_test(dispatcher=dispatcher, is_main_window_focused=False)
    reporter = FolderSyncLargeGrowthReporter(
        notification_feed=feed,
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={}),
        home_dir="/Users/someone",
    )
    agent_id = AgentId()
    spec = FolderSyncSpec(
        agent_id=str(agent_id),
        host_id=f"host-{uuid4().hex}",
        local_path="/Users/someone/notes",
        workspace_path="device/Users/someone/notes",
        direction=FolderSyncDirection.BOTH,
        conflict=FolderSyncConflict.NEWER,
    )
    notice = "42,000 files (659 MB) added since 2:02 PM, on this computer and in the workspace."

    reporter(spec, notice)

    message = feed.reconcile((), {})
    assert [(entry.kind, entry.title, entry.body, entry.is_resolved) for entry in message.entries] == [
        (NotificationKind.SYSTEM_EVENT, FOLDER_SYNC_LARGE_GROWTH_TITLE, f"~/notes: {notice}", True)
    ]
    assert message.unresolved_count == 0
    assert dispatcher.dispatched == []


@pytest.mark.parametrize(
    ("is_internet_up", "is_ssh_up", "cause"),
    [
        pytest.param(True, True, RecoveryFailureCause.PROVIDER_UNREACHABLE, id="provider-unreachable"),
        pytest.param(False, False, RecoveryFailureCause.STEP_FAILED, id="offline"),
        pytest.param(True, False, RecoveryFailureCause.NOT_ANSWERING_AFTER_START, id="ssh-blocked"),
    ],
)
def test_connection_failure_leaves_the_feed_quiet_and_a_later_workspace_failure_can_notify(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    is_internet_up: bool,
    is_ssh_up: bool,
    cause: RecoveryFailureCause,
) -> None:
    agent_id = AgentId()
    local_id = AgentId()
    tracker = SystemInterfaceHealthTracker()
    detector, prober = build_stub_connectivity_detector(
        root_concurrency_group, is_internet_up=is_internet_up, is_ssh_up=is_ssh_up
    )
    detector.probe_now()
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    _, app, _ = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=False,
        backend_resolver=StaticBackendResolver(
            url_by_agent_and_service={},
            ssh_info_by_agent_id={
                str(local_id): RemoteSSHInfo(host="127.0.0.1", port=2222, user="user", key_path=tmp_path / "key")
            },
        ),
        system_interface_health_tracker=tracker,
        connectivity_detector=detector,
        notification_dispatcher=dispatcher,
    )
    with app.app_context():
        feed = get_state().notification_feed
    assert feed is not None
    tracker.mark_recovering(agent_id, HostRecoveryKind.START)
    tracker.mark_recovery_failed(agent_id, "Could not connect", cause)
    assert tracker.get_last_recovery_failure_cause(agent_id) is cause
    assert feed.reconcile((), {}).entries == ()
    assert dispatcher.dispatched == []

    _fail_recovery(tracker, local_id)
    bring_stub_network_back(detector, prober)
    _fail_recovery(tracker, agent_id)
    assert {entry.workspace_agent_id for entry in feed.reconcile((), {}).entries} == {str(local_id), str(agent_id)}
    assert [request.url for request in dispatcher.dispatched] == [f"/workspace/{local_id}", f"/workspace/{agent_id}"]
