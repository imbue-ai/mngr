import time
from pathlib import Path

import httpx2
from pydantic import AnyUrl

from imbue.minds.desktop_client.app import create_desktop_client
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backup_env_store import env_content_sha256
from imbue.minds.desktop_client.backup_env_store import read_canonical_env
from imbue.minds.desktop_client.backup_failure_watch import BackupFailureWatch
from imbue.minds.desktop_client.backup_run_notice import BACKUP_RUN_NOTICE_AFTER_SECONDS
from imbue.minds.desktop_client.backup_run_notice import BACKUP_RUN_NOTICE_TITLE
from imbue.minds.desktop_client.backup_run_notice import BACKUP_RUN_WATCH_DIRNAME
from imbue.minds.desktop_client.backup_setup_notice import BACKUP_SETUP_NOTICE_AFTER_SECONDS
from imbue.minds.desktop_client.backup_setup_notice import BACKUP_SETUP_NOTICE_TITLE
from imbue.minds.desktop_client.backup_setup_notice import BACKUP_SETUP_WATCH_DIRNAME
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.sync_scheduler import WorkspaceSyncScheduler
from imbue.minds.desktop_client.testing import OneMachineBackendResolver
from imbue.minds.desktop_client.testing import RecordingNotificationDispatcher
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostState

_ENV = "RESTIC_REPOSITORY=rest:https://store.example/user/agent/\nRESTIC_PASSWORD=made-by-the-workspace\n"


def test_the_record_sync_of_a_running_app_mirrors_a_workspaces_credentials_and_tells_of_a_setup_and_of_backups_that_keep_failing(
    tmp_path: Path,
) -> None:
    agent_id = AgentId()
    host_id = HostId()
    resolver = OneMachineBackendResolver(host_id=host_id, url_by_agent_and_service={str(agent_id): {}})
    resolver.set_host_state(HostState.RUNNING)
    cli = FakeImbueCloudCli(connector_url=AnyUrl(FAKE_CONNECTOR_URL))
    session_store = make_session_store_for_test(tmp_path / "data", cli=cli)
    record_store = session_store.record_store
    assert record_store is not None
    # The workspace changed where its backups go, and the new destination's setup has been failing since
    # before this app was started: it still backs up with the credentials it has, and those backups have
    # been failing for as long.
    _requests, handler = routing_workspace_forward(
        {
            ("GET", "/api/workspace/backups"): httpx2.Response(
                200,
                json={
                    "destination": "OWN_STORAGE",
                    "setup": {"state": "FAILED", "detail": "the storage refused", "retry_at": None},
                    "is_configured": True,
                    "is_verification_enabled": True,
                    "repository": "s3:https://s3.example/elsewhere",
                    "credentials_digest": env_content_sha256(_ENV),
                    "lease": None,
                    "runs": {
                        "state": "FAILING",
                        "last_success_at": None,
                        "last_failure_at": 9.0,
                        "failure_detail": "the storage refused",
                    },
                },
            ),
            ("GET", "/api/workspace/backups/credentials"): httpx2.Response(
                200, json={"env_text": _ENV, "digest": env_content_sha256(_ENV)}
            ),
        }
    )
    for watch_dirname, notice_after_seconds in (
        (BACKUP_SETUP_WATCH_DIRNAME, BACKUP_SETUP_NOTICE_AFTER_SECONDS),
        (BACKUP_RUN_WATCH_DIRNAME, BACKUP_RUN_NOTICE_AFTER_SECONDS),
    ):
        watch_path = record_store.paths.data_dir / watch_dirname / f"{agent_id}.json"
        watch_path.parent.mkdir(parents=True)
        watch_path.write_text(
            BackupFailureWatch(failing_since=time.time() - 2 * notice_after_seconds).model_dump_json()
        )
    scheduler = WorkspaceSyncScheduler(record_store=record_store, session_store=session_store, resolver=resolver)
    dispatcher = RecordingNotificationDispatcher(is_electron=True)
    create_desktop_client(
        auth_store=FileAuthStore(data_directory=tmp_path / "auth"),
        backend_resolver=resolver,
        http_client=None,
        session_store=session_store,
        sync_scheduler=scheduler,
        paths=record_store.paths,
        notification_dispatcher=dispatcher,
        workspace_routes_client=make_fake_workspace_routes_client(handler),
    )

    scheduler.run_one_pass()
    scheduler.run_one_pass()

    assert read_canonical_env(record_store.paths, agent_id) == _ENV
    assert [(request.subtitle, request.url) for request in dispatcher.dispatched] == [
        (BACKUP_SETUP_NOTICE_TITLE, f"/workspace/{agent_id}/backups"),
        (BACKUP_RUN_NOTICE_TITLE, f"/workspace/{agent_id}/backups"),
    ]
