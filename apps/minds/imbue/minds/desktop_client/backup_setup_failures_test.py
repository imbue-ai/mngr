import pytest

from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.backup_setup_failures import BackupSetupFailureKind
from imbue.minds.desktop_client.backup_setup_failures import BackupSetupFailureReporter
from imbue.minds.desktop_client.testing import make_notification_feed_for_test
from imbue.mngr.primitives import AgentId


# this tests: IF this app gives up setting up the backups of a workspace on an older template
# THEN: the notification feed gains one entry about that workspace, worded by what kind of failure it was
@pytest.mark.parametrize(
    ("kind", "expected_body"),
    [
        (BackupSetupFailureKind.STORAGE_QUOTA, "Your Imbue Cloud plan has no room for this workspace's backups."),
        (BackupSetupFailureKind.OTHER, "Backups aren't set up for this workspace yet."),
    ],
)
def test_a_backup_setup_given_up_on_lands_in_the_notification_feed(
    kind: BackupSetupFailureKind, expected_body: str
) -> None:
    agent_id = AgentId.generate()
    feed = make_notification_feed_for_test(dispatcher=None, is_main_window_focused=False)
    reporter = BackupSetupFailureReporter(
        notification_feed=feed, backend_resolver=StaticBackendResolver(url_by_agent_and_service={})
    )

    reporter(agent_id, kind)

    (entry,) = feed.reconcile((), {}).entries
    assert entry.title == "Backup setup failed"
    assert entry.body == expected_body
    assert entry.workspace_agent_id == str(agent_id)
