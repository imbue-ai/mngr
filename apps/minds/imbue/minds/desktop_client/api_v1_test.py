import base64
import json
import os
import queue
import re
import shlex
import time
import tomllib
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx2
import pytest
from flask import Flask
from flask.testing import FlaskClient
from inline_snapshot import snapshot
from pydantic import AnyUrl
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import SecretStr
from werkzeug.test import TestResponse

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.model_update import to_update
from imbue.minds.bootstrap import MINDS_ROOT_NAME_ENV_VAR
from imbue.minds.config.data_types import ClientEnvConfig
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.config.data_types import MNGR_BINARY
from imbue.minds.desktop_client import restic_cli
from imbue.minds.desktop_client import workspace_ssh
from imbue.minds.desktop_client.account_settings_store import AccountSettingsStore
from imbue.minds.desktop_client.account_settings_store import SETTINGS_UNREADABLE_SENTENCE
from imbue.minds.desktop_client.agent_creator import AgentCreateAttemptInfo
from imbue.minds.desktop_client.agent_creator import AgentCreateAttemptStatus
from imbue.minds.desktop_client.agent_creator import AgentCreator
from imbue.minds.desktop_client.agent_creator import CreateAttemptErrorKind
from imbue.minds.desktop_client.api_models import PreviousBackupRepository
from imbue.minds.desktop_client.api_transport import LOCAL_TRUSTED_ENVIRON_KEY
from imbue.minds.desktop_client.api_v1 import CONNECTION_GONE_DURING_UPDATE_MESSAGE
from imbue.minds.desktop_client.api_v1 import CREATE_IN_FLIGHT_ON_CONNECTION_MESSAGE
from imbue.minds.desktop_client.api_v1 import REGISTRATION_IN_FLIGHT_ON_CONNECTION_MESSAGE
from imbue.minds.desktop_client.api_v1 import UPDATE_IN_FLIGHT_ON_CONNECTION_MESSAGE
from imbue.minds.desktop_client.api_v1 import _SSH_GRANT_WRITE_ATTEMPTS
from imbue.minds.desktop_client.api_v1 import _credentials_rejected_message
from imbue.minds.desktop_client.api_v1 import _describe_mngr_exec_failure
from imbue.minds.desktop_client.api_v1 import _drain_backup_summary_rows
from imbue.minds.desktop_client.api_v1 import _list_previous_repositories_safely
from imbue.minds.desktop_client.api_v1 import _stream_workspace_backup_summaries
from imbue.minds.desktop_client.app import create_desktop_client
from imbue.minds.desktop_client.app_install import AppInstallOutcome
from imbue.minds.desktop_client.app_install import AppInstallResult
from imbue.minds.desktop_client.app_install import AppSource
from imbue.minds.desktop_client.app_install import FirstChatHandoverResult
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backend_resolver import ParsedAgentsResult
from imbue.minds.desktop_client.backend_resolver import StaticBackendResolver
from imbue.minds.desktop_client.backend_resolver import WORKSPACE_DISPLAY_NAME_LABEL
from imbue.minds.desktop_client.backup_env_store import archive_canonical_env
from imbue.minds.desktop_client.backup_env_store import list_archived_envs
from imbue.minds.desktop_client.backup_env_store import write_canonical_env
from imbue.minds.desktop_client.backup_provisioning import BackupSetupRequest
from imbue.minds.desktop_client.backup_update import BELOW_UPDATE_FLOOR_MESSAGE
from imbue.minds.desktop_client.backup_update import BLOCKED_BY_RUNNING_CHATS_PREFIX
from imbue.minds.desktop_client.backup_verification_store import is_backup_verification_enabled
from imbue.minds.desktop_client.conftest import FAKE_CONNECTOR_URL
from imbue.minds.desktop_client.conftest import FakeImbueCloudCli
from imbue.minds.desktop_client.conftest import SHARED_TEST_HOST_ID
from imbue.minds.desktop_client.conftest import SHARED_TEST_WORKSPACE_ID
from imbue.minds.desktop_client.conftest import TEST_RELAY_ENDPOINTS
from imbue.minds.desktop_client.conftest import add_modal_connection_for_test
from imbue.minds.desktop_client.conftest import make_agents_json
from imbue.minds.desktop_client.conftest import make_connection_store_for_test
from imbue.minds.desktop_client.conftest import make_fake_imbue_cloud_cli
from imbue.minds.desktop_client.conftest import make_provider_materializer_for_test
from imbue.minds.desktop_client.conftest import make_resolver_with_data
from imbue.minds.desktop_client.conftest import make_service_log
from imbue.minds.desktop_client.conftest import make_session_store_for_test
from imbue.minds.desktop_client.conftest import make_shared_share
from imbue.minds.desktop_client.conftest import make_shared_with_me_store_for_test
from imbue.minds.desktop_client.conftest import protect_account_for_test
from imbue.minds.desktop_client.conftest import rewrite_record_as_a_newer_app
from imbue.minds.desktop_client.conftest import seed_shared_with_me_entry
from imbue.minds.desktop_client.conftest import seed_shared_with_me_listing
from imbue.minds.desktop_client.conftest import session_store_account_source
from imbue.minds.desktop_client.conftest import unlock_account_with_master_password_for_test
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.data_types import ConnectionCredentialSource
from imbue.minds.desktop_client.connections.data_types import ConnectionCredentials
from imbue.minds.desktop_client.connections.primitives import ConnectionBackend
from imbue.minds.desktop_client.connections.primitives import ConnectionId
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.connections.primitives import imbue_cloud_provider_name_for_user
from imbue.minds.desktop_client.connections.primitives import provider_instance_name_for_connection
from imbue.minds.desktop_client.connections.provider_settings import ProviderSettingsMaterializer
from imbue.minds.desktop_client.cookie_manager import SESSION_COOKIE_NAME
from imbue.minds.desktop_client.cookie_manager import create_session_cookie
from imbue.minds.desktop_client.create_status import status_text_for
from imbue.minds.desktop_client.data_types import MachineSizeSelection
from imbue.minds.desktop_client.dek_store import delete_dek
from imbue.minds.desktop_client.folder_sync import FolderSyncManager
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncConflict
from imbue.minds.desktop_client.folder_sync_settings import FolderSyncDirection
from imbue.minds.desktop_client.folder_sync_store import FolderSyncStore
from imbue.minds.desktop_client.imbue_cloud_cli import BackupRepositoryInfo
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudClientTooOldCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudEmailNotVerifiedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudQuotaExceededCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudShareRefusedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import InvitationCliResult
from imbue.minds.desktop_client.imbue_cloud_cli import InvitationOutcomeCliEntry
from imbue.minds.desktop_client.imbue_cloud_cli import MachineSizeCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import ShareCliInfo
from imbue.minds.desktop_client.imbue_cloud_cli import UserIdentityCliInfo
from imbue.minds.desktop_client.latchkey.machine_operations import MachineOperator
from imbue.minds.desktop_client.latchkey.testing import FakeAccountsLatchkey
from imbue.minds.desktop_client.minds_config import MindsConfig
from imbue.minds.desktop_client.mock_agent_creator_test import InFlightCreateAttempt
from imbue.minds.desktop_client.mock_agent_creator_test import make_in_flight_agent_creator
from imbue.minds.desktop_client.mock_machine_operator_test import RecordingMachineOperator
from imbue.minds.desktop_client.mock_machine_operator_test import build_recording_machine_operator
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRecord
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRequest
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptState
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptStore
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.share_materials_injection import render_grants_toml
from imbue.minds.desktop_client.shared_with_me_store import SharedWithMeStore
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.system_interface_health import AgentHealth
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.testing import ChatInWorkspaceResolver
from imbue.minds.desktop_client.testing import DOORWAY_DEFAULT_CLIENT_ENV_CONFIG
from imbue.minds.desktop_client.testing import DOORWAY_OFFERING_CLIENT_ENV_CONFIG
from imbue.minds.desktop_client.testing import FAKE_BACKUP_USER_SEGMENT
from imbue.minds.desktop_client.testing import ForwardHandler
from imbue.minds.desktop_client.testing import SYSTEM_SERVICES_PROVIDER_NAME
from imbue.minds.desktop_client.testing import WorkspaceDirectoryMngrCaller
from imbue.minds.desktop_client.testing import blocking_release_wait_body
from imbue.minds.desktop_client.testing import build_resolver_with_system_services
from imbue.minds.desktop_client.testing import capture_error_logs
from imbue.minds.desktop_client.testing import drain_ui_channel_frames
from imbue.minds.desktop_client.testing import flushed_trace_events
from imbue.minds.desktop_client.testing import forward_supervisor_holding_the_doorway_package
from imbue.minds.desktop_client.testing import host_offline_exec_result
from imbue.minds.desktop_client.testing import install_stub_mngr_on_path
from imbue.minds.desktop_client.testing import is_share_env_written_by
from imbue.minds.desktop_client.testing import is_span_within
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import make_share_workspace
from imbue.minds.desktop_client.testing import restic_backup_a_file
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import share_files_removed_by
from imbue.minds.desktop_client.testing import timezone_program_answer
from imbue.minds.desktop_client.testing import too_new_workspace_forward
from imbue.minds.desktop_client.testing import trace_spans_named
from imbue.minds.desktop_client.testing import wait_until_synced
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.testing import write_fake_mngr_pair_script
from imbue.minds.desktop_client.testing import write_stub_mngr
from imbue.minds.desktop_client.ui_models import ErrorRemedy
from imbue.minds.desktop_client.ui_models import UiNotificationEntry
from imbue.minds.desktop_client.workspace_create import CreateOnCreatedCallback
from imbue.minds.desktop_client.workspace_defaults import default_workspace_template_ref
from imbue.minds.desktop_client.workspace_initial_data import WorkspaceInitialData
from imbue.minds.desktop_client.workspace_operations import OperationFailureReason
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationKind
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationStatus
from imbue.minds.desktop_client.workspace_profile_writer import WorkspaceProfileWriter
from imbue.minds.desktop_client.workspace_record_changes import RECORD_TOO_NEW_MESSAGE
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_ACTIVE
from imbue.minds.desktop_client.workspace_record_store import ReplicaRecord
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_CODE
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestination
from imbue.minds.desktop_client.workspace_routes import WorkspaceBackupDestinationRequest
from imbue.minds.desktop_client.workspace_routes import WorkspaceOwnStorage
from imbue.minds.desktop_client.workspace_routes import WorkspaceRoutesClient
from imbue.minds.desktop_client.workspace_update_state import UpdateAvailability
from imbue.minds.desktop_client.workspace_update_state import UpdateDetection
from imbue.minds.errors import WorkspaceNameInUseError
from imbue.minds.primitives import BackupProvider
from imbue.minds.primitives import CreateAttemptId
from imbue.minds.primitives import DEFAULT_AWS_INSTANCE_TYPE
from imbue.minds.primitives import DEFAULT_AZURE_VM_SIZE
from imbue.minds.primitives import DEFAULT_GCP_MACHINE_TYPE
from imbue.minds.primitives import DockerRuntime
from imbue.minds.primitives import LaunchMode
from imbue.minds.testing import stub_mngr_host_dir
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.minds.workspace_programs.backup_protocol import BackupProgramFailureReason
from imbue.mngr.errors import ProviderUnavailableError
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import AgentName
from imbue.mngr.primitives import DiscoveredAgent
from imbue.mngr.primitives import DiscoveredHostSize
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import ProviderInstanceName
from imbue.mngr.utils.polling import poll_for_value
from imbue.mngr.utils.polling import wait_for
from imbue.mngr_forward.proxy_pages import PROXY_REASON_HEADER
from imbue.mngr_forward.ssh_tunnel import RemoteSSHInfo
from imbue.mngr_latchkey.forward_supervisor import LatchkeyForwardSupervisor

_TEST_KEY = "test-minds-api-key"
_RECORD_OWNER_ID = "0f8fad5bd9cb469fa16570867728950e"
_RECORD_OWNER_EMAIL = "record-owner@example.com"


def _client_with_workspace(tmp_path: Path, agent_id: AgentId) -> FlaskClient:
    """Build a desktop-client test client with the /api/v1 surface mounted.

    Passing ``paths`` mounts the ``/api/v1`` blueprint, and ``minds_api_key``
    sets the bearer the routes require. The StaticBackendResolver reports the
    one workspace under both the known-agents and known-workspaces lists.
    """
    resolver = StaticBackendResolver(url_by_agent_and_service={str(agent_id): {}})
    app = create_desktop_client(
        auth_store=FileAuthStore(data_directory=tmp_path / "auth"),
        backend_resolver=resolver,
        http_client=None,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_api_key=_TEST_KEY,
        # A recording caller so routes that shell out (e.g. the version route's
        # in-workspace git read) are fast in-memory no-ops, never spawning a
        # real ``mngr`` process.
        mngr_caller=RecordingMngrCaller(),
    )
    return app.test_client()


def _auth_header() -> dict[str, str]:
    return {"Authorization": f"Bearer {_TEST_KEY}"}


def _sign_in_as_the_window(client: FlaskClient) -> None:
    """Give the client the window's session cookie, which a route an agent may not call asks for."""
    signing_key = get_state(client.application).auth_store.get_signing_key()
    client.set_cookie(SESSION_COOKIE_NAME, create_session_cookie(signing_key=signing_key))


class _RecordingAgentCreator(AgentCreator):
    """An ``AgentCreator`` whose ``start_create_attempt`` records its args instead of spawning.

    The real ``start_create_attempt`` launches a background thread that clones the repo
    and shells out to ``mngr create``; the create-route tests only need to assert
    on what the route *passes* to it (resolved host name, color, ...), so this
    stub captures the call and returns a fresh ``CreateAttemptId`` synchronously.
    """

    _last_call: dict[str, object] | None = PrivateAttr(default=None)

    def start_create_attempt(
        self,
        repo_source: str,
        host_name: str = "",
        display_name: str = "",
        branch: str = "",
        launch_mode: LaunchMode = LaunchMode.DOCKER,
        account_email: str = "",
        branch_or_tag: str = "",
        region: str = "",
        cloud_account: str = "",
        instance_type: str = "",
        machine_size: MachineSizeSelection | None = None,
        modal_sandbox_timeout_seconds: int | None = None,
        on_created: Callable[[AgentId, HostId], None] | None = None,
        backup_request: BackupSetupRequest | None = None,
        color: str | None = None,
        docker_runtime: DockerRuntime = DockerRuntime.RUNC,
        original_minds_version: str = "",
        account_id: str = "",
        is_machine_on_doorway: bool = False,
        initial_data: WorkspaceInitialData | None = None,
        write_record: Callable[[AgentId, HostId], None] | None = None,
        app_source: AppSource | None = None,
    ) -> CreateAttemptId:
        self._last_call = {
            "repo_source": repo_source,
            "host_name": host_name,
            "display_name": display_name,
            "branch": branch,
            "launch_mode": launch_mode,
            "account_email": account_email,
            "branch_or_tag": branch_or_tag,
            "region": region,
            "cloud_account": cloud_account,
            "instance_type": instance_type,
            "machine_size": machine_size,
            "modal_sandbox_timeout_seconds": modal_sandbox_timeout_seconds,
            "color": color,
            "docker_runtime": docker_runtime,
            "original_minds_version": original_minds_version,
            "account_id": account_id,
            "is_machine_on_doorway": is_machine_on_doorway,
            "app_source": app_source,
            "on_created": on_created,
            "backup_request": backup_request,
            "initial_data": initial_data,
            "write_record": write_record,
        }
        return CreateAttemptId()

    @property
    def last_call(self) -> dict[str, object]:
        assert self._last_call is not None, "start_create_attempt was never called"
        return self._last_call


class _StatusReportingAgentCreator(_RecordingAgentCreator):
    """Recording creator that also reports a fixed create attempt info for status polls."""

    fixed_info: AgentCreateAttemptInfo

    def get_create_attempt_info(self, create_attempt_id: CreateAttemptId) -> AgentCreateAttemptInfo | None:
        return self.fixed_info if create_attempt_id == self.fixed_info.create_attempt_id else None


def _client_with_agent_creator(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    *,
    resolver: BackendResolverInterface | None = None,
    agent_creator: AgentCreator | None = None,
    session_store: MultiAccountSessionStore | None = None,
    minds_config: MindsConfig | None = None,
    connection_store: ConnectionStore | None = None,
    configured_host_name_base: HostName | None = None,
    client_env_config: ClientEnvConfig | None = None,
    latchkey_forward_supervisor: LatchkeyForwardSupervisor | None = None,
) -> FlaskClient:
    """Build a test client whose ``/api/v1`` create route has an ``AgentCreator`` wired.

    The create route returns 501 when no ``AgentCreator`` is configured (before
    any input validation runs), so reaching the validation branches requires a
    creator. The invalid-input tests assert on 400 responses that return before
    ``start_create_attempt`` is ever called; the happy-path tests pass a
    :class:`_RecordingAgentCreator` so the route's call is captured without
    starting a real background create attempt (subprocess / network).
    """
    if resolver is None:
        resolver = StaticBackendResolver(url_by_agent_and_service={})
    if agent_creator is None:
        agent_creator = AgentCreator(
            paths=InstallationPaths(data_dir=tmp_path / "minds"),
            root_concurrency_group=root_concurrency_group,
            system_interface_health_tracker=SystemInterfaceHealthTracker(),
        )
    app = create_desktop_client(
        auth_store=FileAuthStore(data_directory=tmp_path / "auth"),
        backend_resolver=resolver,
        http_client=None,
        agent_creator=agent_creator,
        session_store=session_store,
        connection_store=connection_store,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_api_key=_TEST_KEY,
        minds_config=minds_config,
        configured_host_name_base=configured_host_name_base,
        client_env_config=client_env_config,
        latchkey_forward_supervisor=latchkey_forward_supervisor,
    )
    return app.test_client()


def _make_recording_creator(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> _RecordingAgentCreator:
    return _RecordingAgentCreator(
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
    )


def _recording_creator_and_client_under_account(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    *,
    user_id: str,
    email: str,
) -> tuple[_RecordingAgentCreator, FlaskClient]:
    """A recording creator and a client whose session store knows one signed-in account.

    The account has no master password, and its owner has answered "Not now"
    to setting one on this device, so a create under it is refused nothing.
    """
    fake_cli = make_fake_imbue_cloud_cli()
    fake_cli.add_account(user_id=user_id, email=email)
    session_store = make_session_store_for_test(tmp_path / "sessions", cli=fake_cli)
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        agent_creator=creator,
        session_store=session_store,
        minds_config=_minds_config_with_master_password_declined(tmp_path, user_id),
    )
    return creator, client


def _minds_config_with_master_password_declined(tmp_path: Path, user_id: str) -> MindsConfig:
    """A config store in which the account's owner answered "Not now" to setting a master password."""
    minds_config = MindsConfig(data_dir=tmp_path / "minds-config")
    minds_config.set_is_master_password_declined_for_local_backups(user_id, True)
    return minds_config


def _recorded_backup_request(creator: _RecordingAgentCreator) -> BackupSetupRequest:
    backup_request = creator.last_call["backup_request"]
    assert isinstance(backup_request, BackupSetupRequest)
    return backup_request


def _feed_entries(app: Flask) -> tuple[UiNotificationEntry, ...]:
    with app.app_context():
        feed = get_state().notification_feed
    assert feed is not None
    return feed.reconcile((), {}).entries


def _client_with_chat(
    tmp_path: Path, workspace_agent_id: AgentId, chat_agent_id: AgentId
) -> tuple[FlaskClient, Flask]:
    resolver = ChatInWorkspaceResolver(
        url_by_agent_and_service={}, workspace_agent_id=workspace_agent_id, chat_agent_id=chat_agent_id
    )
    app = create_desktop_client(
        auth_store=FileAuthStore(data_directory=tmp_path / "auth"),
        backend_resolver=resolver,
        http_client=None,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_api_key=_TEST_KEY,
        mngr_caller=RecordingMngrCaller(),
    )
    return app.test_client(), app


def test_agent_notification_lands_in_the_feed_as_an_agent_message(tmp_path: Path) -> None:
    workspace_agent_id = AgentId()
    chat_agent_id = AgentId()
    client, app = _client_with_chat(tmp_path, workspace_agent_id, chat_agent_id)

    response = client.post(
        f"/api/v1/agents/{chat_agent_id}/notifications",
        json={"message": "The migration finished; 3 tables moved."},
        headers=_auth_header(),
    )

    assert response.status_code == 200
    (entry,) = _feed_entries(app)
    assert entry.kind == "agent_message"
    assert entry.is_resolved is False
    assert entry.title == "Migration chat"
    assert entry.body == "The migration finished; 3 tables moved."
    assert entry.chat_agent_id == str(chat_agent_id)
    assert entry.workspace_agent_id == str(workspace_agent_id)
    assert entry.workspace_name == "alpha"


def test_agent_notification_title_becomes_a_prefix_on_the_body(tmp_path: Path) -> None:
    workspace_agent_id = AgentId()
    chat_agent_id = AgentId()
    client, app = _client_with_chat(tmp_path, workspace_agent_id, chat_agent_id)

    response = client.post(
        f"/api/v1/agents/{chat_agent_id}/notifications",
        json={"message": "all green", "title": "Test run"},
        headers=_auth_header(),
    )

    assert response.status_code == 200
    (entry,) = _feed_entries(app)
    assert entry.body == "Test run: all green"


def _app_with_moved_chat(
    tmp_path: Path, workspace_agent_id: AgentId, chat_id: AgentId, members: tuple[AgentId, ...]
) -> tuple[Flask, BackendResolverInterface]:
    """An app whose resolver knows a chat that has run on each of ``members`` in turn, under one ``chat_id``."""
    resolver = make_resolver_with_data(
        json.dumps(
            {
                "agents": [
                    {
                        "id": str(workspace_agent_id),
                        "name": "system-services",
                        "labels": {"is_primary": "true", "workspace_display_name": "alpha", "color": "#123456"},
                    },
                    *[
                        {
                            "id": str(member),
                            "name": "migration-chat",
                            "labels": {
                                "chat_id": str(chat_id),
                                "chat_seq": str(seq),
                                "workspace_display_name": "alpha",
                            },
                        }
                        for seq, member in enumerate(members, start=1)
                    ],
                ]
            }
        )
    )
    app = create_desktop_client(
        auth_store=FileAuthStore(data_directory=tmp_path / "auth"),
        backend_resolver=resolver,
        http_client=None,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_api_key=_TEST_KEY,
        mngr_caller=RecordingMngrCaller(),
    )
    return app, resolver


def test_agent_notifications_keep_the_same_chat_destination_across_agents(tmp_path: Path) -> None:
    workspace_agent_id = AgentId()
    chat_id = AgentId()
    members = (AgentId(), AgentId())
    app, resolver = _app_with_moved_chat(tmp_path, workspace_agent_id, chat_id, members)

    for member in members:
        response = app.test_client().post(
            f"/api/v1/agents/{member}/notifications",
            json={"message": f"Finished work on {member}"},
            headers=_auth_header(),
        )
        assert response.status_code == 200

    entries = _feed_entries(app)
    assert len(entries) == 2
    assert chat_id not in resolver.list_known_agent_ids()
    for entry in entries:
        assert entry.chat_agent_id == str(chat_id)
        assert entry.workspace_agent_id == str(workspace_agent_id)
        assert entry.workspace_name == "alpha"
        assert entry.workspace_accent == "#123456"
        assert entry.title == "migration-chat"


def test_a_watched_agent_notification_is_recorded_read(tmp_path: Path) -> None:
    workspace_agent_id = AgentId()
    chat_agent_id = AgentId()
    client, app = _client_with_chat(tmp_path, workspace_agent_id, chat_agent_id)

    watched = client.post(
        f"/api/v1/agents/{chat_agent_id}/notifications",
        json={"message": "Seen as it happened", "watched_by": ["instance-1", "instance-2"]},
        headers=_auth_header(),
    )
    unwatched = client.post(
        f"/api/v1/agents/{chat_agent_id}/notifications",
        json={"message": "Nobody was looking", "watched_by": []},
        headers=_auth_header(),
    )

    assert watched.status_code == 200
    assert unwatched.status_code == 200
    resolved_by_body = {entry.body: entry.is_resolved for entry in _feed_entries(app)}
    assert resolved_by_body == {"Seen as it happened": True, "Nobody was looking": False}


def test_reading_a_chat_through_one_of_its_agents_resolves_the_chat_messages(tmp_path: Path) -> None:
    workspace_agent_id = AgentId()
    chat_agent_id = AgentId()
    client, app = _client_with_chat(tmp_path, workspace_agent_id, chat_agent_id)
    client.post(
        f"/api/v1/agents/{chat_agent_id}/notifications",
        json={"message": "The migration finished."},
        headers=_auth_header(),
    )

    response = client.post(f"/api/v1/agents/{chat_agent_id}/notifications/read", json={}, headers=_auth_header())
    again = client.post(f"/api/v1/agents/{chat_agent_id}/notifications/read", json={}, headers=_auth_header())

    assert response.status_code == 200
    # Nothing left to read is still a success: the workspace calls on every watch transition.
    assert again.status_code == 200
    (entry,) = _feed_entries(app)
    assert entry.is_resolved is True


def test_reading_a_chat_resolves_messages_filed_by_its_earlier_agent(tmp_path: Path) -> None:
    """The chat moved to a new agent: reading through the new one still reads what the old one sent."""
    earlier, current = AgentId(), AgentId()
    app, _resolver = _app_with_moved_chat(tmp_path, AgentId(), AgentId(), (earlier, current))
    client = app.test_client()
    client.post(
        f"/api/v1/agents/{earlier}/notifications", json={"message": "Done on the old agent"}, headers=_auth_header()
    )

    response = client.post(f"/api/v1/agents/{current}/notifications/read", json={}, headers=_auth_header())

    assert response.status_code == 200
    (entry,) = _feed_entries(app)
    assert entry.is_resolved is True


def test_agent_notification_from_the_primary_agent_with_a_destination_opens_an_app_page(tmp_path: Path) -> None:
    """The routines runner notifies from the workspace's primary agent, which is not a chat, and names a page to land on."""
    workspace_agent_id = AgentId()
    client, app = _client_with_chat(tmp_path, workspace_agent_id, AgentId())

    response = client.post(
        f"/api/v1/agents/{workspace_agent_id}/notifications",
        json={
            "message": "3 new items",
            "title": "Inbox digest",
            "destination": {"type": "minds:show-routine", "routine_id": "inbox-digest"},
        },
        headers=_auth_header(),
    )

    assert response.status_code == 200
    (entry,) = _feed_entries(app)
    assert entry.kind == "agent_message"
    assert entry.chat_agent_id == ""
    # Headed by the title, not the primary agent's own name; the message stands alone as the body.
    assert entry.title == "Inbox digest"
    assert entry.body == "3 new items"
    assert entry.workspace_agent_id == str(workspace_agent_id)
    assert entry.destination is not None
    assert entry.destination.model_dump(mode="json") == {"type": "minds:show-routine", "routine_id": "inbox-digest"}
    # Reading the sender's "chat" reads nothing: there is no chat to be read in.
    read = client.post(f"/api/v1/agents/{workspace_agent_id}/notifications/read", json={}, headers=_auth_header())
    assert read.status_code == 200
    (still_unread,) = _feed_entries(app)
    assert still_unread.is_resolved is False


def test_agent_notification_with_a_malformed_destination_is_rejected(tmp_path: Path) -> None:
    workspace_agent_id = AgentId()
    chat_agent_id = AgentId()
    client, app = _client_with_chat(tmp_path, workspace_agent_id, chat_agent_id)

    response = client.post(
        f"/api/v1/agents/{chat_agent_id}/notifications",
        json={"message": "hi", "destination": {"type": "shell:open", "path": "/"}},
        headers=_auth_header(),
    )

    assert response.status_code == 422
    assert response.get_json()["errors"][0]["field"] == "destination"
    assert _feed_entries(app) == ()


def test_agent_notification_without_a_message_is_rejected(tmp_path: Path) -> None:
    workspace_agent_id = AgentId()
    chat_agent_id = AgentId()
    client, app = _client_with_chat(tmp_path, workspace_agent_id, chat_agent_id)

    response = client.post(
        f"/api/v1/agents/{chat_agent_id}/notifications",
        json={"message": ""},
        headers=_auth_header(),
    )

    assert response.status_code == 400
    assert _feed_entries(app) == ()


def test_list_workspaces_returns_known_workspaces(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.get("/api/v1/workspaces", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    ids = [w["agent_id"] for w in body["workspaces"]]
    assert str(agent_id) in ids


def test_list_workspaces_reports_every_listed_workspace_as_the_users_own(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.get("/api/v1/workspaces", headers=_auth_header())

    assert response.status_code == 200
    workspaces = json.loads(response.data)["workspaces"]
    assert workspaces
    assert all(workspace["is_owned"] is True for workspace in workspaces)


def test_list_workspaces_includes_the_rows_shared_with_a_signed_in_account(tmp_path: Path) -> None:
    # A shared workspace is listed under the recipient's account as not owned,
    # with the link it opens by; it has no local host or git state to report.
    agent_id = AgentId()
    user_id = "33333333-3333-3333-3333-333333333333"
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=user_id, email="viewer@example.com")
    seed_shared_with_me_listing(
        cli, "viewer@example.com", make_shared_share(SHARED_TEST_HOST_ID, SHARED_TEST_WORKSPACE_ID)
    )
    shared_store = make_shared_with_me_store_for_test(tmp_path / "shared", cli)
    shared_store.refresh(user_id, "viewer@example.com", datetime.now(timezone.utc))
    # A pasted link is the user's own note, not a share an agent can act on.
    seed_shared_with_me_entry(
        cli,
        "viewer@example.com",
        "c" * 40,
        {"kind": "manual", "link": "https://shell-9.other.us1.shares.example/", "label": "Elsewhere"},
    )
    shared_store.sync_documents(user_id, "viewer@example.com")
    assert any(row.is_manual for row in shared_store.list_rows(user_id))
    client = _build_client(
        tmp_path,
        make_resolver_with_data(make_agents_json(agent_id)),
        imbue_cloud_cli=cli,
        session_store=make_session_store_for_test(tmp_path / "sessions", cli=cli),
        shared_with_me_store=shared_store,
    )

    response = client.get("/api/v1/workspaces", headers=_auth_header())

    assert response.status_code == 200
    by_id = {workspace["agent_id"]: workspace for workspace in json.loads(response.data)["workspaces"]}
    assert set(by_id) == {str(agent_id), SHARED_TEST_WORKSPACE_ID}
    assert by_id[str(agent_id)]["is_owned"] is True
    assert by_id[str(agent_id)]["share_link"] is None
    shared = by_id[SHARED_TEST_WORKSPACE_ID]
    assert shared["is_owned"] is False
    assert shared["name"] == "Alpha"
    assert shared["host_id"] == SHARED_TEST_HOST_ID
    assert shared["account_id"] == user_id
    assert (
        shared["share_link"] == f"https://system-interface-k3j9.{SHARED_TEST_HOST_ID}.ownerlabel.us1.shares.example/"
    )


def test_list_workspaces_requires_bearer(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.get("/api/v1/workspaces")

    assert response.status_code == 401


def test_list_workspaces_accepts_session_cookie(tmp_path: Path) -> None:
    # The desktop UI calls the cross-workspace routes with its session cookie
    # (not the bearer), so dual auth must accept a valid signed session cookie.
    agent_id = AgentId()
    auth_store = FileAuthStore(data_directory=tmp_path / "auth")
    resolver = StaticBackendResolver(url_by_agent_and_service={str(agent_id): {}})
    app = create_desktop_client(
        auth_store=auth_store,
        backend_resolver=resolver,
        http_client=None,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_api_key=_TEST_KEY,
    )
    client = app.test_client()
    client.set_cookie(SESSION_COOKIE_NAME, create_session_cookie(auth_store.get_signing_key()))

    # No bearer header -- only the session cookie.
    response = client.get("/api/v1/workspaces")

    assert response.status_code == 200
    assert str(agent_id) in [w["agent_id"] for w in json.loads(response.data)["workspaces"]]


def test_get_workspace_returns_detail(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.get(f"/api/v1/workspaces/{agent_id}", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["agent_id"] == str(agent_id)


def test_list_accounts_returns_signed_in_accounts(tmp_path: Path) -> None:
    # The accounts route lets a caller turn a known email into the account id the
    # association API needs. (At the gateway it is gated by the must-ask
    # ``minds-accounts-read`` permission; here we exercise the route directly.)
    cli = _fake_sharing_cli()
    cli.add_account(user_id="11111111-1111-1111-1111-111111111111", email="owner@example.com")
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    client = _build_client(
        tmp_path,
        StaticBackendResolver(url_by_agent_and_service={}),
        imbue_cloud_cli=cli,
        session_store=store,
    )

    response = client.get("/api/v1/accounts", headers=_auth_header())

    assert response.status_code == 200
    accounts = json.loads(response.data)["accounts"]
    assert any(
        a["account_id"] == "11111111-1111-1111-1111-111111111111" and a["email"] == "owner@example.com"
        for a in accounts
    )


def test_list_accounts_requires_bearer(tmp_path: Path) -> None:
    client = _build_client(tmp_path, StaticBackendResolver(url_by_agent_and_service={}))

    response = client.get("/api/v1/accounts")

    assert response.status_code == 401


def test_app_version_reports_a_release_tag_a_workspace_can_cap_against(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route's whole job: hand a workspace the ceiling on how far it may update.

    update-self drops the ceiling for anything that is not a
    ``minds-v<major>.<minor>.<patch>`` tag, so a shipped app reporting a plain
    branch name would leave every workspace uncapped. Hence the shape assertion
    rather than a literal version, and the cleared operator opt-in -- under ``just
    minds-start``, ``MINDS_WORKSPACE_BRANCH`` legitimately overrides the ref with a
    branch name.
    """
    monkeypatch.delenv("MINDS_USE_LOCAL_WORKSPACE_DEFAULTS", raising=False)
    client = _build_client(tmp_path, StaticBackendResolver(url_by_agent_and_service={}))

    response = client.get("/api/v1/app/version", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["workspace_template_ref"] == default_workspace_template_ref()
    assert re.fullmatch(r"minds-v\d+\.\d+\.\d+", body["workspace_template_ref"]), (
        f"the shipped template pin must be a minds-v* release tag or workspaces lose their "
        f"update ceiling; got {body['workspace_template_ref']!r}"
    )


def test_app_version_requires_bearer(tmp_path: Path) -> None:
    client = _build_client(tmp_path, StaticBackendResolver(url_by_agent_and_service={}))

    response = client.get("/api/v1/app/version")

    assert response.status_code == 401


def test_get_workspace_surfaces_git_url_and_branch_from_labels(tmp_path: Path) -> None:
    # git_url and branch are sourced from the agent's ``remote`` / ``original_branch``
    # labels (the create-time repo URL/path and branch), so the detail readout
    # surfaces them instead of returning null.
    agent_id = AgentId()
    resolver = make_resolver_with_data(
        make_agents_json(
            agent_id,
            labels={
                "workspace": "mind-1",
                "is_primary": "true",
                "remote": "https://example/repo.git",
                "original_branch": "feature/my-branch",
            },
        ),
    )
    app = create_desktop_client(
        auth_store=FileAuthStore(data_directory=tmp_path / "auth"),
        backend_resolver=resolver,
        http_client=None,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_api_key=_TEST_KEY,
    )

    response = app.test_client().get(f"/api/v1/workspaces/{agent_id}", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["git_url"] == "https://example/repo.git"
    assert body["branch"] == "feature/my-branch"


def test_get_unknown_workspace_returns_404(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())
    other_id = AgentId()

    response = client.get(f"/api/v1/workspaces/{other_id}", headers=_auth_header())

    assert response.status_code == 404


def test_malformed_workspace_id_returns_400_not_500(tmp_path: Path) -> None:
    # A malformed id in the path (cannot parse as an AgentId) is a client error:
    # the blueprint maps InvalidRandomIdError to 400 rather than letting it 500.
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.get("/api/v1/workspaces/not-a-valid-agent-id", headers=_auth_header())

    assert response.status_code == 400
    assert "error" in json.loads(response.data)


def test_workspace_version_returns_original_version_label(tmp_path: Path) -> None:
    # The static resolver has no labels, so original is null; the git-derived
    # fields default to null/[] because the recording caller returns empty
    # stdout, which parses to no current version and no upgrade merges.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.get(f"/api/v1/workspaces/{agent_id}/version", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["agent_id"] == str(agent_id)
    assert body["original_minds_version"] is None
    assert body["current_minds_version"] is None
    assert body["upgrade_merges"] == []


def test_workspace_backups_reports_unconfigured_as_an_ordinary_empty_listing(tmp_path: Path) -> None:
    # No restic.env was written for this workspace: not an error -- the route
    # returns an empty snapshot list and is_configured false. The service
    # verification lives on the separate backup-check route.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.get(f"/api/v1/workspaces/{agent_id}/backups", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["is_configured"] is False
    assert body["snapshots"] == []
    assert body["snapshots_total"] == 0
    assert body["is_backing_up"] is False

    check_response = client.get(f"/api/v1/workspaces/{agent_id}/backup-check", headers=_auth_header())

    assert check_response.status_code == 200
    check_body = json.loads(check_response.data)
    assert check_body["check_state"] == "OFFLINE"
    assert check_body["is_verification_enabled"] is True
    assert check_body["update_target_version"].startswith("minds-v")


@pytest.mark.timeout(120)
def test_workspace_backups_lists_snapshots_newest_first(tmp_path: Path) -> None:
    # Against a real local restic repo with three snapshots: /backups returns
    # them newest-first so settings and the full-history page need not re-sort.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    repo = str(tmp_path / "repo")
    password = "workspace-key"
    restic_cli.init_repo(repository=repo, backend_env={}, password=password)
    write_canonical_env(
        InstallationPaths(data_dir=tmp_path / "minds"),
        agent_id,
        f"RESTIC_REPOSITORY={repo}\nRESTIC_PASSWORD={password}\n",
    )
    source = tmp_path / "data.txt"
    for i in range(3):
        source.write_text(f"content {i}")
        restic_backup_a_file(repo, password, source)

    body = json.loads(client.get(f"/api/v1/workspaces/{agent_id}/backups", headers=_auth_header()).data)
    assert body["is_configured"] is True
    assert len(body["snapshots"]) == 3
    assert body["snapshots_total"] == 3
    times = [s["time"] for s in body["snapshots"]]
    assert times == sorted(times, reverse=True)


def _backups_listing_of_a_recorded_workspace(
    tmp_path: Path,
    *,
    is_cloud_row: bool,
    is_account_protected: bool,
    is_backed_up: bool,
    is_not_now_recorded: bool,
    # The provider this device's own discovery places the workspace on, or None for a workspace it does not know.
    discovered_provider_kind: str | None = None,
) -> dict[str, Any]:
    """The backups listing of a workspace whose record is under a signed-in account, as the Backup page reads it.

    ``is_not_now_recorded`` is whether the account's owner answered "Not now"
    to setting a master password on this device.
    """
    agent_id = AgentId()
    user_id = "user-90417"
    email = "user-90417@example.com"
    paths = InstallationPaths(data_dir=tmp_path / "minds")
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=user_id, email=email)
    session_store = make_session_store_for_test(
        paths.data_dir, cli=cli, discovered_provider_kind_of={str(agent_id): discovered_provider_kind}.get
    )
    if is_account_protected:
        protect_account_for_test(cli, paths, user_id, email)
    session_store.associate_created_workspace(
        user_id=user_id,
        agent_id=str(agent_id),
        host_id="host-" + "0" * 31 + "7",
        display_name="recorded",
        color=None,
        is_cloud_row=is_cloud_row,
        provider_kind=None if is_cloud_row else "docker",
    )
    if is_backed_up:
        repo = str(tmp_path / "repo")
        restic_cli.init_repo(repository=repo, backend_env={}, password="workspace-key")
        write_canonical_env(paths, agent_id, f"RESTIC_REPOSITORY={repo}\nRESTIC_PASSWORD=workspace-key\n")
    minds_config = (
        _minds_config_with_master_password_declined(tmp_path, user_id)
        if is_not_now_recorded
        else MindsConfig(data_dir=tmp_path / "minds-config")
    )
    client = _build_client(
        tmp_path,
        StaticBackendResolver(url_by_agent_and_service={str(agent_id): {}}),
        session_store=session_store,
        minds_config=minds_config,
    )
    return json.loads(client.get(f"/api/v1/workspaces/{agent_id}/backups", headers=_auth_header()).data)


# this tests: IF a workspace that is not on Imbue Cloud has backup credentials and is under an account with no
# master password THEN: its backups read as restorable from this computer only, and in no other case
@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    ("is_cloud_row", "is_account_protected", "is_backed_up", "expected"),
    [
        pytest.param(False, False, True, True, id="local_workspace_with_no_master_password"),
        pytest.param(True, False, True, False, id="imbue_cloud_workspace"),
        pytest.param(False, True, True, False, id="account_with_a_master_password"),
        pytest.param(False, False, False, False, id="no_backup_credentials"),
    ],
)
def test_workspace_backups_says_when_they_can_be_restored_from_this_device_only(
    tmp_path: Path, is_cloud_row: bool, is_account_protected: bool, is_backed_up: bool, expected: bool
) -> None:
    listing = _backups_listing_of_a_recorded_workspace(
        tmp_path,
        is_cloud_row=is_cloud_row,
        is_account_protected=is_account_protected,
        is_backed_up=is_backed_up,
        is_not_now_recorded=False,
    )

    assert listing["is_configured"] is is_backed_up
    assert listing["is_restorable_from_this_device_only"] is expected


# this tests: IF a workspace that is not on Imbue Cloud is under an account with no master password whose owner
# has not answered "Not now" on this device THEN: turning its backups on reads as raising the question, and in
# no other case
@pytest.mark.parametrize(
    ("is_cloud_row", "is_account_protected", "is_not_now_recorded", "expected"),
    [
        pytest.param(False, False, False, True, id="local_workspace_with_no_master_password"),
        pytest.param(True, False, False, False, id="imbue_cloud_workspace"),
        pytest.param(False, True, False, False, id="account_with_a_master_password"),
        pytest.param(False, False, True, False, id="not_now_recorded_for_the_account"),
    ],
)
def test_workspace_backups_says_when_turning_them_on_would_raise_the_master_password_question(
    tmp_path: Path, is_cloud_row: bool, is_account_protected: bool, is_not_now_recorded: bool, expected: bool
) -> None:
    listing = _backups_listing_of_a_recorded_workspace(
        tmp_path,
        is_cloud_row=is_cloud_row,
        is_account_protected=is_account_protected,
        is_backed_up=False,
        is_not_now_recorded=is_not_now_recorded,
    )

    assert listing["is_configured"] is False
    assert listing["is_master_password_question_raised_by_enabling"] is expected


# this tests: IF a workspace is on Imbue Cloud under an account with no master password THEN: its backups may go
# to storage of the user's own only once the account has one, and in no other case
@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    ("is_cloud_row", "is_account_protected", "expected"),
    [
        pytest.param(True, False, True, id="imbue_cloud_workspace_with_no_master_password"),
        pytest.param(True, True, False, id="imbue_cloud_workspace_with_a_master_password"),
        pytest.param(False, False, False, id="local_workspace_with_no_master_password"),
        pytest.param(False, True, False, id="local_workspace_with_a_master_password"),
    ],
)
def test_workspace_backups_says_when_own_storage_needs_a_master_password(
    tmp_path: Path, is_cloud_row: bool, is_account_protected: bool, expected: bool
) -> None:
    listing = _backups_listing_of_a_recorded_workspace(
        tmp_path,
        is_cloud_row=is_cloud_row,
        is_account_protected=is_account_protected,
        is_backed_up=False,
        is_not_now_recorded=False,
    )

    assert listing["is_master_password_needed_for_own_storage"] is expected


# this tests: IF the record of a workspace this device runs itself names Imbue Cloud, under an account with no
# master password THEN: its backups read as they do for the provider discovery places the workspace on
@pytest.mark.timeout(120)
def test_workspace_backups_judges_a_record_by_the_provider_discovery_places_its_workspace_on(tmp_path: Path) -> None:
    """The record's own provider is the connector's to answer, and nothing of such a workspace is sealed."""
    listing = _backups_listing_of_a_recorded_workspace(
        tmp_path,
        is_cloud_row=True,
        is_account_protected=False,
        is_backed_up=True,
        is_not_now_recorded=False,
        discovered_provider_kind="docker",
    )

    assert listing["is_restorable_from_this_device_only"] is True
    assert listing["is_master_password_question_raised_by_enabling"] is True
    assert listing["is_master_password_needed_for_own_storage"] is False


@pytest.mark.timeout(120)
def test_workspace_backups_of_a_workspace_under_no_account_are_not_called_device_only(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    repo = str(tmp_path / "repo")
    restic_cli.init_repo(repository=repo, backend_env={}, password="workspace-key")
    write_canonical_env(
        InstallationPaths(data_dir=tmp_path / "minds"),
        agent_id,
        f"RESTIC_REPOSITORY={repo}\nRESTIC_PASSWORD=workspace-key\n",
    )

    body = json.loads(client.get(f"/api/v1/workspaces/{agent_id}/backups", headers=_auth_header()).data)

    assert body["is_configured"] is True
    assert body["is_restorable_from_this_device_only"] is False
    assert body["is_master_password_question_raised_by_enabling"] is False
    assert body["is_master_password_needed_for_own_storage"] is False


@pytest.mark.timeout(120)
def test_workspace_backups_lists_previous_destinations_only_when_asked(tmp_path: Path) -> None:
    # A destination change archives the canonical env; the archived repository's
    # snapshots stay listable as "previous storage" (with include_previous=1),
    # exportable, and a restore names the archive. Everything runs against two
    # local restic repositories.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    paths = InstallationPaths(data_dir=tmp_path / "minds")
    password = "workspace-key"
    old_repo = str(tmp_path / "old-repo")
    restic_cli.init_repo(repository=old_repo, backend_env={}, password=password)
    source = tmp_path / "data.txt"
    source.write_text("old content")
    restic_backup_a_file(old_repo, password, source)
    write_canonical_env(paths, agent_id, f"RESTIC_REPOSITORY={old_repo}\nRESTIC_PASSWORD={password}\n")
    archive_canonical_env(paths, agent_id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    new_repo = str(tmp_path / "new-repo")
    restic_cli.init_repo(repository=new_repo, backend_env={}, password=password)
    write_canonical_env(paths, agent_id, f"RESTIC_REPOSITORY={new_repo}\nRESTIC_PASSWORD={password}\n")

    plain = json.loads(client.get(f"/api/v1/workspaces/{agent_id}/backups", headers=_auth_header()).data)
    assert plain["snapshots"] == [] and plain["previous_repositories"] == []

    body = json.loads(
        client.get(f"/api/v1/workspaces/{agent_id}/backups?include_previous=1", headers=_auth_header()).data
    )
    assert body["snapshots"] == []
    (previous,) = body["previous_repositories"]
    assert previous["archive_id"] == "20260101T000000Z"
    assert previous["archived_at"].startswith("2026-01-01T00:00:00")
    assert previous["snapshots_error"] is None
    (old_snapshot,) = previous["snapshots"]

    export = client.post(
        f"/api/v1/workspaces/{agent_id}/backups/{old_snapshot['snapshot_id']}/export?repository=20260101T000000Z",
        headers=_auth_header(),
    )
    assert export.status_code == 200
    assert export.headers["Content-Type"] == "application/zip"
    missing = client.post(
        f"/api/v1/workspaces/{agent_id}/backups/latest/export?repository=20260301T000000Z", headers=_auth_header()
    )
    assert missing.status_code == 404


@pytest.mark.timeout(120)
def test_previous_storage_the_connector_no_longer_has_is_dropped_from_the_listing(tmp_path: Path) -> None:
    # Once the legacy reap (or the retention reaper) has deleted a previous
    # destination, restic can no longer list it. While the connector still
    # has the storage the row reports the error; once it says the storage is
    # gone, the row disappears and the archived credentials go with it.
    agent_id = AgentId()
    paths = InstallationPaths(data_dir=tmp_path / "minds")
    password = "workspace-key"
    unreachable_store_url = f"rest:http://127.0.0.1:1/{FAKE_BACKUP_USER_SEGMENT}/{agent_id}/"
    write_canonical_env(paths, agent_id, f"RESTIC_REPOSITORY={unreachable_store_url}\nRESTIC_PASSWORD={password}\n")
    archive_canonical_env(paths, agent_id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    current_repo = str(tmp_path / "current-repo")
    restic_cli.init_repo(repository=current_repo, backend_env={}, password=password)
    write_canonical_env(paths, agent_id, f"RESTIC_REPOSITORY={current_repo}\nRESTIC_PASSWORD={password}\n")
    cli = make_fake_imbue_cloud_cli()
    cli.backup_repositories = [
        BackupRepositoryInfo(
            workspace_id=str(agent_id),
            repository_url=unreachable_store_url,
            used_bytes=1,
            created_at="2026-01-01T00:00:00+00:00",
        )
    ]

    def list_previous() -> tuple[PreviousBackupRepository, ...]:
        return _list_previous_repositories_safely(
            paths,
            agent_id,
            listing_timeout_seconds=3.0,
            parent_cg=None,
            cli=cli,
            account_email="a@example.com",
        )

    (still_there,) = list_previous()
    assert still_there.archive_id == "20260101T000000Z"
    assert still_there.snapshots_error is not None
    assert len(list_archived_envs(paths, agent_id)) == 1

    cli.backup_repositories = []
    assert list_previous() == ()
    assert list_archived_envs(paths, agent_id) == []


@pytest.mark.timeout(120)
def test_workspace_backups_limit_and_offset_page_the_newest_first_window(tmp_path: Path) -> None:
    # limit/offset trim the serialized window while snapshots_total keeps the
    # full count, so the full-history page can page without re-listing.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    repo = str(tmp_path / "repo")
    password = "workspace-key"
    restic_cli.init_repo(repository=repo, backend_env={}, password=password)
    write_canonical_env(
        InstallationPaths(data_dir=tmp_path / "minds"),
        agent_id,
        f"RESTIC_REPOSITORY={repo}\nRESTIC_PASSWORD={password}\n",
    )
    source = tmp_path / "data.txt"
    for i in range(3):
        source.write_text(f"content {i}")
        restic_backup_a_file(repo, password, source)

    all_times = [
        s["time"]
        for s in json.loads(client.get(f"/api/v1/workspaces/{agent_id}/backups", headers=_auth_header()).data)[
            "snapshots"
        ]
    ]

    first_page = json.loads(client.get(f"/api/v1/workspaces/{agent_id}/backups?limit=2", headers=_auth_header()).data)
    assert first_page["snapshots_total"] == 3
    assert [s["time"] for s in first_page["snapshots"]] == all_times[:2]

    second_page = json.loads(
        client.get(f"/api/v1/workspaces/{agent_id}/backups?limit=2&offset=2", headers=_auth_header()).data
    )
    assert second_page["snapshots_total"] == 3
    assert [s["time"] for s in second_page["snapshots"]] == all_times[2:]

    # limit=0 keeps the count but sends no rows (the badge/landing surfaces).
    none_page = json.loads(client.get(f"/api/v1/workspaces/{agent_id}/backups?limit=0", headers=_auth_header()).data)
    assert none_page["snapshots"] == []
    assert none_page["snapshots_total"] == 3


def test_workspace_backups_rejects_a_negative_or_malformed_limit_and_offset(tmp_path: Path) -> None:
    # Flask's `type=int` silently swallows garbage as the default, which would
    # make `?limit=abc` mean "all snapshots"; the route must parse strictly
    # and 400 instead.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    for query in ("limit=-1", "offset=-1", "limit=abc", "offset=abc", "limit=1.5"):
        response = client.get(f"/api/v1/workspaces/{agent_id}/backups?{query}", headers=_auth_header())
        assert response.status_code == 400, query
        assert "non-negative integers" in json.loads(response.data)["error"]


def test_workspaces_backups_stream_yields_one_ndjson_line_per_agent(tmp_path: Path) -> None:
    # The landing page's single streaming request: one NDJSON summary per named
    # workspace. Unconfigured workspaces degrade to an empty snapshot list.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.get(f"/api/v1/workspaces/backups?agent_id={agent_id}", headers=_auth_header())

    assert response.status_code == 200
    assert "ndjson" in response.headers.get("Content-Type", "")
    lines = [line for line in response.get_data(as_text=True).splitlines() if line.strip()]
    assert len(lines) == 1
    summary = json.loads(lines[0])
    assert summary["agent_id"] == str(agent_id)
    assert summary["snapshots"] == []
    assert summary["is_backing_up"] is False


def test_workspaces_backups_stream_streams_a_line_per_requested_agent(tmp_path: Path) -> None:
    # Two requested ids -> two NDJSON lines (even ids discovery doesn't know still
    # get a line, so every rendered row resolves off "Checking...").
    agent_id = AgentId()
    other_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.get(
        f"/api/v1/workspaces/backups?agent_id={agent_id}&agent_id={other_id}", headers=_auth_header()
    )

    assert response.status_code == 200
    lines = [json.loads(line) for line in response.get_data(as_text=True).splitlines() if line.strip()]
    assert {row["agent_id"] for row in lines} == {str(agent_id), str(other_id)}


def test_workspaces_backups_stream_route_is_not_shadowed_by_the_single_workspace_route(tmp_path: Path) -> None:
    # /workspaces/backups must reach the streaming batch endpoint, not the
    # /workspaces/<agent_id> route with agent_id="backups". With no agent_id
    # params the stream is empty NDJSON, not a single-workspace JSON object.
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.get("/api/v1/workspaces/backups", headers=_auth_header())

    assert response.status_code == 200
    assert "ndjson" in response.headers.get("Content-Type", "")
    assert response.get_data(as_text=True).strip() == ""


def test_workspaces_backups_stream_requires_auth(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())
    response = client.get("/api/v1/workspaces/backups")
    assert response.status_code == 401


def test_workspaces_backups_stream_fans_out_over_the_concurrency_group(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # With a concurrency group present the endpoint lists each workspace on its
    # own bounded worker thread; every requested id still gets exactly one line.
    agent_id = AgentId()
    other_id = AgentId()
    app = create_desktop_client(
        auth_store=FileAuthStore(data_directory=tmp_path / "auth"),
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={str(agent_id): {}}),
        http_client=None,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_api_key=_TEST_KEY,
        mngr_caller=RecordingMngrCaller(),
        root_concurrency_group=root_concurrency_group,
    )
    client = app.test_client()

    response = client.get(
        f"/api/v1/workspaces/backups?agent_id={agent_id}&agent_id={other_id}", headers=_auth_header()
    )

    assert response.status_code == 200
    lines = [json.loads(line) for line in response.get_data(as_text=True).splitlines() if line.strip()]
    assert {row["agent_id"] for row in lines} == {str(agent_id), str(other_id)}


def test_workspaces_backups_stream_degrades_non_agent_ids_without_failing_the_batch(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # The workspace list also renders create-attempt rows, whose ids are not
    # agent ids. One of them in the batched request must not 400 the whole
    # stream (that flipped every landing badge to "Backup status unknown"):
    # the bad id gets its own degraded line and the real workspace still
    # resolves normally.
    agent_id = AgentId()
    create_attempt_id = f"create-attempt-{uuid4().hex}"
    app = create_desktop_client(
        auth_store=FileAuthStore(data_directory=tmp_path / "auth"),
        backend_resolver=StaticBackendResolver(url_by_agent_and_service={str(agent_id): {}}),
        http_client=None,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_api_key=_TEST_KEY,
        mngr_caller=RecordingMngrCaller(),
        root_concurrency_group=root_concurrency_group,
    )
    client = app.test_client()

    response = client.get(
        f"/api/v1/workspaces/backups?agent_id={agent_id}&agent_id={create_attempt_id}", headers=_auth_header()
    )

    assert response.status_code == 200
    lines = [json.loads(line) for line in response.get_data(as_text=True).splitlines() if line.strip()]
    row_by_id = {row["agent_id"]: row for row in lines}
    assert set(row_by_id) == {str(agent_id), create_attempt_id}
    assert row_by_id[str(agent_id)]["error"] is None
    assert row_by_id[create_attempt_id]["error"] == "not a workspace agent id"


def test_workspaces_backups_stream_degrades_unresolved_rows_on_row_timeout() -> None:
    # A wedged worker must not silently end the stream: every requested row
    # still owed a line gets a degraded `error` summary, so the landing page
    # never leaves a badge stuck on "Checking..." (and never blanks it).
    resolved_id = AgentId()
    wedged_id = AgentId()
    result_queue: queue.Queue[dict[str, object]] = queue.Queue()
    result_queue.put(
        {"agent_id": str(resolved_id), "snapshots": [], "is_backing_up": False, "created_at": None, "error": None}
    )

    lines = [
        json.loads(line)
        for line in _drain_backup_summary_rows(
            result_queue,
            (str(resolved_id), str(wedged_id)),
            {str(resolved_id): None, str(wedged_id): "2026-07-01T00:00:00+00:00"},
            0.05,
        )
    ]

    assert [row["agent_id"] for row in lines] == [str(resolved_id), str(wedged_id)]
    assert lines[0]["error"] is None
    assert lines[1]["error"] == "backup status probe timed out"
    assert lines[1]["snapshots"] == []
    assert lines[1]["created_at"] == "2026-07-01T00:00:00+00:00"


def test_workspaces_backups_stream_emits_degraded_rows_when_workers_cannot_spawn(tmp_path: Path) -> None:
    # A concurrency group that refuses new threads (here: already exited) must
    # not kill the stream mid-generator: each requested agent still gets a
    # line, degraded with an error, instead of the response dying.
    agent_id = AgentId()
    other_id = AgentId()
    closed_group = ConcurrencyGroup(name=f"closed-{agent_id}")
    with closed_group:
        pass

    lines = [
        json.loads(line)
        for line in _stream_workspace_backup_summaries(
            InstallationPaths(data_dir=tmp_path / "minds"),
            (str(agent_id), str(other_id)),
            {},
            closed_group,
        )
    ]

    assert {row["agent_id"] for row in lines} == {str(agent_id), str(other_id)}
    for row in lines:
        assert row["snapshots"] == []
        assert row["error"] is not None
        assert "backup status probe failed" in row["error"]


def test_workspaces_backups_stream_without_a_concurrency_group_still_yields_one_line_per_agent(
    tmp_path: Path,
) -> None:
    # Minimal setups run the sequential fallback (no concurrency group); the
    # one-line-per-requested-agent guarantee must hold there too.
    agent_id = AgentId()
    other_id = AgentId()

    lines = [
        json.loads(line)
        for line in _stream_workspace_backup_summaries(
            InstallationPaths(data_dir=tmp_path / "minds"),
            (str(agent_id), str(other_id)),
            {str(agent_id): "2026-07-01T00:00:00+00:00", str(other_id): None},
            None,
        )
    ]

    assert [row["agent_id"] for row in lines] == [str(agent_id), str(other_id)]
    assert lines[0]["created_at"] == "2026-07-01T00:00:00+00:00"
    for row in lines:
        assert row["snapshots"] == []
        assert row["error"] is None


def test_workspaces_backups_stream_marks_probe_failures_with_an_error(tmp_path: Path) -> None:
    # A configured workspace whose repository cannot be listed must not stream
    # a clean empty summary (the badge would claim "No backups"); the line
    # carries the listing error so the badge shows "unknown" instead.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    write_canonical_env(
        InstallationPaths(data_dir=tmp_path / "minds"),
        agent_id,
        f"RESTIC_REPOSITORY={tmp_path / 'no-such-repo'}\nRESTIC_PASSWORD=workspace-key\n",
    )

    response = client.get(f"/api/v1/workspaces/backups?agent_id={agent_id}", headers=_auth_header())

    assert response.status_code == 200
    lines = [json.loads(line) for line in response.get_data(as_text=True).splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["agent_id"] == str(agent_id)
    assert lines[0]["snapshots"] == []
    assert lines[0]["error"] is not None


def test_create_workspace_without_agent_creator_returns_501(tmp_path: Path) -> None:
    # The default test client has no agent_creator wired, so create is unavailable.
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.post("/api/v1/workspaces", headers=_auth_header(), json={"git_url": "https://example/repo"})

    assert response.status_code == 501


def test_create_workspace_imbue_cloud_without_any_account_returns_signup_redirect(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # IMBUE_CLOUD with no account selected AND no accounts existing at all is the
    # no-account backstop: the route returns a 400 carrying the sign-up redirect
    # target so the create page navigates there (mirrors the old form's 303).
    client = _client_with_agent_creator(tmp_path, root_concurrency_group)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "IMBUE_CLOUD"},
    )

    assert response.status_code == 400
    assert json.loads(response.data)["redirect_url"] == "/auth/signup?return_to=%2Fcreate"


def test_create_workspace_imbue_cloud_with_account_unselected_returns_field_error(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # IMBUE_CLOUD with no account selected but accounts that DO exist must ask the
    # user to pick one (a field error on account_id), not redirect to sign-up.
    cli = _fake_sharing_cli()
    cli.add_account(user_id="11111111-1111-1111-1111-111111111111", email="owner@example.com")
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, session_store=store)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "IMBUE_CLOUD"},
    )

    assert response.status_code == 400
    body = json.loads(response.data)
    assert body["field"] == "account_id"
    assert "redirect_url" not in body


def test_create_workspace_on_a_connection_requires_the_connections_owner_to_be_selected(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """The selected account picks the providers on offer: a connection is usable only under its owner, and the
    create then carries that account (the association) and, for Modal, the region the form picked and the
    sandbox lifetime the request named."""
    owner_user_id = "11111111-1111-1111-1111-111111111111"
    cli = _fake_sharing_cli()
    cli.add_account(user_id=owner_user_id, email="owner@example.com")
    data_dir = tmp_path / "sessions"
    session_store = make_session_store_for_test(data_dir, cli=cli)
    connection_store = make_connection_store_for_test(data_dir, cli)
    paths = InstallationPaths(data_dir=data_dir)
    unlock_account_with_master_password_for_test(paths, owner_user_id)
    connection_id = add_modal_connection_for_test(connection_store, owner_user_id, "team modal")
    instance_name = provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        agent_creator=creator,
        session_store=session_store,
        connection_store=connection_store,
    )

    # No account selected: the local profile's providers are on offer, and this connection is not among them.
    refused = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "MODAL", "cloud_account": instance_name},
    )
    assert refused.status_code == 400
    assert json.loads(refused.data)["field"] == "cloud_account"

    accepted = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/repo",
            "launch_mode": "MODAL",
            "cloud_account": instance_name,
            "account_id": owner_user_id,
            "region": "eu-west",
            "modal_sandbox_timeout_seconds": 10710,
        },
    )
    assert accepted.status_code == 202, accepted.data
    assert creator._last_call is not None
    assert creator._last_call["cloud_account"] == instance_name
    assert creator._last_call["account_id"] == owner_user_id
    # Modal places per create, so the form's region rides through rather than a pin.
    assert creator._last_call["region"] == "eu-west"
    assert creator._last_call["modal_sandbox_timeout_seconds"] == 10710
    # The association seeds the record with the connection instance as its provider, not the account's
    # Imbue Cloud instance, and as an account-synced row (no hosting device).
    on_created = creator._last_call["on_created"]
    assert isinstance(on_created, CreateOnCreatedCallback) and on_created.base_callback is not None
    assert on_created.base_callback.provider_kind == instance_name
    assert on_created.base_callback.is_cloud_row is True


@pytest.mark.parametrize("selected_account_id", ["", "11111111-1111-1111-1111-111111111111"])
def test_create_workspace_on_a_local_profile_connection_is_accepted_under_any_account(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, selected_account_id: str
) -> None:
    """A this-device-only connection is a device provider, like docker: offered under every account and under none,
    and the selected account (if any) is still the workspace's association."""
    account_user_id = "11111111-1111-1111-1111-111111111111"
    cli = _fake_sharing_cli()
    cli.add_account(user_id=account_user_id, email="owner@example.com")
    data_dir = tmp_path / "sessions"
    session_store = make_session_store_for_test(data_dir, cli=cli)
    connection_store = make_connection_store_for_test(data_dir, cli)
    connection_id = add_modal_connection_for_test(connection_store, LOCAL_PROFILE_USER_ID, "device modal")
    instance_name = provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        agent_creator=creator,
        session_store=session_store,
        connection_store=connection_store,
        minds_config=_minds_config_with_master_password_declined(tmp_path, account_user_id),
    )

    accepted = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/repo",
            "launch_mode": "MODAL",
            "cloud_account": instance_name,
            "account_id": selected_account_id,
        },
    )

    assert accepted.status_code == 202, accepted.data
    assert creator._last_call is not None
    assert creator._last_call["cloud_account"] == instance_name
    assert creator._last_call["account_id"] == selected_account_id
    # A device provider's workspace is recorded as hosted here (not as an account-synced row).
    on_created = creator._last_call["on_created"]
    assert isinstance(on_created, CreateOnCreatedCallback)
    if selected_account_id:
        assert on_created.base_callback is not None
        assert on_created.base_callback.provider_kind == instance_name
        assert on_created.base_callback.is_cloud_row is False
    else:
        assert on_created.base_callback is None


def test_create_workspace_empty_git_url_returns_field_error(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # A missing repository URL is a field-level validation error so the create
    # page can render the message inline next to the git_url input.
    client = _client_with_agent_creator(tmp_path, root_concurrency_group)

    response = client.post("/api/v1/workspaces", headers=_auth_header(), json={"git_url": ""})

    assert response.status_code == 400
    body = json.loads(response.data)
    assert body["field"] == "git_url"
    assert body["error"]


def test_create_workspace_invalid_host_name_returns_field_error(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # A submitted name that normalizes to an empty slug (here all punctuation)
    # surfaces as a 400 keyed to the host_name field (rather than a deferred
    # FAILED on the creating page).
    client = _client_with_agent_creator(tmp_path, root_concurrency_group)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "host_name": "!!!"},
    )

    assert response.status_code == 400
    assert json.loads(response.data)["field"] == "host_name"


def test_create_workspace_without_an_account_auto_names_the_next_workspace_when_host_name_omitted(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # With no host_name and ``workspace`` already known, the route resolves the
    # next free automatic name ("Workspace 2") before handing off to the creator.
    existing_id = AgentId()
    resolver = make_resolver_with_data(
        make_agents_json(existing_id, labels={"is_primary": "true"}, host_name="workspace"),
    )
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, resolver=resolver, agent_creator=creator)

    response = client.post("/api/v1/workspaces", headers=_auth_header(), json={"git_url": "https://example/repo"})

    assert response.status_code == 202
    assert str(creator.last_call["host_name"]) == "workspace-2"
    assert creator.last_call["display_name"] == "Workspace 2"


# this tests: IF a workspace is created with no name under a signed-in account THEN: it is named for the first word of
# the account owner's name, numbered past the names its other workspaces hold
def test_create_workspace_under_an_account_names_it_for_the_owner(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    fake_cli = make_fake_imbue_cloud_cli()
    fake_cli.add_account(user_id="user-48213", email="someone-48213@example.com", display_name="Gleb Smith")
    resolver = make_resolver_with_data(
        make_agents_json(AgentId(), labels={"is_primary": "true"}, host_name="gleb-s-workspace"),
    )
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        resolver=resolver,
        agent_creator=creator,
        session_store=make_session_store_for_test(tmp_path / "sessions", cli=fake_cli),
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "account_id": "user-48213", "backup_provider": "CONFIGURE_LATER"},
    )

    assert response.status_code == 202
    assert str(creator.last_call["host_name"]) == "gleb-s-workspace-2"
    assert creator.last_call["display_name"] == "Gleb's Workspace 2"


def test_create_workspace_names_an_unnamed_create_after_the_configured_base(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """The base itself while it is free, numbered once a workspace holds it; a submitted name still wins."""
    existing_id = AgentId()
    crowded_resolver = make_resolver_with_data(
        make_agents_json(existing_id, labels={"is_primary": "true"}, host_name="studio-smoke-run-7"),
    )
    base = HostName("studio-smoke-run-7")
    free_creator = _make_recording_creator(tmp_path / "free", root_concurrency_group)
    free_client = _client_with_agent_creator(
        tmp_path / "free", root_concurrency_group, agent_creator=free_creator, configured_host_name_base=base
    )
    taken_creator = _make_recording_creator(tmp_path / "taken", root_concurrency_group)
    taken_client = _client_with_agent_creator(
        tmp_path / "taken",
        root_concurrency_group,
        resolver=crowded_resolver,
        agent_creator=taken_creator,
        configured_host_name_base=base,
    )
    body = {"git_url": "https://example/repo"}

    assert free_client.post("/api/v1/workspaces", headers=_auth_header(), json=body).status_code == 202
    assert str(free_creator.last_call["host_name"]) == "studio-smoke-run-7"
    assert taken_client.post("/api/v1/workspaces", headers=_auth_header(), json=body).status_code == 202
    assert str(taken_creator.last_call["host_name"]) == "studio-smoke-run-7-2"
    named = free_client.post("/api/v1/workspaces", headers=_auth_header(), json={**body, "host_name": "My Own"})
    assert named.status_code == 202
    assert str(free_creator.last_call["host_name"]) == "my-own"


def test_create_workspace_with_an_app_hands_the_creator_the_app_beside_the_template(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """The workspace is still created from ``git_url``; the app's repository and ref ride as their own two fields."""
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/template-repo",
            "branch": "minds-v9.9.9",
            "app_git_url": " https://github.com/example/todo-app-40117 ",
            "app_branch": "v1.4.0",
        },
    )

    assert response.status_code == 202
    assert creator.last_call["repo_source"] == "https://example/template-repo"
    assert creator.last_call["branch"] == "minds-v9.9.9"
    assert creator.last_call["app_source"] == AppSource(
        git_url="https://github.com/example/todo-app-40117", branch="v1.4.0"
    )


def test_create_workspace_without_an_app_hands_the_creator_none(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post("/api/v1/workspaces", headers=_auth_header(), json={"git_url": "https://example/repo"})

    assert response.status_code == 202
    assert creator.last_call["app_source"] is None


@pytest.mark.parametrize(
    ("app_fields", "field"),
    [
        ({"app_git_url": "git@github.com:example/todo-app.git"}, "app_git_url"),
        ({"app_git_url": "https://github.com/example/todo-app", "app_branch": "--upload-pack=x"}, "app_git_url"),
        ({"app_branch": "v1.4.0"}, "app_branch"),
    ],
)
def test_create_workspace_refuses_an_app_the_installer_may_not_be_handed(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, app_fields: dict[str, str], field: str
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces", headers=_auth_header(), json={"git_url": "https://example/repo", **app_fields}
    )

    assert response.status_code == 400
    assert json.loads(response.data)["field"] == field
    assert creator._last_call is None


def test_create_operation_status_reports_what_the_app_install_came_to(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """The workspace is done either way; the install's result rides beside it with a sentence and the installer's words."""
    create_attempt_id = CreateAttemptId()
    creator = _StatusReportingAgentCreator(
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        fixed_info=AgentCreateAttemptInfo(
            create_attempt_id=create_attempt_id,
            status=AgentCreateAttemptStatus.DONE,
            launch_mode=LaunchMode.DOCKER,
            redirect_url="/goto/agent-0123456789abcdef0123456789abcdef/",
            app_install=AppInstallOutcome(
                result=AppInstallResult.COLLISION, detail="skill todo-triage is already in the workspace"
            ),
        ),
    )
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.get(f"/api/v1/workspaces/operations/create/{create_attempt_id}", headers=_auth_header())

    body = json.loads(response.data)
    assert body["is_done"] is True
    assert body["app_install"] == {
        "result": "COLLISION",
        "message": "The app wasn't installed: something in the workspace already uses a name it needs.",
        "detail": "skill todo-triage is already in the workspace",
    }


def test_create_operation_status_says_an_installed_app_was_not_handed_to_the_first_chat(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    create_attempt_id = CreateAttemptId()
    creator = _StatusReportingAgentCreator(
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        fixed_info=AgentCreateAttemptInfo(
            create_attempt_id=create_attempt_id,
            status=AgentCreateAttemptStatus.DONE,
            launch_mode=LaunchMode.DOCKER,
            redirect_url="/goto/agent-0123456789abcdef0123456789abcdef/",
            app_install=AppInstallOutcome(
                result=AppInstallResult.INSTALLED,
                app_name="todo",
                detail="could not connect to the chat app at http://127.0.0.1:8010",
                first_chat_handover=FirstChatHandoverResult.UNREACHABLE,
            ),
        ),
    )
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.get(f"/api/v1/workspaces/operations/create/{create_attempt_id}", headers=_auth_header())

    body = json.loads(response.data)
    assert body["is_done"] is True
    assert body["app_install"] == {
        "result": "INSTALLED",
        "message": (
            "todo is installed, but its setup wasn't started in the workspace's chat: "
            "ask the agent there to set it up."
        ),
        "detail": "could not connect to the chat app at http://127.0.0.1:8010",
    }


def test_create_operation_status_names_the_install_step_while_it_runs(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    create_attempt_id = CreateAttemptId()
    creator = _StatusReportingAgentCreator(
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        fixed_info=AgentCreateAttemptInfo(
            create_attempt_id=create_attempt_id,
            status=AgentCreateAttemptStatus.INSTALLING_APP,
            launch_mode=LaunchMode.IMBUE_CLOUD,
        ),
    )
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.get(f"/api/v1/workspaces/operations/create/{create_attempt_id}", headers=_auth_header())

    body = json.loads(response.data)
    assert body["status"] == "INSTALLING_APP"
    assert body["status_text"] == "Installing the app"
    assert body["is_done"] is False
    assert body["app_install"] is None


def test_create_operation_status_includes_status_text(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # The create-operation status carries a human-readable status_text (the stage
    # caption the creating page renders), derived from status + launch_mode.
    create_attempt_id = CreateAttemptId()
    creator = _StatusReportingAgentCreator(
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        fixed_info=AgentCreateAttemptInfo(
            create_attempt_id=create_attempt_id,
            status=AgentCreateAttemptStatus.INITIALIZING,
            launch_mode=LaunchMode.DOCKER,
        ),
    )
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.get(f"/api/v1/workspaces/operations/create/{create_attempt_id}", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["kind"] == "create"
    assert body["status_text"] == status_text_for(
        str(AgentCreateAttemptStatus.INITIALIZING), launch_mode=LaunchMode.DOCKER
    )
    assert body["status_text"]
    # An in-flight (non-failed) create attempt carries no failure classification.
    assert body["error_kind"] is None


def test_create_operation_status_carries_error_kind_for_classified_failures(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # A failed create attempt whose error was classified (e.g. a private GitHub repo
    # the local git credentials cannot see) reports the machine-readable kind
    # alongside the error message; the creating page gates its static sign-in
    # guidance on it.
    create_attempt_id = CreateAttemptId()
    creator = _StatusReportingAgentCreator(
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        fixed_info=AgentCreateAttemptInfo(
            create_attempt_id=create_attempt_id,
            status=AgentCreateAttemptStatus.FAILED,
            launch_mode=LaunchMode.DOCKER,
            error="git clone failed:\nfatal: could not read Username for 'https://github.com'",
            error_kind=CreateAttemptErrorKind.GITHUB_AUTH_REQUIRED,
        ),
    )
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.get(f"/api/v1/workspaces/operations/create/{create_attempt_id}", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["status"] == "FAILED"
    assert body["error"]
    assert body["error_kind"] == "GITHUB_AUTH_REQUIRED"


def test_create_workspace_full_surface_returns_202_and_threads_fields(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # The full create field surface (color, explicit name, branch, ...) is
    # accepted: a 202 with an operation handle, and the fields are passed through
    # to the creator.
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/repo",
            "host_name": "my-mind",
            "branch": "main",
            "color": "#0b292b",
            "launch_mode": "DOCKER",
            # A stale ai_provider from an old client is silently ignored.
            "ai_provider": "SUBSCRIPTION",
            "backup_provider": "CONFIGURE_LATER",
            "runtime": "RUNSC",
        },
    )

    assert response.status_code == 202
    body = json.loads(response.data)
    assert body["kind"] == "create"
    assert body["operation_id"]
    assert str(creator.last_call["host_name"]) == "my-mind"
    assert str(creator.last_call["color"]) == "#0b292b"
    assert str(creator.last_call["branch"]) == "main"
    assert creator.last_call["docker_runtime"] == DockerRuntime.RUNSC


@pytest.mark.witnesses("machine-size.create-size-reaches-the-provider")
def test_create_workspace_threads_the_machine_size_the_mode_takes(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/repo",
            "launch_mode": "DOCKER",
            "cpu_count": 2,
            "memory_gb": 16,
            # A docker machine has no data disk to size; a stray value is dropped.
            "disk_gb": 500,
        },
    )

    assert response.status_code == 202
    assert creator.last_call["machine_size"] == MachineSizeSelection(cpu_count=2, memory_gb=16)


def test_create_workspace_passes_no_machine_size_for_a_mode_sized_another_way(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "VULTR", "cpu_count": 2, "memory_gb": 16},
    )

    assert response.status_code == 202
    assert creator.last_call["machine_size"] is None


def test_create_workspace_marks_the_machine_for_the_doorway_only_when_asked(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        agent_creator=creator,
        client_env_config=DOORWAY_OFFERING_CLIENT_ENV_CONFIG,
        latchkey_forward_supervisor=forward_supervisor_holding_the_doorway_package(tmp_path),
    )

    asked = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "VULTR", "use_doorway": True},
    )
    assert asked.status_code == 202
    assert creator.last_call["is_machine_on_doorway"] is True

    not_asked = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "VULTR"},
    )
    assert not_asked.status_code == 202
    assert creator.last_call["is_machine_on_doorway"] is False


def test_create_workspace_follows_the_envs_default_for_the_doorway_unless_it_says_otherwise(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        agent_creator=creator,
        client_env_config=DOORWAY_DEFAULT_CLIENT_ENV_CONFIG,
        latchkey_forward_supervisor=forward_supervisor_holding_the_doorway_package(tmp_path),
    )

    def is_created_on_doorway(body: dict[str, object]) -> object:
        response = client.post("/api/v1/workspaces", headers=_auth_header(), json=body)
        assert response.status_code == 202
        return creator.last_call["is_machine_on_doorway"]

    assert is_created_on_doorway({"git_url": "https://example/repo", "launch_mode": "VULTR"}) is True
    assert (
        is_created_on_doorway({"git_url": "https://example/repo", "launch_mode": "VULTR", "use_doorway": False})
        is False
    )
    # A workspace with no machine of its own has nothing to run the doorway on, and is created all the same.
    assert is_created_on_doorway({"git_url": "https://example/repo", "launch_mode": "DOCKER"}) is False


def test_create_workspace_on_an_env_with_the_default_and_an_app_with_no_package_uses_the_gateway(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        agent_creator=creator,
        client_env_config=DOORWAY_DEFAULT_CLIENT_ENV_CONFIG,
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "VULTR"},
    )

    assert response.status_code == 202
    assert creator.last_call["is_machine_on_doorway"] is False


def test_create_workspace_refuses_a_doorway_switch_that_is_not_a_boolean(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """A string is true to Python whatever it says, so "false" must not reach the handler as a switch."""
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        client_env_config=DOORWAY_OFFERING_CLIENT_ENV_CONFIG,
        latchkey_forward_supervisor=forward_supervisor_holding_the_doorway_package(tmp_path),
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "VULTR", "use_doorway": "false"},
    )

    assert response.status_code == 422
    errors = json.loads(response.data)["errors"]
    assert any(error["field"] == "use_doorway" for error in errors)


@pytest.mark.parametrize("launch_mode", ["DOCKER", "LIMA", "MODAL"])
def test_create_workspace_refuses_the_doorway_for_a_mode_with_no_machine_of_its_own(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    launch_mode: str,
) -> None:
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        client_env_config=DOORWAY_OFFERING_CLIENT_ENV_CONFIG,
        latchkey_forward_supervisor=forward_supervisor_holding_the_doorway_package(tmp_path),
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": launch_mode, "use_doorway": True},
    )

    assert response.status_code == 400
    assert response.get_json()["field"] == "use_doorway"
    assert "no machine of its own" in response.get_json()["error"]


@pytest.mark.parametrize(
    "client_env_config",
    [
        None,
        ClientEnvConfig(
            connector_url=AnyUrl("https://connector.plain.example"),
            litellm_proxy_url=AnyUrl("https://llm.plain.example"),
            is_doorway_offered=False,
        ),
    ],
)
def test_create_workspace_refuses_the_doorway_where_the_env_does_not_offer_it(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    client_env_config: ClientEnvConfig | None,
) -> None:
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        client_env_config=client_env_config,
        latchkey_forward_supervisor=forward_supervisor_holding_the_doorway_package(tmp_path),
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "VULTR", "use_doorway": True},
    )

    assert response.status_code == 400
    assert response.get_json()["field"] == "use_doorway"
    assert "not offered" in response.get_json()["error"]


@pytest.mark.parametrize(
    "latchkey_forward_supervisor",
    [None, LatchkeyForwardSupervisor(latchkey_directory=Path("/nonexistent/latchkey"))],
)
def test_create_workspace_refuses_the_doorway_in_an_app_that_has_no_installer_for_it(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    latchkey_forward_supervisor: LatchkeyForwardSupervisor | None,
) -> None:
    """A machine marked for the doorway by an app that cannot install it would run no gateway at all."""
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        client_env_config=DOORWAY_OFFERING_CLIENT_ENV_CONFIG,
        latchkey_forward_supervisor=latchkey_forward_supervisor,
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "VULTR", "use_doorway": True},
    )

    assert response.status_code == 400
    assert response.get_json()["field"] == "use_doorway"
    assert "no doorway installer" in response.get_json()["error"]


def test_create_workspace_threads_the_modal_sandbox_timeout_only_for_a_modal_create(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    dropped = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "DOCKER", "modal_sandbox_timeout_seconds": 10710},
    )
    assert dropped.status_code == 202
    assert creator.last_call["modal_sandbox_timeout_seconds"] is None

    below_one = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "DOCKER", "modal_sandbox_timeout_seconds": 0},
    )
    assert below_one.status_code == 422

    # Modal's 24h cap, less the provider's shutdown buffer: a longer sandbox would fail in the background create.
    above_the_cap = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "MODAL", "modal_sandbox_timeout_seconds": 86311},
    )
    assert above_the_cap.status_code == 422


def test_create_workspace_rejects_a_machine_size_below_one(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "launch_mode": "DOCKER", "cpu_count": 0},
    )

    assert response.status_code == 422


def test_timezone_returns_valid_iana_name_or_empty(tmp_path: Path) -> None:
    # The endpoint reports the machine's own timezone, so the value is
    # host-dependent: assert the contract (a loadable IANA name, or "" when
    # undeterminable) rather than a specific zone.
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.get("/api/v1/timezone", headers=_auth_header())

    assert response.status_code == 200
    tz_name = json.loads(response.data)["timezone"]
    assert isinstance(tz_name, str)
    if tz_name:
        ZoneInfo(tz_name)


def test_timezone_requires_auth(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.get("/api/v1/timezone")

    assert response.status_code == 401


def test_create_workspace_ignores_stale_ai_provider_field(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # The AI provider moved into the workspace's own sign-in modal. A stale
    # client still sending ai_provider (even a value that used to require an
    # API key) must be accepted -- the field is silently ignored.
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "ai_provider": "API_KEY"},
    )

    assert response.status_code == 202


def test_create_workspace_rejects_invalid_backup_provider(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # A malformed backup_provider is a structural (enum) failure, so spectree
    # rejects it up front with the uniform 422 contract, before any background
    # create attempt is started.
    client = _client_with_agent_creator(tmp_path, root_concurrency_group)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "backup_provider": "NOT_A_PROVIDER"},
    )

    assert response.status_code == 422
    errors = json.loads(response.data)["errors"]
    assert any(error["field"] == "backup_provider" for error in errors)


def test_create_workspace_rejects_imbue_cloud_backup_without_account(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # imbue_cloud *backups* (independent of the compute/AI provider) need an
    # account; without one the shared backup-request builder rejects it with a
    # 400 that mentions the account, before any background create attempt starts.
    client = _client_with_agent_creator(tmp_path, root_concurrency_group)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "backup_provider": "IMBUE_CLOUD"},
    )

    assert response.status_code == 400
    assert "account" in json.loads(response.data)["error"].lower()


def test_create_workspace_refuses_an_imbue_cloud_create_under_an_account_no_longer_signed_in(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # The window's account was signed out after the form loaded: refused here, on
    # the account field, rather than failing later in the background attempt.
    cli = _fake_sharing_cli()
    cli.add_account(user_id="11111111-1111-1111-1111-111111111111", email="owner@example.com")
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, session_store=store)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/repo",
            "launch_mode": "IMBUE_CLOUD",
            "account_id": "22222222-2222-2222-2222-222222222222",
        },
    )

    assert response.status_code == 400
    body = json.loads(response.data)
    assert body["field"] == "account_id"
    assert "isn't signed in any more" in body["error"]


def test_create_workspace_refuses_imbue_backups_under_an_account_no_longer_signed_in(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    cli = _fake_sharing_cli()
    cli.add_account(user_id="11111111-1111-1111-1111-111111111111", email="owner@example.com")
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, session_store=store)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/repo",
            "launch_mode": "DOCKER",
            "account_id": "22222222-2222-2222-2222-222222222222",
            "backup_provider": "IMBUE_CLOUD",
        },
    )

    assert response.status_code == 400
    body = json.loads(response.data)
    assert body["field"] == "account_id"
    assert "isn't signed in any more" in body["error"]


def test_create_workspace_on_this_computer_under_an_account_no_longer_signed_in_still_starts(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # Nothing in this create runs or backs up under the account, so its sign-out refuses nothing.
    cli = _fake_sharing_cli()
    cli.add_account(user_id="11111111-1111-1111-1111-111111111111", email="owner@example.com")
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, session_store=store)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/repo",
            "launch_mode": "DOCKER",
            "account_id": "22222222-2222-2222-2222-222222222222",
        },
    )

    assert response.status_code == 202


def test_destroy_unknown_workspace_returns_404(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())
    other_id = AgentId()

    response = client.post(f"/api/v1/workspaces/{other_id}/destroy", headers=_auth_header())

    assert response.status_code == 404
    assert json.loads(response.data)["code"] == "WORKSPACE_UNKNOWN"


class _ResolverOnAParseableHost(StaticBackendResolver):
    """Static resolver reporting a host id the lifecycle routes can parse.

    The interface default reports the ``"localhost"`` placeholder, which the
    destroy route refuses with a 409 before it gets anywhere near a teardown.
    """

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        return AgentDisplayInfo(agent_name=str(agent_id), host_id="host-" + "0" * 31 + "1")


def test_destroying_a_machine_keeps_the_app_from_starting_it_back_up(tmp_path: Path) -> None:
    """A destroy marks the machine, the same as a stop does.

    The interface dies within seconds of the destroy starting, and the probe
    loop reads that exactly as it reads a wedge -- so without the mark the
    unattended dispatch would run ``mngr start`` against a host being torn down.
    The mark goes on as an in-flight one, since the interface answers for the
    first seconds of a teardown and that 200 must not clear it.
    """
    agent_id = AgentId()
    tracker = SystemInterfaceHealthTracker()
    client = _build_client(
        tmp_path,
        _ResolverOnAParseableHost(url_by_agent_and_service={str(agent_id): {}}),
        mngr_binary=_write_fake_mngr(tmp_path / "bin"),
        system_interface_health_tracker=tracker,
    )

    response = client.post(f"/api/v1/workspaces/{agent_id}/destroy", headers=_auth_header())

    assert response.status_code == 202
    tracker.record_probe_success(agent_id)
    assert tracker.is_unattended_recovery_suppressed(agent_id) is True


# this tests: IF a workspace is destroyed that a failed create made and its owner kept THEN: the failed attempt's
# record goes with it, so its row is not listed again once the workspace is gone; another workspace's is kept
def test_destroying_a_workspace_forgets_the_failed_create_that_made_it(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    store = PendingCreateAttemptStore(records_dir=tmp_path / "pending")
    made_here, made_elsewhere = f"create-attempt-{uuid4().hex}", f"create-attempt-{uuid4().hex}"
    for create_attempt_id, made_agent_id in ((made_here, agent_id), (made_elsewhere, AgentId())):
        now = datetime.now(timezone.utc)
        store.write_record(
            PendingCreateAttemptRecord(
                create_attempt_id=create_attempt_id,
                state=PendingCreateAttemptState.IN_FLIGHT,
                provider_instance_name="docker",
                created_at=now,
                updated_at=now,
                request=PendingCreateAttemptRequest(
                    repo_source="https://example.com/repo.git", host_name="kept", launch_mode=LaunchMode.DOCKER
                ),
            )
        )
        store.mark_done(create_attempt_id, agent_id=str(made_agent_id), host_id="host-" + "0" * 31 + "1")
        store.mark_failed(create_attempt_id, error="did not take its settings", error_kind=None, log_tail=())
    client = _build_client(
        tmp_path,
        _ResolverOnAParseableHost(url_by_agent_and_service={str(agent_id): {}}),
        mngr_binary=_write_fake_mngr(tmp_path / "bin"),
        agent_creator=AgentCreator(
            paths=InstallationPaths(data_dir=tmp_path / "minds"),
            root_concurrency_group=root_concurrency_group,
            system_interface_health_tracker=SystemInterfaceHealthTracker(),
            pending_create_attempt_store=store,
        ),
    )

    response = client.post(f"/api/v1/workspaces/{agent_id}/destroy", headers=_auth_header())

    assert response.status_code == 202
    assert store.read_record(made_here) is None
    assert store.read_record(made_elsewhere) is not None


@pytest.mark.witnesses("remote-compatibility.newer-records-read-only", partial="covers the destroy API gate only")
def test_destroy_refuses_a_record_written_by_a_newer_app_version(tmp_path: Path) -> None:
    """The destroy route 409s with the update remedy when the workspace's record is too new.

    Seeded through a pull (as a newer client's server row arrives in real
    life), since the local write paths themselves refuse too-new records.
    """
    agent_id = AgentId()
    email = "user@example.com"
    cli = make_fake_imbue_cloud_cli()
    cli.sync_records_by_email[email] = {
        "host-too-new": {
            "host_id": "host-too-new",
            "agent_id": str(agent_id),
            "provider_kind": "lima",
            "state": "active",
            "revision": 1,
            "record_format": 2,
        }
    }
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    assert store.record_store is not None
    assert store.record_store.pull("user-1", email) is not None
    client = _build_client(
        tmp_path,
        _ResolverOnAParseableHost(url_by_agent_and_service={str(agent_id): {}}),
        mngr_binary=_write_fake_mngr(tmp_path / "bin"),
        session_store=store,
    )

    response = client.post(f"/api/v1/workspaces/{agent_id}/destroy", headers=_auth_header())

    assert response.status_code == 409
    assert json.loads(response.data)["error"] == RECORD_TOO_NEW_MESSAGE
    assert json.loads(response.data)["code"] == "RECORD_TOO_NEW"


def test_lifecycle_without_concurrency_group_returns_501(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.post(f"/api/v1/workspaces/{agent_id}/start", headers=_auth_header())

    assert response.status_code == 501


def test_stop_workspace_broadcasts_workspace_stopped_event(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A successful v1 stop broadcasts a one-shot ``workspace_stopped`` frame on ``/ui/ws``.

    The Electron shell closes any window still open to the workspace off this
    frame, rather than leaving it on an interface that is going away. What keeps
    the app from starting the machine straight back up is a separate thing --
    the health-tracker mark ``perform_mind_host_action`` applies before it runs
    the stop -- so this frame must not be read as that guard. The landing-page
    stop shares this route, so both stop paths emit through the one mechanism.
    """
    agent_id = AgentId()
    services_id = AgentId()
    resolver = _resolver_with_services_agent(agent_id, services_id)
    fake_mngr = _write_fake_mngr(tmp_path / "bin")
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        mngr_binary=fake_mngr,
        mngr_host_dir=tmp_path / "host",
    )
    client_queue = get_state(client.application).ui_channel_broadcaster.register()

    response = client.post(f"/api/v1/workspaces/{agent_id}/stop", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(client_queue.get_nowait() or "") == {"type": "workspace_stopped", "agent_id": str(agent_id)}


def test_start_workspace_does_not_broadcast_workspace_stopped(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Only the STOP action emits ``workspace_stopped``; a start emits nothing."""
    agent_id = AgentId()
    services_id = AgentId()
    resolver = _resolver_with_services_agent(agent_id, services_id)
    fake_mngr = _write_fake_mngr(tmp_path / "bin")
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        mngr_binary=fake_mngr,
        mngr_host_dir=tmp_path / "host",
    )
    client_queue = get_state(client.application).ui_channel_broadcaster.register()

    response = client.post(f"/api/v1/workspaces/{agent_id}/start", headers=_auth_header())

    assert response.status_code == 200
    assert client_queue.empty()


def test_start_its_provider_refused_answers_with_the_providers_own_reason(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A failed Start carries the provider's bare reason as ``provider_reason``, which the dialog leads with."""
    agent_id = AgentId()
    resolver = build_resolver_with_system_services(
        agent_id, AgentId(), workspace_certified_data={"labels": {"is_primary": "true"}}
    )
    reason = "Cannot connect to Docker daemon: connection refused"
    wrapped = str(ProviderUnavailableError(SYSTEM_SERVICES_PROVIDER_NAME, reason))
    provider_down_mngr = write_stub_mngr(tmp_path, "mngr", f"cat >&2 <<'MSG'\nError: {wrapped}\nMSG\nexit 1")
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        mngr_binary=provider_down_mngr,
        mngr_host_dir=tmp_path / "host",
    )

    response = client.post(f"/api/v1/workspaces/{agent_id}/start", headers=_auth_header())

    assert response.status_code == 502
    body = json.loads(response.data)
    assert body["provider_reason"] == reason
    assert wrapped in body["error"]


def test_workspace_refresh_broadcasts_to_every_ui_connection(tmp_path: Path) -> None:
    """The refresh route reaches every open window, keyed to the path agent id.

    This is the whole mechanism: the agent has no other way to reach the shell,
    so a frame that does not land on each registered ``/ui/ws`` connection
    means a window keeps rendering the pre-change interface.
    """
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    broadcaster = get_state(client.application).ui_channel_broadcaster
    first_queue = broadcaster.register()
    second_queue = broadcaster.register()

    # Exactly what default-workspace-template's ``system/scripts/refresh_workspace_view.py``
    # puts on the wire: an empty JSON object with a JSON content type. The route
    # declares no request model, so this pins that an empty body is accepted
    # rather than rejected as invalid.
    response = client.post(f"/api/v1/agents/{agent_id}/refresh", json={}, headers=_auth_header())

    assert response.status_code == 200
    expected = {"type": "workspace_refresh", "agent_id": str(agent_id), "loaded_before": None}
    assert json.loads(first_queue.get_nowait() or "") == expected
    assert json.loads(second_queue.get_nowait() or "") == expected


def test_workspace_refresh_succeeds_with_no_window_open(tmp_path: Path) -> None:
    """A closed workspace still answers ``ok``: the refresh is fire-and-forget.

    The caller is an agent mid-``update-self`` / ``update-app``; failing it
    because the user happens to have the window shut would turn a cosmetic
    no-op into a failed reveal.
    """
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.post(f"/api/v1/agents/{agent_id}/refresh", headers=_auth_header())

    assert response.status_code == 200
    assert response.get_json() == {"ok": True}


def _drain_refresh_frames(client_queue: "queue.Queue[str | None]") -> list[dict[str, Any]]:
    """Every ``workspace_refresh`` frame waiting on one ``/ui/ws`` connection.

    Filtered by type because the tracker transitions these tests drive also
    publish health frames onto the same channel.
    """
    return [frame for frame in drain_ui_channel_frames(client_queue) if frame["type"] == "workspace_refresh"]


def test_a_machine_coming_back_tells_every_window_to_rebuild_its_view(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A recovered machine broadcasts the same refresh an in-workspace agent can ask for.

    While the machine was down every window went on painting whatever it served
    -- an error page, or a half-loaded one -- and nothing about the recovery
    changes the content frame's URL, so that dead page would sit there until the
    user navigated away and back. The unattended start usually succeeds
    without ever raising a recovery card, so the card cannot be what covers this.
    """
    agent_id = AgentId()
    tracker = SystemInterfaceHealthTracker(stuck_threshold_seconds=0.0)
    client = _build_client(
        tmp_path,
        StaticBackendResolver(url_by_agent_and_service={str(agent_id): {}}),
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=tracker,
    )
    window_queue = get_state(client.application).ui_channel_broadcaster.register()

    # The app this client is (one with a concurrency group) also runs the
    # unattended dispatch off the same stuck edge, and its start would race
    # this test to the machine's health. Marked as deliberately stopped, which
    # is what production uses to keep that dispatch off a machine; the probe
    # success below clears the mark as it fires the recovery.
    tracker.suppress_unattended_recovery(agent_id)
    # An outage, then the machine answering again -- the only thing that ends one.
    tracker.record_failure(agent_id)
    tracker.record_probe_failure(agent_id)
    assert tracker.get_health(agent_id) == AgentHealth.STUCK
    tracker.record_probe_success(agent_id)

    assert _drain_refresh_frames(window_queue) == [
        {"type": "workspace_refresh", "agent_id": str(agent_id), "loaded_before": None}
    ]


def test_a_machine_that_never_went_down_does_not_refresh_windows(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Only the recovery edge refreshes: a probe success on a healthy machine is every probe.

    The probe loop reports success continuously for the machines it watches, so
    a refresh keyed on the probe rather than the edge would re-navigate every
    window every couple of seconds. The lap that has to stay quiet is the one
    where the tracker still holds a clean record (enrolled by a failure
    envelope, still HEALTHY); after that record is dropped there is nothing to
    compare and the lap is quiet either way.
    """
    agent_id = AgentId()
    tracker = SystemInterfaceHealthTracker(stuck_threshold_seconds=0.0)
    client = _build_client(
        tmp_path,
        StaticBackendResolver(url_by_agent_and_service={str(agent_id): {}}),
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=tracker,
    )
    window_queue = get_state(client.application).ui_channel_broadcaster.register()

    tracker.record_failure(agent_id)
    assert tracker.get_health(agent_id) == AgentHealth.HEALTHY
    tracker.record_probe_success(agent_id)
    tracker.record_probe_success(agent_id)

    assert _drain_refresh_frames(window_queue) == []


def test_operation_status_unknown_create_id_returns_404(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())
    create_attempt_id = CreateAttemptId()

    response = client.get(f"/api/v1/workspaces/operations/create/{create_attempt_id}", headers=_auth_header())

    assert response.status_code == 404


def test_operation_status_unknown_destroy_id_returns_404(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())
    other_id = AgentId()

    response = client.get(f"/api/v1/workspaces/operations/destroy/{other_id}", headers=_auth_header())

    assert response.status_code == 404


def test_establish_ssh_unknown_workspace_returns_404(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())
    other_id = AgentId()

    response = client.post(
        f"/api/v1/workspaces/{other_id}/ssh",
        headers=_auth_header(),
        json={"public_key": "ssh-ed25519 AAAA", "requester_workspace_id": "agent-x"},
    )

    assert response.status_code == 404


def test_establish_ssh_requires_bearer(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.post(f"/api/v1/workspaces/{agent_id}/ssh", json={})

    # Auth runs before validation, so an unauthenticated request with an invalid
    # body is rejected with 401 -- never a pre-auth 422 (which would leak that the
    # route exists and echo input back).
    assert response.status_code == 401


def test_establish_ssh_missing_fields_returns_422_with_field_errors(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    # An authenticated request with a structurally-invalid body (required fields
    # absent) gets the uniform 422 contract: one {field, message} per failure.
    response = client.post(f"/api/v1/workspaces/{agent_id}/ssh", headers=_auth_header(), json={})

    assert response.status_code == 422
    errors = json.loads(response.data)["errors"]
    failed_fields = {error["field"] for error in errors}
    assert failed_fields == {"public_key", "requester_workspace_id"}
    assert all(error["message"] for error in errors)


def _write_recording_fake_mngr(directory: Path, record_path: Path, changed_write_count: int = 0) -> str:
    """Fake ``mngr`` that records each invocation's argv, then exits 0.

    Args are NUL-delimited within an invocation and invocations are separated by
    a record-separator byte (0x1e), so args that legitimately contain newlines
    (the authorized_keys write script) round-trip intact.

    When invoked with ``--format json`` (the authorized_keys read), it emits a
    realistic ``mngr exec --format json`` envelope on stdout whose inner
    ``stdout`` is empty. This mirrors real ``mngr``: its default (human) output
    appends a ``Command succeeded on agent ...`` status line to stdout that the
    route must not write back, so the route reads in JSON and extracts the inner
    body. Other invocations (the write, which discards stdout) emit nothing.

    The first ``changed_write_count`` invocations that are not the read fail the
    way the guarded write script does when the file no longer matches the read
    it was composed from: exit 75 with ``AUTHORIZED_KEYS_CHANGED_SINCE_READ`` on
    stderr, which the envelope carries with ``success: false``. Every later
    write succeeds, so the route's re-read lands.
    """
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "mngr"
    rec = shlex.quote(str(record_path))
    changed_writes_seen = shlex.quote(str(directory / "changed_writes_seen"))
    envelope = json.dumps(
        {
            "results": [{"agent": "t", "stdout": "", "stderr": "", "success": True}],
            "failed_agents": [],
            "total_executed": 1,
            "total_failed": 0,
        }
    )
    # A command that exits non-zero stays in ``results`` with its stderr; ``failed_agents`` is for an exec that never ran.
    changed_envelope = json.dumps(
        {
            "results": [
                {
                    "agent": "t",
                    "stdout": "",
                    "stderr": f"{workspace_ssh.AUTHORIZED_KEYS_CHANGED_MARKER}\n",
                    "success": False,
                }
            ],
            "failed_agents": [],
            "total_executed": 1,
            "total_failed": 0,
        }
    )
    script.write_text(
        "#!/bin/sh\n"
        f'for a in "$@"; do printf \'%s\\0\' "$a" >> {rec}; done\n'
        f"printf '\\036' >> {rec}\n"
        'case "$3" in\n'
        "  cat*) ;;\n"
        "  *)\n"
        f"    seen=$(cat {changed_writes_seen} 2>/dev/null || echo 0)\n"
        f'    if [ "$seen" -lt {changed_write_count} ]; then\n'
        f"      echo $((seen + 1)) > {changed_writes_seen}\n"
        f"      printf '%s' {shlex.quote(changed_envelope)}\n"
        "      exit 1\n"
        "    fi\n"
        "    ;;\n"
        "esac\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = "json" ]; then\n'
        f"    printf '%s' {shlex.quote(envelope)}\n"
        "    exit 0\n"
        "  fi\n"
        "done\n"
        "exit 0\n"
    )
    script.chmod(0o755)
    return str(script)


def _recorded_mngr_invocations(record_path: Path) -> list[list[str]]:
    """Parse the file written by ``_write_recording_fake_mngr`` into a list of argvs."""
    raw = record_path.read_bytes().decode()
    return [[arg for arg in inv.split("\0") if arg != ""] for inv in raw.split("\x1e") if inv != ""]


def test_establish_ssh_passes_command_as_single_mngr_exec_arg(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The authorized_keys read/write must use mngr exec's single trailing COMMAND
    form (``mngr exec <agent> <command>``), never ``-- bash -c <script>``.

    ``mngr exec``'s CLI is ``mngr exec [AGENTS]... COMMAND``, so passing
    ``-- bash -c <script>`` makes ``bash``/``-c`` parse as extra agent names and
    the call errors on ``-c`` -- which 502'd the whole SSH grant. A routable
    (remote) target is used so the route returns a direct connection and the only
    mngr work is the read + write we are guarding.
    """
    target = AgentId()
    resolver = StaticBackendResolver(
        # makes the target a known workspace
        url_by_agent_and_service={str(target): {}},
        ssh_info_by_agent_id={
            str(target): RemoteSSHInfo(user="root", host="ssh.example.com", port=2222, key_path=Path("/k"))
        },
    )
    record_path = tmp_path / "mngr_argv.bin"
    fake_mngr = _write_recording_fake_mngr(tmp_path / "bin", record_path)
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group, mngr_binary=fake_mngr)

    response = client.post(
        f"/api/v1/workspaces/{target}/ssh",
        headers=_auth_header(),
        json={
            "public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5TESTKEYMATERIAL",
            "requester_workspace_id": str(AgentId()),
        },
    )
    assert response.status_code == 200, response.data

    invocations = _recorded_mngr_invocations(record_path)
    # Exactly the read then the write.
    assert len(invocations) == 2, invocations
    read_argv, write_argv = invocations
    # Read: `mngr exec <id> <cat command> --format json` -- the command is a
    # single COMMAND arg (never `-- bash -c <script>`), and JSON format keeps the
    # captured body to the command's own stdout (no human status line to write
    # back).
    assert read_argv[0] == "exec"
    assert read_argv[1] == str(target)
    assert read_argv[2] == "cat ~/.ssh/authorized_keys 2>/dev/null || true"
    assert read_argv[3:] == ["--format", "json"]
    assert "bash" not in read_argv and "-c" not in read_argv and "-lc" not in read_argv and "--" not in read_argv
    # Write: `mngr exec <id> <write script> --format json` -- like the read, the
    # command is a single COMMAND arg, and the only thing after it is the format
    # flag pair. Anything else positional here would be parsed as another agent
    # name; JSON format is what puts a failure somewhere the route can report it.
    assert write_argv[0] == "exec"
    assert write_argv[1] == str(target)
    assert write_argv[3:] == ["--format", "json"], f"write command must be a single arg, got {write_argv!r}"
    assert "bash" not in write_argv and "-c" not in write_argv and "-lc" not in write_argv and "--" not in write_argv
    # The write body is composed only from the parsed inner stdout: neither the
    # JSON envelope text nor any human-format status line may reach the file.
    write_script = write_argv[2]
    assert "authorized_keys" in write_script
    assert "Command succeeded" not in write_script
    assert '"results"' not in write_script


def test_establish_ssh_rereads_authorized_keys_when_the_guarded_write_finds_it_changed(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The write holds the file's lock and only lands on the body it was composed from; otherwise read again."""
    target = AgentId()
    resolver = StaticBackendResolver(
        url_by_agent_and_service={str(target): {}},
        ssh_info_by_agent_id={
            str(target): RemoteSSHInfo(user="root", host="ssh.example.com", port=2222, key_path=Path("/k"))
        },
    )
    record_path = tmp_path / "mngr_argv.bin"
    fake_mngr = _write_recording_fake_mngr(tmp_path / "bin", record_path, changed_write_count=1)
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group, mngr_binary=fake_mngr)

    response = client.post(
        f"/api/v1/workspaces/{target}/ssh",
        headers=_auth_header(),
        json={
            "public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5TESTKEYMATERIAL",
            "requester_workspace_id": str(AgentId()),
        },
    )
    assert response.status_code == 200, response.data

    commands = [invocation[2] for invocation in _recorded_mngr_invocations(record_path)]
    # read, write (refused: the file changed), read again, write (landed)
    assert [command.startswith("cat ") for command in commands] == [True, False, True, False]
    assert all(f"flock {workspace_ssh.AUTHORIZED_KEYS_LOCK_PATH} sh -c" in command for command in commands[1::2])


def test_establish_ssh_gives_up_when_authorized_keys_keeps_changing(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Every write finds the file changed: the route re-reads a bounded number of times, then answers 502."""
    target = AgentId()
    resolver = StaticBackendResolver(
        url_by_agent_and_service={str(target): {}},
        ssh_info_by_agent_id={
            str(target): RemoteSSHInfo(user="root", host="ssh.example.com", port=2222, key_path=Path("/k"))
        },
    )
    record_path = tmp_path / "mngr_argv.bin"
    fake_mngr = _write_recording_fake_mngr(
        tmp_path / "bin", record_path, changed_write_count=_SSH_GRANT_WRITE_ATTEMPTS + 1
    )
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group, mngr_binary=fake_mngr)

    response = client.post(
        f"/api/v1/workspaces/{target}/ssh",
        headers=_auth_header(),
        json={
            "public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5TESTKEYMATERIAL",
            "requester_workspace_id": str(AgentId()),
        },
    )
    assert response.status_code == 502, response.data
    assert "kept changing" in json.loads(response.data)["error"]

    commands = [invocation[2] for invocation in _recorded_mngr_invocations(record_path)]
    assert [command.startswith("cat ") for command in commands] == [True, False] * _SSH_GRANT_WRITE_ATTEMPTS


def test_operation_logs_unknown_create_id_returns_404(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())
    create_attempt_id = CreateAttemptId()

    response = client.get(f"/api/v1/workspaces/operations/create/{create_attempt_id}/logs", headers=_auth_header())

    assert response.status_code == 404


def test_operation_logs_unknown_destroy_id_returns_404(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())
    other_id = AgentId()

    response = client.get(f"/api/v1/workspaces/operations/destroy/{other_id}/logs", headers=_auth_header())

    assert response.status_code == 404


def test_operation_logs_requires_bearer(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.get(f"/api/v1/workspaces/operations/create/{CreateAttemptId()}/logs")

    assert response.status_code == 401


def _build_client(
    tmp_path: Path,
    resolver: BackendResolverInterface,
    *,
    root_concurrency_group: ConcurrencyGroup | None = None,
    mngr_binary: str = "mngr",
    mngr_host_dir: Path | None = None,
    imbue_cloud_cli: ImbueCloudCli | None = None,
    session_store: MultiAccountSessionStore | None = None,
    http_client: httpx2.Client | None = None,
    system_interface_health_tracker: SystemInterfaceHealthTracker | None = None,
    client_env_config: ClientEnvConfig | None = None,
    connection_store: ConnectionStore | None = None,
    provider_materializer: ProviderSettingsMaterializer | None = None,
    minds_config: MindsConfig | None = None,
    mngr_caller: MngrCaller | None = None,
    agent_creator: AgentCreator | None = None,
    account_settings_store: AccountSettingsStore | None = None,
    workspace_profile_writer: WorkspaceProfileWriter | None = None,
    shared_with_me_store: SharedWithMeStore | None = None,
    workspace_routes_client: WorkspaceRoutesClient | None = None,
    machine_operator: MachineOperator | None = None,
) -> FlaskClient:
    """Build a desktop-client test client with the /api/v1 surface and the given deps."""
    app = create_desktop_client(
        auth_store=FileAuthStore(data_directory=tmp_path / "auth"),
        backend_resolver=resolver,
        http_client=http_client,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_config=minds_config,
        minds_api_key=_TEST_KEY,
        root_concurrency_group=root_concurrency_group,
        agent_creator=agent_creator,
        mngr_binary=mngr_binary,
        mngr_host_dir=mngr_host_dir,
        imbue_cloud_cli=imbue_cloud_cli,
        session_store=session_store,
        connection_store=connection_store,
        provider_materializer=provider_materializer,
        system_interface_health_tracker=system_interface_health_tracker,
        mngr_caller=mngr_caller if mngr_caller is not None else RecordingMngrCaller(),
        client_env_config=client_env_config,
        account_settings_store=account_settings_store,
        workspace_profile_writer=workspace_profile_writer,
        shared_with_me_store=shared_with_me_store,
        workspace_routes_client=workspace_routes_client,
        machine_operator=machine_operator,
    )
    return app.test_client()


def _write_fake_mngr(directory: Path, exit_code: int = 0, calls_path: Path | None = None) -> str:
    """Write an executable fake ``mngr`` that always exits ``exit_code``; return its path.

    With ``calls_path``, each invocation appends its arguments to that file.
    """
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "mngr"
    record_call = f'echo "$@" >> {shlex.quote(str(calls_path))}\n' if calls_path is not None else ""
    script.write_text(f"#!/bin/sh\n{record_call}exit {exit_code}\n")
    script.chmod(0o755)
    return str(script)


class FakeSharingCli(FakeImbueCloudCli):
    """In-memory ``ImbueCloudCli`` double for the machine-sharing routes.

    Returns canned share data and records mutating calls, so the sharing
    status/enable/disable routes can be exercised without shelling out to
    ``mngr imbue_cloud``.
    """

    share: ShareCliInfo | None = None
    created_shares: list[str] = Field(default_factory=list)
    deleted_shares: list[str] = Field(default_factory=list)
    share_status_call_count: int = Field(default=0, description="How many times get_share_status was consulted")

    def get_share_status(self, *, account: str, host_id: str) -> ShareCliInfo | None:
        self.share_status_call_count += 1
        return self.share_as_the_connector_holds_it(account=account, host_id=host_id)

    def share_as_the_connector_holds_it(self, *, account: str, host_id: str) -> ShareCliInfo | None:
        if self.share is None:
            return None
        # The status document never carries the relay token (only create does).
        return ShareCliInfo(
            host_id=self.share.host_id,
            workspace_domain=self.share.workspace_domain,
            region=self.share.region,
            state=self.share.state,
            relay_endpoints=self.share.relay_endpoints,
            relay_token=None,
            last_tunnel_login_at=self.share.last_tunnel_login_at,
            cert_not_after=self.share.cert_not_after,
            needs_reshare=self.share.needs_reshare,
        )

    def create_share(
        self,
        *,
        account: str,
        host_id: str,
        entry_label: str | None = None,
        preferred_region: str | None = None,
        workspace_id: str | None = None,
    ) -> ShareCliInfo:
        self._raise_create_share_error_if_configured()
        self.created_shares.append(host_id)
        self.share = ShareCliInfo(
            host_id=host_id,
            workspace_domain=f"{host_id}.owner1234.us1.shares.example",
            region="us1",
            state="active",
            relay_endpoints=TEST_RELAY_ENDPOINTS,
            relay_token=SecretStr("relay-token-abc"),
        )
        return self.share

    def delete_share(self, *, account: str, host_id: str) -> None:
        self.deleted_shares.append(host_id)
        if self.share is not None:
            self.share = ShareCliInfo(
                host_id=self.share.host_id,
                workspace_domain=self.share.workspace_domain,
                region=self.share.region,
                state="inactive",
                relay_endpoints=self.share.relay_endpoints,
                relay_token=self.share.relay_token,
                last_tunnel_login_at=self.share.last_tunnel_login_at,
                cert_not_after=self.share.cert_not_after,
            )


def _associated_session_store(
    tmp_path: Path, cli: FakeSharingCli, agent_id: AgentId, *, user_id: str, email: str
) -> MultiAccountSessionStore:
    """Build a session store with one signed-in account that owns ``agent_id``."""
    cli.add_account(user_id=user_id, email=email)
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    store.associate_created_workspace(
        user_id=user_id,
        agent_id=str(agent_id),
        host_id=str(HostId.generate()),
        display_name="",
        color=None,
        is_cloud_row=False,
    )
    return store


def test_patch_workspace_color_success(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    fake_mngr = _write_fake_mngr(tmp_path / "bin")
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group, mngr_binary=fake_mngr)

    response = client.patch(f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"color": "#fff"})

    assert response.status_code == 200
    assert json.loads(response.data)["color"] == "#ffffff"
    # The optimistic local update is reflected in the resolver snapshot.
    assert resolver.get_workspace_color(agent_id) == "#ffffff"


def test_patch_workspace_color_shows_the_pick_before_the_label_write_and_reverts_when_it_fails(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id, labels={"is_primary": "true", "color": "#0b292b"}))
    colors_at_each_change: list[str | None] = []
    resolver.add_on_change_callback(lambda: colors_at_each_change.append(resolver.get_workspace_color(agent_id)))
    failing_mngr = _write_fake_mngr(tmp_path / "bin", exit_code=1)
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group, mngr_binary=failing_mngr)

    response = client.patch(f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"color": "#abcdef"})

    assert response.status_code == 502
    assert colors_at_each_change == ["#abcdef", "#0b292b"]
    assert resolver.get_workspace_color(agent_id) == "#0b292b"


def _timezone_program_answer(**overrides: object) -> MngrCallResult:
    return timezone_program_answer(
        **{
            "timezone": "Europe/Paris",
            "is_chosen_by_user": True,
            "container_timezone": "Europe/Paris",
            "set_outcome": "applied",
            **overrides,
        }
    )


def _timezone_client(tmp_path: Path, agent_id: AgentId, caller: RecordingMngrCaller) -> FlaskClient:
    return _build_client(tmp_path, make_resolver_with_data(make_agents_json(agent_id)), mngr_caller=caller)


def test_patch_workspace_timezone_applies_a_zone_the_user_chose(tmp_path: Path) -> None:
    agent_id = AgentId()
    caller = RecordingMngrCaller(result=_timezone_program_answer())

    response = _timezone_client(tmp_path, agent_id, caller).patch(
        f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"timezone": "Europe/Paris"}
    )

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["timezone"] == "Europe/Paris"
    assert body["is_timezone_chosen_by_user"] is True
    (argv,) = caller.calls
    assert argv[0] == "exec" and "--no-start" in argv
    assert "--set Europe/Paris --chosen-by-user;" in argv[2]


def test_patch_workspace_timezone_null_follows_this_computers_zone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    agent_id = AgentId()
    caller = RecordingMngrCaller(
        result=_timezone_program_answer(
            timezone="Asia/Tokyo", container_timezone="Asia/Tokyo", is_chosen_by_user=False
        )
    )

    response = _timezone_client(tmp_path, agent_id, caller).patch(
        f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"timezone": None}
    )

    assert response.status_code == 200
    assert json.loads(response.data)["is_timezone_chosen_by_user"] is False
    (argv,) = caller.calls
    assert "--set Asia/Tokyo;" in argv[2]


def test_patch_workspace_timezone_null_is_refused_when_this_computers_zone_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "Not/AZone")
    agent_id = AgentId()
    caller = RecordingMngrCaller(result=_timezone_program_answer())

    response = _timezone_client(tmp_path, agent_id, caller).patch(
        f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"timezone": None}
    )

    assert response.status_code == 409
    assert caller.calls == []


@pytest.mark.parametrize("zone", ["Mars/Olympus_Mons", "Europe", "../../etc/passwd"])
def test_patch_workspace_timezone_refuses_a_name_that_is_not_a_zone(tmp_path: Path, zone: str) -> None:
    agent_id = AgentId()
    caller = RecordingMngrCaller(result=_timezone_program_answer())

    response = _timezone_client(tmp_path, agent_id, caller).patch(
        f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"timezone": zone}
    )

    assert response.status_code == 400
    assert caller.calls == []


@pytest.mark.parametrize(
    ("result", "status_code"),
    [
        (_timezone_program_answer(set_outcome="unknown_zone", set_error="no such zone here"), 400),
        (_timezone_program_answer(set_outcome="failed", set_error="read-only /etc"), 502),
    ],
)
def test_patch_workspace_timezone_says_why_the_workspace_did_not_take_it(
    tmp_path: Path, result: MngrCallResult, status_code: int
) -> None:
    agent_id = AgentId()

    response = _timezone_client(tmp_path, agent_id, RecordingMngrCaller(result=result)).patch(
        f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"timezone": "Europe/Paris"}
    )

    assert response.status_code == status_code
    assert json.loads(response.data)["error"]


def test_patch_workspace_timezone_tells_the_user_to_start_an_unreachable_workspace(tmp_path: Path) -> None:
    agent_id = AgentId()

    response = _timezone_client(tmp_path, agent_id, RecordingMngrCaller(result=host_offline_exec_result())).patch(
        f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"timezone": "Europe/Paris"}
    )

    assert response.status_code == 409
    assert json.loads(response.data)["error"] == (
        "Could not reach the workspace to set its timezone: "
        "Host 'host-1' is offline and automatic starting is disabled. Start the workspace, then try again."
    )


def test_patch_workspace_timezone_unknown_workspace(tmp_path: Path) -> None:
    caller = RecordingMngrCaller(result=_timezone_program_answer())

    response = _timezone_client(tmp_path, AgentId(), caller).patch(
        f"/api/v1/workspaces/{AgentId()}", headers=_auth_header(), json={"timezone": "Europe/Paris"}
    )

    assert response.status_code == 404
    assert caller.calls == []


def _record_owning_session_store(
    tmp_path: Path, cli: FakeImbueCloudCli, agent_id: AgentId, resolver: BackendResolverInterface
) -> MultiAccountSessionStore:
    """A session store whose signed-in account holds the record of the workspace ``resolver`` discovers."""
    cli.add_account(user_id=_RECORD_OWNER_ID, email=_RECORD_OWNER_EMAIL)
    session_store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    session_store.associate_workspace(_RECORD_OWNER_ID, str(agent_id), resolver)
    return session_store


def test_patch_workspace_color_writes_the_color_to_the_workspaces_record(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id, host_name="my-ws"))
    cli = make_fake_imbue_cloud_cli()
    session_store = _record_owning_session_store(tmp_path, cli, agent_id, resolver)
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        mngr_binary=_write_fake_mngr(tmp_path / "bin"),
        session_store=session_store,
    )

    response = client.patch(f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"color": "#fff"})

    assert response.status_code == 200
    assert cli.sync_records_by_email[_RECORD_OWNER_EMAIL][str(agent_id)]["color"] == "#ffffff"


def test_rename_writes_the_display_name_to_the_workspaces_record_as_well_as_its_label(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The record is the truth for a workspace's name, so every other client shows the rename."""
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id, host_name="my-ws"))
    cli = make_fake_imbue_cloud_cli()
    session_store = _record_owning_session_store(tmp_path, cli, agent_id, resolver)
    assert cli.sync_records_by_email[_RECORD_OWNER_EMAIL][str(agent_id)]["display_name"] == "my-ws"
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        mngr_binary=_write_fake_mngr(tmp_path / "bin"),
        session_store=session_store,
    )

    # The name normalizes to the host name it has, so only the display name changes.
    response = client.post(f"/api/v1/workspaces/{agent_id}/rename", headers=_auth_header(), json={"name": "My Ws"})

    assert response.status_code == 200
    assert json.loads(response.data) == {"agent_id": str(agent_id), "name": "My Ws"}
    assert resolver.get_workspace_name(agent_id) == "My Ws"
    assert cli.sync_records_by_email[_RECORD_OWNER_EMAIL][str(agent_id)]["display_name"] == "My Ws"
    record_store = session_store.record_store
    assert record_store is not None
    assert record_store.label_correction_for(_RECORD_OWNER_ID, str(agent_id), resolver) is None


def test_rename_leaves_the_record_alone_when_the_label_cannot_be_written(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id, host_name="my-ws"))
    cli = make_fake_imbue_cloud_cli()
    session_store = _record_owning_session_store(tmp_path, cli, agent_id, resolver)
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        mngr_binary=_write_fake_mngr(tmp_path / "bin", exit_code=1),
        session_store=session_store,
    )

    response = client.post(f"/api/v1/workspaces/{agent_id}/rename", headers=_auth_header(), json={"name": "My Ws"})

    assert response.status_code == 502
    assert cli.sync_records_by_email[_RECORD_OWNER_EMAIL][str(agent_id)]["display_name"] == "my-ws"


def test_rename_is_refused_for_a_record_a_newer_app_wrote(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Such a record cannot be written, and a label renamed without it would say what no other client shows."""
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id, host_name="my-ws"))
    cli = make_fake_imbue_cloud_cli()
    session_store = _record_owning_session_store(tmp_path, cli, agent_id, resolver)
    record_store = session_store.record_store
    assert record_store is not None
    rewrite_record_as_a_newer_app(cli, record_store, _RECORD_OWNER_ID, _RECORD_OWNER_EMAIL, agent_id)
    mngr_calls_path = tmp_path / "mngr-calls.txt"
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        mngr_binary=_write_fake_mngr(tmp_path / "bin", calls_path=mngr_calls_path),
        session_store=session_store,
    )

    response = client.post(f"/api/v1/workspaces/{agent_id}/rename", headers=_auth_header(), json={"name": "My Ws"})

    assert response.status_code == 409
    assert json.loads(response.data)["code"] == "RECORD_TOO_NEW"
    assert resolver.get_workspace_name(agent_id) == "my-ws"
    assert not mngr_calls_path.exists()


def test_patch_workspace_color_invalid_hex(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.patch(f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"color": "not-a-color"})

    assert response.status_code == 400
    assert json.loads(response.data)["error"] == "invalid_hex"


def test_patch_workspace_color_not_primary(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())
    other_id = AgentId()

    response = client.patch(f"/api/v1/workspaces/{other_id}", headers=_auth_header(), json={"color": "#abcdef"})

    assert response.status_code == 404
    assert json.loads(response.data)["error"] == "not_primary"


def test_patch_workspace_color_host_unreachable_without_concurrency_group(tmp_path: Path) -> None:
    # A known workspace with no concurrency group wired cannot run mngr label.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver)

    response = client.patch(f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"color": "#abcdef"})

    assert response.status_code == 502
    assert json.loads(response.data)["error"] == "host_unreachable"


def test_patch_workspace_associate_account(tmp_path: Path) -> None:
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    cli = _fake_sharing_cli()
    user_id = "11111111-1111-1111-1111-111111111111"
    cli.add_account(user_id=user_id, email="owner@example.com")
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    client = _build_client(tmp_path, resolver, imbue_cloud_cli=cli, session_store=store)

    response = client.patch(f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"account_id": user_id})

    assert response.status_code == 200
    assert json.loads(response.data)["account_id"] == user_id
    account = store.get_account_for_workspace(str(agent_id))
    assert account is not None and str(account.email) == "owner@example.com"


def test_patch_workspace_disassociate_account_with_null(tmp_path: Path) -> None:
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    cli = _fake_sharing_cli()
    user_id = "22222222-2222-2222-2222-222222222222"
    store = _associated_session_store(tmp_path, cli, agent_id, user_id=user_id, email="owner@example.com")
    client = _build_client(tmp_path, resolver, imbue_cloud_cli=cli, session_store=store)

    response = client.patch(f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"account_id": None})

    assert response.status_code == 200
    assert json.loads(response.data)["account_id"] is None
    assert store.get_account_for_workspace(str(agent_id)) is None


def test_patch_workspace_associate_account_by_email(tmp_path: Path) -> None:
    # Associating by email (not just id) resolves to the signed-in account and
    # echoes the canonical id + email back -- this is what unblocks an agent that
    # only knows the user's email.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    cli = _fake_sharing_cli()
    user_id = "33333333-3333-3333-3333-333333333333"
    cli.add_account(user_id=user_id, email="owner@example.com")
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    client = _build_client(tmp_path, resolver, imbue_cloud_cli=cli, session_store=store)

    response = client.patch(
        f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"account_id": "owner@example.com"}
    )

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["account_id"] == user_id
    assert body["account_email"] == "owner@example.com"
    account = store.get_account_for_workspace(str(agent_id))
    assert account is not None and str(account.user_id) == user_id


def test_patch_workspace_associate_unknown_account_returns_404(tmp_path: Path) -> None:
    # A value matching no signed-in account is rejected (404) instead of being
    # silently accepted then garbage-collected.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    cli = _fake_sharing_cli()
    cli.add_account(user_id="44444444-4444-4444-4444-444444444444", email="owner@example.com")
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    client = _build_client(tmp_path, resolver, imbue_cloud_cli=cli, session_store=store)

    response = client.patch(
        f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"account_id": "nobody@example.com"}
    )

    assert response.status_code == 404
    assert store.get_account_for_workspace(str(agent_id)) is None


def test_get_workspace_surfaces_associated_account(tmp_path: Path) -> None:
    # After association the detail readout exposes account_id + account_email so a
    # caller can confirm it.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    cli = _fake_sharing_cli()
    user_id = "55555555-5555-5555-5555-555555555555"
    store = _associated_session_store(tmp_path, cli, agent_id, user_id=user_id, email="owner@example.com")
    client = _build_client(tmp_path, resolver, imbue_cloud_cli=cli, session_store=store)

    response = client.get(f"/api/v1/workspaces/{agent_id}", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["account_id"] == user_id
    assert body["account_email"] == "owner@example.com"


def test_patch_workspace_requires_bearer(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.patch(f"/api/v1/workspaces/{agent_id}", json={"color": "#fff"})

    assert response.status_code == 401


class _LeasedImbueCloudResolver(StaticBackendResolver):
    """Static resolver reporting every known agent as living on a leased imbue_cloud provider."""

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        return AgentDisplayInfo(
            agent_name=str(agent_id),
            host_id="host-leased",
            provider_name="imbue_cloud_alice-imbue-com",
        )


def test_patch_workspace_associate_leased_host_returns_403(tmp_path: Path) -> None:
    # A host leased from imbue_cloud is permanently bound to its leasing account,
    # so re-associating it to another account is rejected (the defense-in-depth
    # backstop to the disabled UI control).
    agent_id = AgentId()
    client = _build_client(tmp_path, _LeasedImbueCloudResolver(url_by_agent_and_service={}))

    response = client.patch(f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"account_id": "user-123"})

    assert response.status_code == 403
    assert "account-owned provider" in json.loads(response.data)["error"]


def test_patch_workspace_disassociate_leased_host_returns_403(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _build_client(tmp_path, _LeasedImbueCloudResolver(url_by_agent_and_service={}))

    response = client.patch(f"/api/v1/workspaces/{agent_id}", headers=_auth_header(), json={"account_id": None})

    assert response.status_code == 403
    assert "account-owned provider" in json.loads(response.data)["error"]


def _account_keybindings_url(agent_id: AgentId) -> str:
    return f"/api/v1/workspaces/{agent_id}/account-settings/keybindings"


_KEYBINDINGS_BODY = {"keybindings": {"chat": {"send-message": ["ctrl+enter"]}}}


def test_put_account_keybindings_requires_bearer(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.put(_account_keybindings_url(agent_id), json=_KEYBINDINGS_BODY)

    assert response.status_code == 401


def test_put_account_keybindings_unknown_workspace_returns_404(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.put(_account_keybindings_url(AgentId()), headers=_auth_header(), json=_KEYBINDINGS_BODY)

    assert response.status_code == 404


def test_put_account_keybindings_refuses_an_unassociated_workspace(tmp_path: Path) -> None:
    # A workspace with no association has no account to write to (spec section 9.2);
    # the device pseudo-account would never sync, so the write is refused outright.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    cli = _fake_sharing_cli()
    store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    settings_store = AccountSettingsStore(data_dir=tmp_path / "settings-data", cli=None)
    client = _build_client(
        tmp_path, resolver, imbue_cloud_cli=cli, session_store=store, account_settings_store=settings_store
    )

    response = client.put(_account_keybindings_url(agent_id), headers=_auth_header(), json=_KEYBINDINGS_BODY)

    assert response.status_code == 409
    assert "not associated" in json.loads(response.data)["error"]


def test_put_account_keybindings_refuses_a_non_canonical_chord(tmp_path: Path) -> None:
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    cli = _fake_sharing_cli()
    store = _associated_session_store(
        tmp_path, cli, agent_id, user_id="33333333-3333-3333-3333-333333333333", email="owner@example.com"
    )
    settings_store = AccountSettingsStore(data_dir=tmp_path / "settings-data", cli=None)
    client = _build_client(
        tmp_path, resolver, imbue_cloud_cli=cli, session_store=store, account_settings_store=settings_store
    )

    response = client.put(
        _account_keybindings_url(agent_id),
        headers=_auth_header(),
        json={"keybindings": {"chat": {"send-message": ["Ctrl+Enter"]}}},
    )

    assert response.status_code == 400
    assert "not a canonical chord" in json.loads(response.data)["error"]


def test_put_account_keybindings_applies_to_the_owning_account_and_marks_the_snapshot_stale(tmp_path: Path) -> None:
    agent_id = AgentId()
    user_id = "44444444-4444-4444-4444-444444444444"
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    cli = _fake_sharing_cli()
    store = _associated_session_store(tmp_path, cli, agent_id, user_id=user_id, email="owner@example.com")
    settings_store = AccountSettingsStore(data_dir=tmp_path / "settings-data", cli=None)
    hashes_dir = tmp_path / "workspace_profile_hashes"
    hashes_dir.mkdir(parents=True)
    (hashes_dir / str(agent_id)).write_text("stale-hash")
    profile_writer = WorkspaceProfileWriter(
        mngr_caller=RecordingMngrCaller(),
        backend_resolver=resolver,
        session_store=store,
        settings_store=settings_store,
        device_id="device-under-test",
        hashes_dir=hashes_dir,
    )
    client = _build_client(
        tmp_path,
        resolver,
        imbue_cloud_cli=cli,
        session_store=store,
        account_settings_store=settings_store,
        workspace_profile_writer=profile_writer,
    )

    response = client.put(_account_keybindings_url(agent_id), headers=_auth_header(), json=_KEYBINDINGS_BODY)

    assert response.status_code == 200
    answered = json.loads(response.data)
    assert answered["account_id"] == user_id
    assert answered["keybindings"] == {"chat": {"send-message": ["ctrl+enter"]}}
    # The value landed on the owning account's replica, marked for the next push...
    record = settings_store.get_record(user_id, "default")
    assert record is not None and record.is_dirty
    assert settings_store.read_settings(user_id).keybindings == {"chat": {"send-message": ("ctrl+enter",)}}
    # ...and the workspace's snapshot hash was dropped, so the next sync pass rewrites it.
    assert not (hashes_dir / str(agent_id)).exists()


def test_put_account_keybindings_refuses_a_too_new_settings_record(tmp_path: Path) -> None:
    agent_id = AgentId()
    user_id = "55555555-5555-5555-5555-555555555555"
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    cli = _fake_sharing_cli()
    store = _associated_session_store(tmp_path, cli, agent_id, user_id=user_id, email="owner@example.com")
    settings_store = AccountSettingsStore(data_dir=tmp_path / "settings-data", cli=None)
    settings_store.seed_if_absent(user_id, {"settings_format": 2})
    client = _build_client(
        tmp_path, resolver, imbue_cloud_cli=cli, session_store=store, account_settings_store=settings_store
    )

    response = client.put(_account_keybindings_url(agent_id), headers=_auth_header(), json=_KEYBINDINGS_BODY)

    assert response.status_code == 409
    assert "newer version" in json.loads(response.data)["error"]


def test_put_account_keybindings_refuses_a_settings_record_that_holds_a_value_its_setting_does_not_take(
    tmp_path: Path,
) -> None:
    agent_id = AgentId()
    user_id = "66666666-6666-6666-6666-666666666666"
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    cli = _fake_sharing_cli()
    store = _associated_session_store(tmp_path, cli, agent_id, user_id=user_id, email="owner@example.com")
    settings_store = AccountSettingsStore(data_dir=tmp_path / "settings-data", cli=None)
    settings_store.seed_if_absent(user_id, {"auto_update_prompt_decision": "maybe"})
    stored = settings_store.get_record(user_id, "default")
    client = _build_client(
        tmp_path, resolver, imbue_cloud_cli=cli, session_store=store, account_settings_store=settings_store
    )

    response = client.put(_account_keybindings_url(agent_id), headers=_auth_header(), json=_KEYBINDINGS_BODY)

    assert response.status_code == 409
    assert json.loads(response.data)["error"] == SETTINGS_UNREADABLE_SENTENCE
    assert settings_store.get_record(user_id, "default") == stored


def test_dismiss_destroy_operation_is_idempotent_noop(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.delete(f"/api/v1/workspaces/operations/destroy/{AgentId()}", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data) == {}


def test_dismiss_operation_requires_bearer(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.delete(f"/api/v1/workspaces/operations/destroy/{AgentId()}")

    assert response.status_code == 401


# Desktop running-workspaces / stop-hosts / state-container


def test_desktop_running_workspaces(tmp_path: Path) -> None:
    # The lone "local"-provider workspace is not on a shutdown-capable backend,
    # so no workspaces are reported as running, but the route returns the shape.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver)

    response = client.get("/api/v1/desktop/running-workspaces", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data) == {"running": []}


def test_desktop_stop_hosts_without_concurrency_group_returns_503(tmp_path: Path) -> None:
    client = _build_client(tmp_path, StaticBackendResolver(url_by_agent_and_service={}))

    response = client.post("/api/v1/desktop/stop-hosts", headers=_auth_header())

    assert response.status_code == 503


def test_desktop_stop_hosts_returns_still_running(tmp_path: Path, root_concurrency_group: ConcurrencyGroup) -> None:
    # No system-services sibling is resolvable for the lone workspace, so nothing
    # is stopped and the (empty) still-running set is returned.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)

    response = client.post(f"/api/v1/desktop/stop-hosts?agent_id={agent_id}", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data) == {"still_running": []}


def test_desktop_stop_state_container_without_concurrency_group(tmp_path: Path) -> None:
    client = _build_client(tmp_path, StaticBackendResolver(url_by_agent_and_service={}))

    response = client.post("/api/v1/desktop/state-container/stop", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data) == {"stopped": False}


def test_desktop_stop_state_container_no_profile_reports_not_stopped(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # With a mngr host dir that has no profile, no container can be resolved, so
    # the stop is a no-op (stopped=False) and never touches Docker.
    client = _build_client(
        tmp_path,
        StaticBackendResolver(url_by_agent_and_service={}),
        root_concurrency_group=root_concurrency_group,
        mngr_host_dir=tmp_path / "empty-host",
    )

    response = client.post("/api/v1/desktop/state-container/stop", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data) == {"stopped": False}


def test_desktop_running_workspaces_requires_bearer(tmp_path: Path) -> None:
    client = _build_client(tmp_path, StaticBackendResolver(url_by_agent_and_service={}))

    response = client.get("/api/v1/desktop/running-workspaces")

    assert response.status_code == 401


_TEST_HOST_ID = "host-00000000000000000000000000000000"
_TEST_CLIENT_ENV_CONFIG = ClientEnvConfig(
    connector_url=AnyUrl("https://connector.shares.example"),
    litellm_proxy_url=AnyUrl("https://llm.shares.example"),
)


def _sharing_client(
    tmp_path: Path,
    agent_id: AgentId,
    cli: FakeSharingCli,
    *,
    user_id: str = "33333333-3333-3333-3333-333333333333",
    email: str = "owner@example.com",
    service_logs: dict[str, str] | None = None,
    mngr_binary: str = "mngr",
    http_client: httpx2.Client | None = None,
    agent_labels: dict[str, str] | None = None,
    machine_operator: MachineOperator | None = None,
) -> FlaskClient:
    resolver = make_resolver_with_data(make_agents_json(agent_id, labels=agent_labels), service_logs=service_logs)
    store = _associated_session_store(tmp_path, cli, agent_id, user_id=user_id, email=email)
    return _build_client(
        tmp_path,
        resolver,
        imbue_cloud_cli=cli,
        session_store=store,
        mngr_binary=mngr_binary,
        http_client=http_client,
        client_env_config=_TEST_CLIENT_ENV_CONFIG,
        machine_operator=machine_operator,
    )


def _recording_machine_operator(tmp_path: Path) -> RecordingMachineOperator:
    """An operator that records each telling of a workspace's web access, for a route that has one sent."""
    return build_recording_machine_operator(
        FakeAccountsLatchkey(latchkey_directory=tmp_path / "latchkey", latchkey_binary="/nonexistent")
    )


def _fake_sharing_cli(**kwargs: Any) -> FakeSharingCli:
    return FakeSharingCli(connector_url=FAKE_CONNECTOR_URL, **kwargs)


def _recorded_mngr_calls(cli: FakeSharingCli) -> list[list[str]]:
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    return caller.calls


def _recorded_exec_commands(cli: FakeSharingCli) -> list[str]:
    """The shell command of every ``mngr exec`` the routes issued, in order."""
    return [call[2] for call in _recorded_mngr_calls(cli) if call and call[0] == "exec"]


# The readiness response's gateway fields when the workspace reported nothing.
_NO_GATEWAY_STATUS: dict[str, object] = {
    "gateway_state": None,
    "gateway_error": None,
    "gateway_is_support_needed": None,
    "gateway_failed_attempt_count": None,
    "gateway_next_retry_at": None,
}


class _GatewayStatusCaller(RecordingMngrCaller):
    """Recording caller answering the readiness poll's gateway-status read with a canned document."""

    status_json: str = Field(default="", description="The status.json content; '' plays the absent-file case")

    def call(
        self,
        argv: Sequence[str],
        timeout: float | None = None,
        env_overrides: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> MngrCallResult:
        result = super().call(argv, timeout=timeout, env_overrides=env_overrides, cwd=cwd)
        if any("share_gateway/status.json" in part for part in argv):
            envelope = {"results": [{"agent": argv[1], "stdout": self.status_json, "stderr": "", "success": True}]}
            return MngrCallResult(returncode=0, stdout=json.dumps(envelope))
        return result


def _active_share(host_id: str = _TEST_HOST_ID) -> ShareCliInfo:
    return ShareCliInfo(
        host_id=host_id,
        workspace_domain=f"{host_id}.owner1234.us1.shares.example",
        region="us1",
        state="active",
        relay_endpoints=TEST_RELAY_ENDPOINTS,
    )


def _unreachable_link_sharing_client(tmp_path: Path, caller: _GatewayStatusCaller) -> FlaskClient:
    """A client for an active share whose link does not answer, so the readiness poll asks ``caller``'s gateway."""
    agent_id = AgentId()

    def _handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route to host")

    return _sharing_client(
        tmp_path,
        agent_id,
        _fake_sharing_cli(share=_active_share(), mngr_caller=caller),
        http_client=httpx2.Client(transport=httpx2.MockTransport(_handler)),
        service_logs={
            str(agent_id): make_service_log("system_interface", "http://localhost:8000", "system_interface-shl1")
        },
    )


def test_machine_sharing_status_disabled_when_no_share(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _sharing_client(tmp_path, agent_id, _fake_sharing_cli())

    response = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is False
    assert body["url"] is None


def test_machine_sharing_status_lists_the_grants_of_an_unpublished_machine(tmp_path: Path) -> None:
    agent_id = AgentId()
    grants_toml = '[workspace]\nemails = ["viewer@example.com"]\nemail_domains = ["partner.org"]\n'
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path, grants_stdout=grants_toml))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.get(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is False
    assert body["url"] is None
    assert body["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    assert body["grants"]["workspace"]["email_domains"] == ["partner.org"]
    # Unpublished: nothing is pushed, so the panel has nothing to learn about invitations.
    assert body["invitation_outcomes"] is None
    assert cli.pushed_grants_documents == []


def test_machine_sharing_status_enabled(tmp_path: Path) -> None:
    agent_id = AgentId()
    grants_toml = '[workspace]\nemails = ["viewer@example.com"]\nemail_domains = []\n'
    cli = _fake_sharing_cli(
        share=_active_share(),
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True, grants_stdout=grants_toml),
        invitation_outcomes_to_return=[
            InvitationOutcomeCliEntry(
                kind="email", value="viewer@example.com", app="system_interface", outcome="invited"
            )
        ],
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is True
    assert body["workspace_domain"] == f"{_TEST_HOST_ID}.owner1234.us1.shares.example"
    assert body["url"] == f"https://{_TEST_HOST_ID}.owner1234.us1.shares.example/"
    # The grants document survives the exec envelope round trip.
    assert body["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    # One connector call: the push, which answered the share and the outcomes.
    assert cli.share_status_call_count == 0
    assert len(cli.pushed_grants_documents) == 1
    assert body["grants_synced"] is True
    assert [(entry["value"], entry["outcome"]) for entry in body["invitation_outcomes"]] == [
        ("viewer@example.com", "invited")
    ]


def test_machine_sharing_status_repairs_a_share_left_on_a_retired_content_domain(tmp_path: Path) -> None:
    # Opening the share panel is what moves a share the connector flags
    # needs_reshare: the read re-shares (the connector mints the new domain),
    # rewrites share.env only, and reports the old domain once so the panel
    # can say the address moved.
    agent_id = AgentId()
    stale_domain = f"{_TEST_HOST_ID}.owner1234.us1.retired.example"
    grants_toml = '[workspace]\nemails = ["viewer@example.com"]\nemail_domains = []\n'
    cli = _fake_sharing_cli(
        share=ShareCliInfo(
            host_id=_TEST_HOST_ID,
            workspace_domain=stale_domain,
            region="us1",
            state="active",
            relay_endpoints=TEST_RELAY_ENDPOINTS,
            needs_reshare=True,
        ),
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True, grants_stdout=grants_toml),
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.get(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())

    assert response.status_code == 200, response.data
    body = json.loads(response.data)
    assert body["enabled"] is True
    assert body["migrated_domain_from"] == stale_domain
    assert body["workspace_domain"] == f"{_TEST_HOST_ID}.owner1234.us1.shares.example"
    assert body["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    assert cli.created_shares == [_TEST_HOST_ID]
    exec_commands = [call[2] for call in _recorded_mngr_calls(cli) if call and call[0] == "exec"]
    assert len(exec_commands) == 2
    assert "data/.secrets/share.env" in exec_commands[1]
    assert "share_grants.toml" not in exec_commands[1]
    # The moved share is current now: the next read is a plain status read.
    again = json.loads(client.get(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header()).data)
    assert again["migrated_domain_from"] is None
    assert cli.created_shares == [_TEST_HOST_ID]


def test_machine_sharing_status_reports_a_failed_domain_move_as_an_error(tmp_path: Path) -> None:
    agent_id = AgentId()
    stale_share = ShareCliInfo(
        host_id=_TEST_HOST_ID,
        workspace_domain=f"{_TEST_HOST_ID}.owner1234.us1.retired.example",
        region="us1",
        state="active",
        relay_endpoints=TEST_RELAY_ENDPOINTS,
        needs_reshare=True,
    )
    cli = _fake_sharing_cli(
        share=stale_share,
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True),
        create_share_error_to_raise=ImbueCloudCliError("connector refused"),
    )
    client = _sharing_client(tmp_path, agent_id, cli)
    # The readiness poll's cached lookup from before the move was attempted.
    state = get_state(client.application)
    state.active_share_cache.put(_TEST_HOST_ID, stale_share)

    response = client.get(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())

    assert response.status_code == 502
    body = json.loads(response.data)
    # The connector's words ride for the details; the reason is what the panel words its sentence from.
    assert "connector refused" in body["error"]
    assert body["reason"] == "CONNECTOR_FAILED"
    # The connector create may have moved the share before the failure, so
    # the poll must not keep serving the old domain from its cache.
    assert state.active_share_cache.get(_TEST_HOST_ID) is None


def test_machine_sharing_status_reports_unknown_grants_when_the_read_fails(tmp_path: Path) -> None:
    # A shared machine whose grants exec never lands must report grants: null
    # (unknown), not an empty policy: the pane would otherwise render every
    # grantee as revoked and let an edit replace a policy nobody ever saw.
    agent_id = AgentId()
    cli = _fake_sharing_cli(share=_active_share())
    caller = cli.mngr_caller
    assert isinstance(caller, RecordingMngrCaller)
    caller.result = MngrCallResult(returncode=1, stderr="agent offline")
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is True
    assert body["grants"] is None


def _share_probe_caller(
    tmp_path: Path, *, is_gateway_present: bool = True, is_share_env_present: bool = False, grants_stdout: str = ""
) -> WorkspaceDirectoryMngrCaller:
    """A workspace, played by a directory under ``tmp_path``, holding the given share files.

    Every exec runs its real script there, so a flow that writes and then reads again sees what it wrote.
    ``grants_stdout`` is the grants document ('' plays the absent-document case).
    """
    return make_share_workspace(
        tmp_path / f"workspace-{uuid4().hex}",
        is_gateway_present=is_gateway_present,
        grants_toml_text=grants_stdout or None,
        share_env_text="export SHARE_WORKSPACE_DOMAIN=host.owner1234.us1.shares.example\n"
        if is_share_env_present
        else None,
    )


def test_machine_sharing_status_reports_a_malformed_document_as_an_empty_one(tmp_path: Path) -> None:
    # ``grants: null`` is kept for a read that never landed, which is a
    # different thing.
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        share=_active_share(),
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True, grants_stdout="not toml [["),
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is True
    assert body["grants"] == {"workspace": {"users": [], "emails": [], "email_domains": []}, "services": {}}


def test_machine_sharing_put_replaces_a_malformed_grants_document(tmp_path: Path) -> None:
    # A document nothing can parse must never wedge a machine.
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        share=_active_share(),
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True, grants_stdout="not toml [["),
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/machines/{_TEST_HOST_ID}/sharing",
        headers=_auth_header(),
        json={"workspace": {"emails": ["viewer@example.com"]}},
    )

    assert response.status_code == 200, response.data
    assert json.loads(response.data)["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    assert any("printf" in command for command in _recorded_exec_commands(cli))


def test_machine_sharing_put_refuses_a_bad_document_before_creating_a_share(tmp_path: Path) -> None:
    # One operation, so a refusal leaves a never-published machine exactly as
    # it was.
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/machines/{_TEST_HOST_ID}/sharing",
        headers=_auth_header(),
        json={"workspace": {"email_domains": ["gmail.com"]}},
    )

    assert response.status_code == 400
    assert json.loads(response.data)["error"] == "grant_refused"
    assert cli.created_shares == []
    # The single exec is the read that decides which entries are new.
    assert len(_recorded_exec_commands(cli)) == 1
    assert not any("printf" in command for command in _recorded_exec_commands(cli))


def test_machine_sharing_put_enables_and_injects_materials(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/machines/{_TEST_HOST_ID}/sharing",
        headers=_auth_header(),
        json={"workspace": {"emails": ["viewer@example.com"], "email_domains": ["example.com"]}},
    )

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is True
    assert body["url"] == f"https://{_TEST_HOST_ID}.owner1234.us1.shares.example/"
    assert body["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    assert cli.created_shares == [_TEST_HOST_ID]
    # The grants + share.env writes ride over the recording mngr caller in a
    # single combined exec.
    recorded = _recorded_mngr_calls(cli)
    assert any("share_grants.toml" in " ".join(argv) for argv in recorded)
    assert any("share.env" in " ".join(argv) for argv in recorded)
    assert not any("owner_email" in " ".join(argv) for argv in recorded)


def test_machine_sharing_put_publishes_with_a_document_that_grants_nobody(tmp_path: Path) -> None:
    # Publishing admits nobody by itself, so an empty document is ordinary.
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/machines/{_TEST_HOST_ID}/sharing",
        headers=_auth_header(),
        json={"workspace": {"emails": [], "email_domains": []}},
    )

    assert response.status_code == 200, response.data
    body = json.loads(response.data)
    assert body["enabled"] is True
    assert body["grants"] == {"workspace": {"users": [], "emails": [], "email_domains": []}, "services": {}}
    assert cli.created_shares == [_TEST_HOST_ID]
    empty_toml = render_grants_toml({"users": [], "emails": [], "email_domains": []}, {})
    write_command = next(command for command in _recorded_exec_commands(cli) if "printf" in command)
    assert base64.b64encode(empty_toml.encode()).decode("ascii") in write_command


def test_machine_sharing_put_with_user_grants_pushes_them_once_and_reports_the_identities_it_answered(
    tmp_path: Path,
) -> None:
    # A user-id grant is written into the grants file and pushed once; the
    # connector mirrors it into the share's grantee index and the owner's
    # contacts itself, and answers the grantee's record, so the desktop
    # launches nothing else. Neither mirror affects who may visit.
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        mngr_caller=_share_probe_caller(tmp_path),
        identities_to_return=[UserIdentityCliInfo(user_id="user-2", email="carol@example.com", display_name="Carol")],
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/machines/{_TEST_HOST_ID}/sharing",
        headers=_auth_header(),
        json={"workspace": {"users": ["user-2"], "emails": ["viewer@example.com"], "email_domains": []}},
    )

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["grants"]["workspace"]["users"] == ["user-2"]
    # No identity cache in this app, and still a name: the push answered it.
    assert body["identities"] == {
        "user-2": {
            "user_id": "user-2",
            "email": "carol@example.com",
            "display_name": "Carol",
            "profile_picture_url": None,
        }
    }
    ((_account, pushed_host_id, pushed),) = cli.pushed_grants_documents
    assert pushed_host_id == _TEST_HOST_ID
    assert pushed["workspace"]["users"] == ["user-2"]
    recorded = _recorded_mngr_calls(cli)
    assert not any("set-grantees" in argv or "contacts" in argv or "users" in argv for argv in recorded)
    # The grants write (not the probe, which also names the file) runs under
    # the lock every in-container grants writer takes.
    locked_writes = [argv for argv in recorded if "flock data/.secrets/share_grants.toml.lock" in " ".join(argv)]
    assert len(locked_writes) == 1


def test_machine_sharing_status_reports_the_share_target_labels(tmp_path: Path) -> None:
    # The share panel builds every link as https://<label>.<domain>/ (the bare
    # domain does not route), so the document carries the label per share
    # target: the shell and the apps (system apps included), never internal services.
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        share=_active_share(), mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True)
    )
    client = _sharing_client(
        tmp_path,
        agent_id,
        cli,
        service_logs={
            str(agent_id): make_service_log("system_interface", "http://localhost:8000", "system_interface-shl1")
            + make_service_log("web", "http://localhost:8001", "web-w3b1")
            + make_service_log("terminal", "http://localhost:8002", "terminal-t3rm")
            + make_service_log("terminal-pty", "http://localhost:8003", "terminal-pty-p7y")
        },
    )

    response = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data)["service_labels"] == {
        "system_interface": "system_interface-shl1",
        "web": "web-w3b1",
        "terminal": "terminal-t3rm",
    }


def test_machine_sharing_status_reports_no_labels_before_the_registrations_arrive(tmp_path: Path) -> None:
    # Right after app start the workspace's service registrations have not
    # reached this client yet: the document says so (no labels) instead of
    # letting a client guess a link from the bare domain.
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        share=_active_share(), mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True)
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is True
    assert body["service_labels"] == {}


def test_machine_sharing_put_reports_the_share_target_labels(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(
        tmp_path,
        agent_id,
        cli,
        service_logs={
            str(agent_id): make_service_log("system_interface", "http://localhost:8000", "system_interface-shl1")
        },
    )

    response = client.put(
        f"/api/v1/machines/{_TEST_HOST_ID}/sharing",
        headers=_auth_header(),
        json={"workspace": {"emails": ["viewer@example.com"], "email_domains": []}},
    )

    assert response.status_code == 200
    assert json.loads(response.data)["service_labels"] == {"system_interface": "system_interface-shl1"}


def test_machine_sharing_put_on_active_share_updates_grants_without_rotation(tmp_path: Path) -> None:
    agent_id = AgentId()
    # The probe reports materials present with no existing document, so the
    # guard sees nothing to protect and the grants-only path runs.
    cli = _fake_sharing_cli(
        share=_active_share(), mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True)
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/machines/{_TEST_HOST_ID}/sharing",
        headers=_auth_header(),
        json={"workspace": {"emails": ["viewer@example.com"]}},
    )

    assert response.status_code == 200
    assert cli.created_shares == []
    recorded = _recorded_mngr_calls(cli)
    assert any("share_grants.toml" in " ".join(argv) for argv in recorded)
    assert not any("share.env" in " ".join(argv) and "printf" in " ".join(argv) for argv in recorded)


def test_machine_sharing_put_reprovisions_an_active_share_whose_materials_are_missing(tmp_path: Path) -> None:
    """A publish that failed between the connector create and the injection must be repairable.

    The connector then reports the share "active" while the workspace has no
    relay token, so a grants-only update could never bring the tunnel up.
    Publishing again has to take the full provisioning path (the connector
    reuses the share row and rotates the token) and inject the materials.
    """
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        share=_active_share(), mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=False)
    )
    operator = _recording_machine_operator(tmp_path)
    client = _sharing_client(tmp_path, agent_id, cli, machine_operator=operator)

    response = client.put(
        f"/api/v1/machines/{_TEST_HOST_ID}/sharing",
        headers=_auth_header(),
        json={"workspace": {"emails": ["viewer@example.com"]}},
    )

    assert response.status_code == 200
    assert cli.created_shares == [_TEST_HOST_ID]
    assert operator.web_access_calls == [(str(agent_id), True)]
    recorded = _recorded_mngr_calls(cli)
    assert any("share_grants.toml" in " ".join(argv) for argv in recorded)
    assert any("share.env" in " ".join(argv) and "printf" in " ".join(argv) for argv in recorded)


def test_workspace_sharing_put_publishes_a_workspace_that_grants_nobody(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    operator = _recording_machine_operator(tmp_path)
    client = _sharing_client(tmp_path, agent_id, cli, machine_operator=operator)

    response = client.put(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is True
    assert body["grants"] == {"workspace": {"users": [], "emails": [], "email_domains": []}, "services": {}}
    assert cli.created_shares == [_TEST_HOST_ID]
    # The signed listener of the workspace's doorway is opened with the publish.
    assert operator.web_access_calls == [(str(agent_id), True)]
    # The gateway refuses every request when it cannot read a document, so a
    # publish leaves an empty one behind for it rather than none at all.
    recorded = _recorded_mngr_calls(cli)
    assert any("share_grants.toml" in " ".join(argv) and "printf" in " ".join(argv) for argv in recorded)


def test_workspace_sharing_put_keeps_the_grants_the_workspace_already_holds(tmp_path: Path) -> None:
    agent_id = AgentId()
    grants_toml = '[workspace]\nemails = ["viewer@example.com"]\nemail_domains = []\n'
    workspace = _share_probe_caller(tmp_path, grants_stdout=grants_toml)
    cli = _fake_sharing_cli(mngr_caller=workspace)
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is True
    assert body["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    assert any(is_share_env_written_by(command) for command in _recorded_exec_commands(cli))
    assert (workspace.work_dir / "data" / ".secrets" / "share_grants.toml").read_text() == grants_toml


def test_workspace_sharing_grants_put_saves_while_unpublished_and_publishes_nothing(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": ["viewer@example.com"], "email_domains": ["example.com"]}}},
    )

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is False
    assert body["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    assert body["grants"]["workspace"]["email_domains"] == ["example.com"]
    assert cli.created_shares == []
    recorded = _recorded_mngr_calls(cli)
    # Exactly one write, under the lock every in-container grants writer takes,
    # and nothing that would publish the workspace.
    locked_writes = [argv for argv in recorded if "flock data/.secrets/share_grants.toml.lock" in " ".join(argv)]
    assert len(locked_writes) == 1
    assert not any(is_share_env_written_by(command) for command in _recorded_exec_commands(cli))


def test_workspace_sharing_grants_put_on_a_published_workspace_keeps_its_link(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        share=_active_share(), mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True)
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": ["viewer@example.com"]}}},
    )

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is True
    assert body["url"] == f"https://{_TEST_HOST_ID}.owner1234.us1.shares.example/"
    assert body["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    # A grants save never rotates the token or restarts the tunnel.
    assert cli.created_shares == []
    assert not any(is_share_env_written_by(command) for command in _recorded_exec_commands(cli))


@pytest.mark.parametrize("body", [{}, {"grants": None}])
def test_workspace_sharing_grants_put_rejects_a_body_carrying_no_document(
    tmp_path: Path, body: dict[str, object]
) -> None:
    # The route's model owns this: a missing or null document is a 422 from the
    # request schema, never a handler that parses None and 500s.
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(f"/api/v1/workspace-sharing/{agent_id}/grants", headers=_auth_header(), json=body)

    assert response.status_code == 422
    # The handler never ran, so the workspace was never touched.
    assert _recorded_exec_commands(cli) == []


def test_workspace_sharing_grants_put_names_every_entry_it_refuses(tmp_path: Path) -> None:
    # 400 with every refused entry named, so the panel can mark the rows a
    # client which skipped the same checks would have created.
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={
            "grants": {
                "workspace": {"emails": ["nope", "owner@example.com"], "email_domains": ["gmail.com"]},
                "services": {"notes": {"email_domains": ["also not a domain"]}},
            }
        },
    )

    assert response.status_code == 400
    assert json.loads(response.data) == {
        "error": "grant_refused",
        "refusals": [
            {"scope": "workspace", "kind": "email", "value": "nope", "message": "nope is not an email address."},
            {
                "scope": "workspace",
                "kind": "email",
                "value": "owner@example.com",
                "message": "owner@example.com is your own address.",
            },
            {
                "scope": "workspace",
                "kind": "email_domain",
                "value": "gmail.com",
                "message": "gmail.com cannot be granted permissions because it is a public email provider.",
            },
            {
                "scope": "notes",
                "kind": "email_domain",
                "value": "also not a domain",
                "message": "also not a domain is not a domain.",
            },
        ],
    }
    # A refused document never reaches the workspace: the one exec is the read
    # that tells the save which entries are new, and nothing is written.
    assert len(_recorded_exec_commands(cli)) == 1
    assert not any("printf" in command for command in _recorded_exec_commands(cli))


def test_workspace_sharing_grants_put_keeps_an_entry_the_document_already_carries(tmp_path: Path) -> None:
    # The create form seeds the owner's own address, so a save that resends
    # that row must land: the rules apply to what a save adds, not to what is
    # already in force.
    agent_id = AgentId()
    stored = '[workspace]\nemails = ["owner@example.com"]\nemail_domains = []\n'
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path, grants_stdout=stored))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": ["owner@example.com", "friend@example.com"]}}},
    )

    assert response.status_code == 200, response.data
    assert json.loads(response.data)["grants"]["workspace"]["emails"] == ["owner@example.com", "friend@example.com"]
    assert any("printf" in command for command in _recorded_exec_commands(cli))


def test_workspace_sharing_grants_put_refuses_the_granters_own_address_when_it_is_new(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": ["owner@example.com"]}}},
    )

    assert response.status_code == 400
    assert json.loads(response.data)["refusals"] == [
        {
            "scope": "workspace",
            "kind": "email",
            "value": "owner@example.com",
            "message": "owner@example.com is your own address.",
        }
    ]


def test_workspace_sharing_grants_put_adds_someone_beside_a_stored_malformed_entry(tmp_path: Path) -> None:
    # An entry an older panel wrote must not lock the list: it can be kept or
    # removed, and it never blocks granting someone else.
    agent_id = AgentId()
    stored = '[workspace]\nemails = ["not-an-address"]\nemail_domains = ["gmail.com"]\n'
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path, grants_stdout=stored))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={
            "grants": {
                "workspace": {"emails": ["not-an-address", "friend@example.com"], "email_domains": ["gmail.com"]}
            }
        },
    )

    assert response.status_code == 200, response.data
    assert json.loads(response.data)["grants"]["workspace"]["emails"] == ["not-an-address", "friend@example.com"]


def test_workspace_sharing_grants_put_replaces_a_malformed_document(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path, grants_stdout="not toml [["))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": ["viewer@example.com"]}}},
    )

    assert response.status_code == 200, response.data
    assert json.loads(response.data)["grants"]["workspace"]["emails"] == ["viewer@example.com"]


def test_workspace_sharing_grants_put_stores_the_normalized_entries(tmp_path: Path) -> None:
    # What the file holds is what was checked, and what the gateway compares a
    # visitor's address against: trimmed, lowercased, no leading "@".
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": [" Viewer@Example.COM "], "email_domains": ["@Example.COM"]}}},
    )

    assert response.status_code == 200, response.data
    grants = json.loads(response.data)["grants"]["workspace"]
    assert grants["emails"] == ["viewer@example.com"]
    assert grants["email_domains"] == ["example.com"]
    # The file carries the normalized entries, not what was typed.
    normalized_toml = render_grants_toml(
        {"users": [], "emails": ["viewer@example.com"], "email_domains": ["example.com"]}, {}
    )
    write_command = next(command for command in _recorded_exec_commands(cli) if "printf" in command)
    assert base64.b64encode(normalized_toml.encode()).decode("ascii") in write_command


def test_workspace_sharing_delete_keeps_the_grants_in_its_document(tmp_path: Path) -> None:
    agent_id = AgentId()
    grants_toml = '[workspace]\nemails = ["viewer@example.com"]\nemail_domains = []\n'
    cli = _fake_sharing_cli(
        share=_active_share(),
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True, grants_stdout=grants_toml),
    )
    operator = _recording_machine_operator(tmp_path)
    client = _sharing_client(tmp_path, agent_id, cli, machine_operator=operator)

    response = client.delete(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is False
    assert body["url"] is None
    assert operator.web_access_calls == [(str(agent_id), False)]
    # The list survives unpublishing, so the panel can keep showing it.
    assert body["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    assert cli.deleted_shares == [_TEST_HOST_ID]
    clear_commands = [command for command in _recorded_exec_commands(cli) if share_files_removed_by(command)]
    assert len(clear_commands) == 1
    assert share_files_removed_by(clear_commands[0]) == (
        "data/.secrets/share.env",
        "data/.state/share_gateway/status.json",
    )


def test_machine_sharing_put_surfaces_connector_errors(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        create_share_error_to_raise=ImbueCloudCliError("shares create failed (exit 1)"),
        mngr_caller=_share_probe_caller(tmp_path),
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/machines/{_TEST_HOST_ID}/sharing",
        headers=_auth_header(),
        json={"workspace": {"emails": ["viewer@example.com"]}},
    )

    assert response.status_code == 502
    assert "Could not publish this workspace" in json.loads(response.data)["error"]


def _share_quota_refusal(message: str, limit: float, current: float) -> ImbueCloudQuotaExceededCliError:
    refusal = ImbueCloudQuotaExceededCliError(message)
    refusal.limit = limit
    refusal.current = current
    return refusal


def test_workspace_sharing_put_answers_a_full_share_quota_with_a_structured_code(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        create_share_error_to_raise=_share_quota_refusal(
            "shares create: Shared workspace limit reached (50 of 50).", limit=50, current=50
        ),
        mngr_caller=_share_probe_caller(tmp_path),
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())

    assert response.status_code == 403, response.data
    body = json.loads(response.data)
    assert body["code"] == "quota_exceeded"
    assert body["shared_workspaces_path"] == "/workspaces/shared"
    # The panel words its own sentence from the reason and the counts.
    assert (body["reason"], body["limit"], body["current"]) == ("SHARE_LIMIT_REACHED", 50, 50)
    assert "Shared workspace limit reached (50 of 50)" in body["error"]


def test_workspace_sharing_put_answers_a_guest_account_without_the_shared_workspaces_page(
    tmp_path: Path,
) -> None:
    """A guest is refused with the quota shape and a zero cap, but no freed slot would let it share."""
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        create_share_error_to_raise=_share_quota_refusal(
            "shares create: This account is on the waitlist.", limit=0, current=0
        ),
        mngr_caller=_share_probe_caller(tmp_path),
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())

    body = json.loads(response.data)
    assert response.status_code == 502, response.data
    assert body["reason"] == "WAITLISTED"
    assert "shared_workspaces_path" not in body
    assert "code" not in body


def test_machine_sharing_delete_disables(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(share=_active_share())
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.delete(f"/api/v1/machines/{_TEST_HOST_ID}/sharing", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data)["enabled"] is False
    assert cli.deleted_shares == [_TEST_HOST_ID]
    recorded = _recorded_mngr_calls(cli)
    assert any("rm -f" in " ".join(argv) for argv in recorded)


def test_machine_sharing_delete_is_idempotent(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli()
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.delete(f"/api/v1/machines/{_TEST_HOST_ID}/sharing", headers=_auth_header())

    assert response.status_code == 200
    assert cli.deleted_shares == []


def test_machine_sharing_requires_bearer(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing")

    assert response.status_code == 401


def test_machine_sharing_readiness_ready_when_shell_label_origin_answers(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(share=_active_share())
    probed_hosts: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        probed_hosts.append(request.url.host)
        return httpx2.Response(302, headers={"location": "https://accounts.example/share/authorize"})

    http_client = httpx2.Client(transport=httpx2.MockTransport(_handler), follow_redirects=False)
    # The shell's label must be known for readiness -- the probe hits the shell's
    # label origin, not the bare machine domain (which does not route on a share).
    client = _sharing_client(
        tmp_path,
        agent_id,
        cli,
        http_client=http_client,
        service_logs={
            str(agent_id): make_service_log("system_interface", "http://localhost:8000", "system_interface-shl1")
        },
    )

    response = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing/readiness", headers=_auth_header())

    assert response.status_code == 200
    # The labels ride the poll so a share panel opened before they were known
    # can build the link from the same value the probe used.
    assert json.loads(response.data) == {
        "ready": True,
        "cert_not_after": None,
        "last_tunnel_login_at": None,
        "service_labels": {"system_interface": "system_interface-shl1"},
        **_NO_GATEWAY_STATUS,
    }
    # It probed the shell LABEL origin, never the bare machine domain.
    assert probed_hosts == [f"system_interface-shl1.{_active_share().workspace_domain}"]


def test_workspace_sharing_saved_link_outlives_the_app_and_is_forgotten_when_cleared(tmp_path: Path) -> None:
    agent_id = AgentId()
    url = f"/api/v1/workspace-sharing/{agent_id}/saved-link"
    link = {"url": "https://m.relay.example/", "service_labels": {"system_interface": "shell-r4nd"}}
    first_run = _build_client(tmp_path, make_resolver_with_data(make_agents_json(agent_id)))
    kept = first_run.put(url, headers=_auth_header(), json={"link": link})
    assert kept.status_code == 200, kept.data

    # A later launch over the same data directory, which has asked nobody anything yet.
    next_run = _build_client(tmp_path, make_resolver_with_data(make_agents_json(agent_id)))
    assert json.loads(next_run.get(url, headers=_auth_header()).data) == {"link": link}

    cleared = next_run.put(url, headers=_auth_header(), json={"link": None})
    assert cleared.status_code == 200, cleared.data
    final_run = _build_client(tmp_path, make_resolver_with_data(make_agents_json(agent_id)))
    assert json.loads(final_run.get(url, headers=_auth_header()).data) == {"link": None}


def test_workspace_sharing_local_get_answers_from_the_workspace_alone_without_asking_imbue_cloud(
    tmp_path: Path,
) -> None:
    agent_id = AgentId()
    grants_toml = '[workspace]\nemails = ["viewer@example.com"]\nemail_domains = []\n'
    cli = _fake_sharing_cli(
        share=_active_share(),
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True, grants_stdout=grants_toml),
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.get(f"/api/v1/workspace-sharing/{agent_id}/local", headers=_auth_header())

    assert response.status_code == 200, response.data
    body = json.loads(response.data)
    assert body["is_connector_pending"] is True
    # The workspace holds share materials and its own grants document.
    assert body["enabled"] is True
    assert body["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    # Only Imbue Cloud can name the share's domain, and it has not been asked in this run.
    assert body["url"] is None
    assert body["workspace_domain"] is None
    assert body["grants_synced"] is None
    assert body["invitation_outcomes"] is None
    assert cli.share_status_call_count == 0
    assert cli.pushed_grants_documents == []


def test_workspace_sharing_local_get_builds_the_link_from_the_domain_imbue_cloud_named_earlier(
    tmp_path: Path,
) -> None:
    agent_id = AgentId()
    share = _active_share()
    cli = _fake_sharing_cli(share=share, mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True))
    cli.known_share_domains.remember(_TEST_HOST_ID, share)
    client = _sharing_client(tmp_path, agent_id, cli)

    body = json.loads(client.get(f"/api/v1/workspace-sharing/{agent_id}/local", headers=_auth_header()).data)

    assert body["enabled"] is True
    assert body["url"] == f"https://{share.workspace_domain}/"
    assert body["is_connector_pending"] is True


def test_workspace_sharing_local_get_shows_no_link_for_a_workspace_holding_no_share_materials(
    tmp_path: Path,
) -> None:
    # A domain remembered from before the workspace was unpublished must not come back as a link.
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=False))
    cli.known_share_domains.remember(_TEST_HOST_ID, _active_share())
    client = _sharing_client(tmp_path, agent_id, cli)

    body = json.loads(client.get(f"/api/v1/workspace-sharing/{agent_id}/local", headers=_auth_header()).data)

    assert body["enabled"] is False
    assert body["url"] is None
    assert body["is_connector_pending"] is True


def test_workspace_sharing_local_get_answers_unknown_grants_when_the_workspace_cannot_be_read(
    tmp_path: Path,
) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        mngr_caller=RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="the workspace is stopped"))
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.get(f"/api/v1/workspace-sharing/{agent_id}/local", headers=_auth_header())

    assert response.status_code == 200, response.data
    body = json.loads(response.data)
    assert body["grants"] is None
    assert body["is_connector_pending"] is True


def test_workspace_sharing_get_is_never_marked_as_waiting_on_imbue_cloud(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        share=_active_share(), mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True)
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    body = json.loads(client.get(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header()).data)

    assert body["is_connector_pending"] is False


def test_workspace_sharing_get_records_the_catalog_spans_under_its_request_span(
    tmp_path: Path, profile_writer_path: Path
) -> None:
    agent_id = AgentId()
    grants_toml = '[workspace]\nemails = ["viewer@example.com"]\nemail_domains = []\n'
    cli = _fake_sharing_cli(
        share=_active_share(),
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True, grants_stdout=grants_toml),
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.get(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())

    assert response.status_code == 200
    events = flushed_trace_events(profile_writer_path)
    [request_span] = trace_spans_named(events, "GET /api/v1/workspace-sharing/<workspace_id>")
    [get_sharing_span] = trace_spans_named(events, "sharing.get_sharing")
    [probe_span] = trace_spans_named(events, "sharing.probe_share_state")
    [resolve_span] = trace_spans_named(events, "sharing.resolve_identities")
    assert get_sharing_span["args"] == {"host_id": _TEST_HOST_ID, "is_published": True}
    assert probe_span["args"]["agent_address"].startswith(str(agent_id))
    assert resolve_span["args"] == {"user_count": 0}
    assert is_span_within(get_sharing_span, request_span)
    assert is_span_within(probe_span, get_sharing_span)
    assert is_span_within(resolve_span, get_sharing_span)
    assert probe_span["ts"] <= resolve_span["ts"]
    # The granted address never reaches the trace.
    assert "viewer@example.com" not in json.dumps(events)


def test_workspace_sharing_put_records_the_publish_spans_with_their_arguments(
    tmp_path: Path, profile_writer_path: Path
) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())

    assert response.status_code == 200
    events = flushed_trace_events(profile_writer_path)
    [request_span] = trace_spans_named(events, "PUT /api/v1/workspace-sharing/<workspace_id>")
    [publish_span] = trace_spans_named(events, "sharing.publish")
    [probe_span] = trace_spans_named(events, "sharing.probe_share_state")
    [write_span] = trace_spans_named(events, "sharing.write_share_files")
    assert publish_span["args"] == {
        "host_id": _TEST_HOST_ID,
        "is_cloud_row": False,
        "is_read_skipped": False,
        "is_first_publish": True,
    }
    assert probe_span["args"]["agent_address"].startswith(str(agent_id))
    # A publish from off seeds an empty grants document beside the share materials, and reads the state back.
    assert write_span["args"] == {
        "agent_address": probe_span["args"]["agent_address"],
        "has_grants": True,
        "has_share_env": True,
        "is_read_back": True,
    }
    assert is_span_within(publish_span, request_span)
    assert is_span_within(probe_span, publish_span)
    assert is_span_within(write_span, publish_span)
    assert probe_span["ts"] <= write_span["ts"]
    # The relay token the fake share carries never reaches the trace.
    assert "relay-token-abc" not in json.dumps(events)


def test_machine_sharing_readiness_records_the_poll_and_the_probe_spans(
    tmp_path: Path, profile_writer_path: Path
) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(share=_active_share())

    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"location": "https://accounts.example/share/authorize"})

    http_client = httpx2.Client(transport=httpx2.MockTransport(_handler), follow_redirects=False)
    client = _sharing_client(
        tmp_path,
        agent_id,
        cli,
        http_client=http_client,
        service_logs={
            str(agent_id): make_service_log("system_interface", "http://localhost:8000", "system_interface-shl1")
        },
    )

    client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing/readiness", headers=_auth_header())
    client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing/readiness", headers=_auth_header())

    events = flushed_trace_events(profile_writer_path)
    request_spans = trace_spans_named(events, "GET /api/v1/machines/<host_id>/sharing/readiness")
    readiness_spans = trace_spans_named(events, "sharing.readiness")
    probe_spans = trace_spans_named(events, "sharing.readiness_probe")
    assert len(request_spans) == len(readiness_spans) == len(probe_spans) == 2
    # The first poll looks the share up; the second reuses the cached lookup.
    assert [span["args"] for span in readiness_spans] == [
        {"host_id": _TEST_HOST_ID, "is_ready": True, "is_share_cached": False},
        {"host_id": _TEST_HOST_ID, "is_ready": True, "is_share_cached": True},
    ]
    probe_host = f"system_interface-shl1.{_active_share().workspace_domain}"
    assert all(span["args"] == {"probe_host": probe_host, "is_ready": True} for span in probe_spans)
    for request_span, readiness_span, probe_span in zip(request_spans, readiness_spans, probe_spans, strict=True):
        assert is_span_within(readiness_span, request_span)
        assert is_span_within(probe_span, readiness_span)


def test_machine_sharing_readiness_polls_reuse_the_cached_share_lookup(tmp_path: Path) -> None:
    # The readiness poll fires every ~2 seconds; each uncached share lookup is
    # a multi-second CLI subprocess, so back-to-back polls must reuse one
    # lookup (the TLS probe below is the only per-tick work).
    agent_id = AgentId()
    cli = _fake_sharing_cli(share=_active_share())

    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"location": "https://accounts.example/share/authorize"})

    http_client = httpx2.Client(transport=httpx2.MockTransport(_handler), follow_redirects=False)
    client = _sharing_client(
        tmp_path,
        agent_id,
        cli,
        http_client=http_client,
        service_logs={
            str(agent_id): make_service_log("system_interface", "http://localhost:8000", "system_interface-shl1")
        },
    )

    first = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing/readiness", headers=_auth_header())
    second = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing/readiness", headers=_auth_header())

    assert json.loads(first.data)["ready"] is True
    assert json.loads(second.data)["ready"] is True
    assert cli.share_status_call_count == 1


def test_machine_sharing_readiness_not_ready_when_shell_label_unknown(tmp_path: Path) -> None:
    # Enabled share, but the workspace has not registered its shell service yet,
    # so there is no routable origin to probe -- report not-ready, but still
    # surface the per-step provisioning signals from the share record.
    agent_id = AgentId()
    bare_share = _active_share()
    share = bare_share.model_copy_update(
        to_update(bare_share.field_ref().cert_not_after, "2027-01-01 00:00:00+00:00"),
        to_update(bare_share.field_ref().last_tunnel_login_at, "2026-08-13 12:00:00+00:00"),
    )
    cli = _fake_sharing_cli(share=share)
    client = _sharing_client(tmp_path, agent_id, cli, http_client=httpx2.Client())

    response = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing/readiness", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data) == {
        "ready": False,
        "cert_not_after": "2027-01-01 00:00:00+00:00",
        "last_tunnel_login_at": "2026-08-13 12:00:00+00:00",
        "service_labels": {},
        **_NO_GATEWAY_STATUS,
    }


def test_machine_sharing_readiness_reports_the_gateway_status_while_not_live(tmp_path: Path) -> None:
    # The TLS probe fails (no route to the shared hostname), so the poll asks
    # the workspace's gateway why -- and reuses that read across polls.
    status_json = json.dumps(
        {
            "state": "retrying",
            "workspace_domain": _active_share().workspace_domain,
            "failed_attempt_count": 2,
            "last_error": "certificate provisioning failed: connector refused the CSR (503)",
            "next_retry_at": "2026-09-13T12:01:00+00:00",
            "updated_at": "2026-09-13T12:00:00+00:00",
        }
    )
    caller = _GatewayStatusCaller(status_json=status_json)
    client = _unreachable_link_sharing_client(tmp_path, caller)

    first = json.loads(client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing/readiness", headers=_auth_header()).data)
    second = json.loads(client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing/readiness", headers=_auth_header()).data)

    assert first["ready"] is False
    assert first["gateway_state"] == "retrying"
    assert first["gateway_error"] == "certificate provisioning failed: connector refused the CSR (503)"
    assert first["gateway_failed_attempt_count"] == 2
    assert first["gateway_next_retry_at"] == "2026-09-13T12:01:00+00:00"
    assert second == first
    status_reads = [argv for argv in caller.calls if any("share_gateway/status.json" in part for part in argv)]
    assert len(status_reads) == 1
    assert status_reads[0][-3:] == ["--no-start", "--format", "json"]


def test_machine_sharing_readiness_reports_a_gateway_failure_that_needs_support(tmp_path: Path) -> None:
    status_json = json.dumps(
        {
            "state": "halted",
            "workspace_domain": _active_share().workspace_domain,
            "failed_attempt_count": 1,
            "last_error": "certificate provisioning failed: connector refused the CSR (409)",
            "is_support_needed": True,
            "next_retry_at": None,
            "updated_at": "2026-09-13T12:00:00+00:00",
        }
    )
    client = _unreachable_link_sharing_client(tmp_path, _GatewayStatusCaller(status_json=status_json))

    readiness = json.loads(
        client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing/readiness", headers=_auth_header()).data
    )

    assert readiness["gateway_state"] == "halted"
    assert readiness["gateway_is_support_needed"] is True


def test_machine_sharing_readiness_not_ready_when_disabled(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _sharing_client(tmp_path, agent_id, _fake_sharing_cli(), http_client=httpx2.Client())

    response = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing/readiness", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data) == {
        "ready": False,
        "cert_not_after": None,
        "last_tunnel_login_at": None,
        "service_labels": {},
        **_NO_GATEWAY_STATUS,
    }


def test_machine_sharing_readiness_not_ready_without_http_client(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _sharing_client(tmp_path, agent_id, _fake_sharing_cli(share=_active_share()))

    response = client.get(f"/api/v1/machines/{_TEST_HOST_ID}/sharing/readiness", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data) == {
        "ready": False,
        "cert_not_after": None,
        "last_tunnel_login_at": None,
        "service_labels": {},
        **_NO_GATEWAY_STATUS,
    }


def _resolver_with_services_agent(agent_id: AgentId, services_id: AgentId) -> BackendResolverInterface:
    """Build a resolver where ``agent_id`` and a ``system-services`` peer share a host.

    The restart worker resolves the system-services agent on the machine's host;
    a single-agent resolver returns None there (so the restart fails fast). This
    registers both agents on the same host so ``get_system_services_agent_id``
    resolves and the worker can run its stop/start steps.
    """
    agents_json = json.dumps(
        {
            "agents": [
                {"id": str(agent_id), "labels": {"workspace": "true", "is_primary": "true"}},
                {"id": str(services_id), "name": "system-services", "labels": {}},
            ]
        }
    )
    return make_resolver_with_data(agents_json)


def test_workspace_restart_returns_202_operation_handle(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # A host restart returns a 202 with the workspace's own id as the
    # operation handle and a kind of "restart".
    agent_id = AgentId()
    services_id = AgentId()
    resolver = _resolver_with_services_agent(agent_id, services_id)
    fake_mngr = _write_fake_mngr(tmp_path / "bin")
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        mngr_binary=fake_mngr,
        mngr_host_dir=tmp_path / "host",
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
    )

    response = client.post(f"/api/v1/workspaces/{agent_id}/restart", headers=_auth_header(), json={"scope": "host"})

    assert response.status_code == 202
    assert json.loads(response.data) == {"operation_id": str(agent_id), "kind": "restart"}


@pytest.mark.parametrize("scope", ["nope", "services"])
def test_workspace_restart_rejects_non_host_scope(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, scope: str
) -> None:
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
    )

    response = client.post(f"/api/v1/workspaces/{agent_id}/restart", headers=_auth_header(), json={"scope": scope})

    # ``scope`` is structurally a string (so it passes spectree), but its *value*
    # must be 'host' -- a value-semantic check the handler keeps, emitting the
    # field-naming 400. The former 'services' scope (in-place system-services
    # restart) was removed, so it is rejected the same way.
    assert response.status_code == 400
    assert "scope" in json.loads(response.data)["error"]


def test_workspace_restart_unknown_workspace_returns_404(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    resolver = make_resolver_with_data(make_agents_json(AgentId()))
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
    )

    response = client.post(f"/api/v1/workspaces/{AgentId()}/restart", headers=_auth_header(), json={"scope": "host"})

    assert response.status_code == 404


def test_workspace_restart_unavailable_without_tracker_returns_503(tmp_path: Path) -> None:
    # No system-interface health tracker / concurrency group wired, so a restart
    # cannot be dispatched.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver)

    response = client.post(f"/api/v1/workspaces/{agent_id}/restart", headers=_auth_header(), json={"scope": "host"})

    assert response.status_code == 503


def test_workspace_restart_requires_bearer(tmp_path: Path) -> None:
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver)

    response = client.post(f"/api/v1/workspaces/{agent_id}/restart", json={"scope": "host"})

    assert response.status_code == 401


def test_workspace_restart_spawn_failure_returns_503_and_logs_error(tmp_path: Path) -> None:
    """A restart whose worker thread cannot be spawned fails closed with one error log.

    The spawn raises when the concurrency group is shutting down (simulated here
    with an already-exited group). The route has already claimed RECOVERING, so
    it must roll that into RECOVERY_FAILED, fail the registry operation (so the
    operation poller doesn't hang), return 503 -- and log at error level: this is
    the fifth restart-failure branch that must reach error reporting (Principle
    3: the recovery surface is quiet).
    """
    agent_id = AgentId()
    services_id = AgentId()
    resolver = _resolver_with_services_agent(agent_id, services_id)
    with ConcurrencyGroup(name="exited-restart-group") as exited_group:
        pass
    tracker = SystemInterfaceHealthTracker()
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=exited_group,
        system_interface_health_tracker=tracker,
    )

    with capture_error_logs() as error_records:
        response = client.post(
            f"/api/v1/workspaces/{agent_id}/restart", headers=_auth_header(), json={"scope": "host"}
        )

    assert response.status_code == 503
    assert tracker.get_health(agent_id) == AgentHealth.RECOVERY_FAILED
    record = get_state(client.application).workspace_operation_registry.get(agent_id)
    assert record is not None and record.status == WorkspaceOperationStatus.FAILED
    assert len(error_records) == 1, error_records


_MACHINE_RESIZE_HOST_ID = "host-" + "b" * 32


def _resolver_for_machine_resize(
    agent_id: AgentId, services_id: AgentId, provider_name: str, host_state: HostState
) -> MngrCliBackendResolver:
    """A resolver reporting one workspace (with its services peer) on a host of ``provider_name`` in ``host_state``."""
    return build_resolver_with_system_services(
        agent_id,
        services_id,
        host_id=HostId(_MACHINE_RESIZE_HOST_ID),
        host_state=host_state,
        provider_name=ProviderInstanceName(provider_name),
        workspace_certified_data={"labels": {"is_primary": "true"}},
    )


@pytest.mark.witnesses("machine-size.resize-restarts-a-running-machine")
def test_machine_size_change_resizes_through_the_provider_and_restarts_a_running_machine(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    resolver = _resolver_for_machine_resize(agent_id, AgentId(), "docker", HostState.RUNNING)
    caller = RecordingMngrCaller()
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        mngr_binary=_write_fake_mngr(tmp_path / "bin"),
        mngr_host_dir=tmp_path / "host",
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        mngr_caller=caller,
    )

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size",
        headers=_auth_header(),
        json={"cpu_count": 2, "memory_gb": 16, "disk_gb": 500},
    )

    assert response.status_code == 200
    assert json.loads(response.data) == {"is_restart_dispatched": True, "operation_id": str(agent_id)}
    # The provider's own command records the size; a docker machine has no disk to grow.
    assert caller.calls == [["docker", "resize", _MACHINE_RESIZE_HOST_ID, "--cpus", "2", "--memory", "16g"]]
    assert _wait_for_restart_worker_and_get_status(client, agent_id)["kind"] == "restart"


@pytest.mark.witnesses("machine-size.resize-of-a-stopped-machine-waits")
def test_machine_size_change_leaves_a_stopped_machine_stopped(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    resolver = _resolver_for_machine_resize(agent_id, AgentId(), "lima", HostState.STOPPED)
    caller = RecordingMngrCaller()
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        mngr_caller=caller,
    )

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"disk_gb": 200}
    )

    assert response.status_code == 200
    assert json.loads(response.data) == {"is_restart_dispatched": False, "operation_id": None}
    assert caller.calls == [["lima", "resize", _MACHINE_RESIZE_HOST_ID, "--disk", "200"]]
    # No restart was dispatched, so no operation record exists to poll.
    assert get_state(client.application).workspace_operation_registry.get(agent_id) is None


@pytest.mark.witnesses("machine-size.unresizable-machines-refuse")
def test_machine_size_change_refuses_a_machine_its_provider_cannot_resize(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    resolver = _resolver_for_machine_resize(agent_id, AgentId(), "modal", HostState.RUNNING)
    caller = RecordingMngrCaller()
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group, mngr_caller=caller)

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"cpu_count": 2}
    )

    assert response.status_code == 409
    assert "cannot be resized" in json.loads(response.data)["error"]
    assert caller.calls == []


@pytest.mark.witnesses("machine-size.provider-refusal-is-quoted")
def test_machine_size_change_quotes_the_providers_refusal(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    resolver = _resolver_for_machine_resize(agent_id, AgentId(), "docker", HostState.RUNNING)
    # A verbose run logs its timeline before the verdict; only the verdict is quoted.
    caller = RecordingMngrCaller(
        result=MngrCallResult(
            returncode=1,
            stderr="DEBUG | Reading the host record\nERROR: Docker refused the size: only 4 CPUs are available",
            is_mngr_output=True,
        )
    )
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        mngr_caller=caller,
    )

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"cpu_count": 64}
    )

    assert response.status_code == 502
    body = json.loads(response.data)
    assert body["reason"] == "SIZE_REFUSED"
    assert body["detail"] == "ERROR: Docker refused the size: only 4 CPUs are available"
    assert get_state(client.application).workspace_operation_registry.get(agent_id) is None


def test_machine_size_change_does_not_quote_the_callers_own_account_as_a_refusal(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    resolver = _resolver_for_machine_resize(agent_id, AgentId(), "docker", HostState.RUNNING)
    # What MngrCaller answers when the warm process died: its own words, not mngr's.
    caller = RecordingMngrCaller(
        result=MngrCallResult(returncode=1, stderr="mngr warm process exited without returning a result")
    )
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        mngr_caller=caller,
    )

    with capture_error_logs() as error_records:
        response = client.post(
            f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"cpu_count": 2}
        )

    assert response.status_code == 502
    error = json.loads(response.data)["error"]
    assert "refused" not in error
    assert "not recorded" in error
    assert len(error_records) == 1, error_records
    assert get_state(client.application).workspace_operation_registry.get(agent_id) is None


def test_machine_size_change_with_nothing_to_change_is_refused(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    resolver = _resolver_for_machine_resize(agent_id, AgentId(), "docker", HostState.RUNNING)
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)

    # A docker machine takes no disk, so a disk-only request names nothing it can change.
    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"disk_gb": 200}
    )

    assert response.status_code == 400
    # The refusal names only the dimensions this machine takes.
    assert json.loads(response.data)["error"] == "Nothing to resize: pass cpu_count or memory_gb."


@pytest.mark.witnesses("machine-size.no-resize-under-another-operation")
def test_machine_size_change_is_refused_under_a_running_operation(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    resolver = _resolver_for_machine_resize(agent_id, AgentId(), "docker", HostState.RUNNING)
    caller = RecordingMngrCaller()
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group, mngr_caller=caller)
    registry = get_state(client.application).workspace_operation_registry
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc), None)

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"cpu_count": 2}
    )

    assert response.status_code == 409
    body = json.loads(response.data)
    assert body["reason"] == "OPERATION_IN_PROGRESS"
    assert body["error"].startswith("A restore is already in progress")
    assert caller.calls == []


class _ResizableWorkspaceOnAnUnparseableHost(StaticBackendResolver):
    """Static resolver placing every known agent on a docker host whose id is the interface's placeholder."""

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        return AgentDisplayInfo(agent_name=str(agent_id), host_id="localhost", provider_name="docker")


def test_machine_size_change_refuses_a_workspace_without_a_host_coordinate(tmp_path: Path) -> None:
    agent_id = AgentId()
    resolver = _ResizableWorkspaceOnAnUnparseableHost(url_by_agent_and_service={str(agent_id): {}})
    caller = RecordingMngrCaller()
    client = _build_client(tmp_path, resolver, mngr_caller=caller)

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"cpu_count": 2}
    )

    assert response.status_code == 409
    assert "Cannot resolve a host" in json.loads(response.data)["error"]
    assert caller.calls == []


_IMBUE_CLOUD_OWNER_USER_ID = "33333333-3333-3333-3333-333333333333"


def _imbue_cloud_resize_client(
    tmp_path: Path, agent_id: AgentId, host_state: HostState
) -> tuple[FlaskClient, FakeImbueCloudCli]:
    """A client whose one workspace is a leased Imbue Cloud machine linked to a signed-in account."""
    resolver = _resolver_for_machine_resize(
        agent_id, AgentId(), imbue_cloud_provider_name_for_user(_IMBUE_CLOUD_OWNER_USER_ID), host_state
    )
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_IMBUE_CLOUD_OWNER_USER_ID, email="owner@example.com")
    cli.machines = [
        MachineSizeCliInfo(
            host_db_id="row-1",
            host_id=_MACHINE_RESIZE_HOST_ID,
            host_name="sunny",
            status="running" if host_state is HostState.RUNNING else "stopped",
            memory_units=8,
            disk_gb=28,
        )
    ]
    session_store = make_session_store_for_test(tmp_path / "sessions", cli=cli)
    session_store.associate_created_workspace(
        user_id=_IMBUE_CLOUD_OWNER_USER_ID,
        agent_id=str(agent_id),
        host_id=_MACHINE_RESIZE_HOST_ID,
        display_name="",
        color=None,
        is_cloud_row=False,
    )
    caller = RecordingMngrCaller()
    client = _build_client(
        tmp_path,
        resolver,
        imbue_cloud_cli=cli,
        session_store=session_store,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        mngr_caller=caller,
    )
    return client, cli


@pytest.mark.witnesses(
    "machine-size.imbue-cloud-size-is-recorded-for-the-next-restart",
    partial="the page's rendering is covered by the frontend tests",
)
def test_machine_size_change_records_an_imbue_cloud_size_without_restarting(tmp_path: Path) -> None:
    agent_id = AgentId()
    client, cli = _imbue_cloud_resize_client(tmp_path, agent_id, HostState.RUNNING)

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size",
        headers=_auth_header(),
        json={"memory_gb": 16, "disk_gb": 56},
    )

    assert response.status_code == 200
    # Never a restart: the one that applies the size backs the disks up first, so the user picks when.
    assert json.loads(response.data) == {"is_restart_dispatched": False, "operation_id": None}
    assert cli.resize_calls == [("owner@example.com", _MACHINE_RESIZE_HOST_ID, 16, 56)]
    assert get_state(client.application).workspace_operation_registry.get(agent_id) is None
    assert cli.machines[0].target_memory_units == 16
    assert cli.machines[0].target_disk_gb == 56


def test_machine_size_change_records_an_imbue_cloud_size_on_a_stopped_machine_too(tmp_path: Path) -> None:
    agent_id = AgentId()
    client, cli = _imbue_cloud_resize_client(tmp_path, agent_id, HostState.STOPPED)

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"memory_gb": 16}
    )

    assert response.status_code == 200
    assert cli.resize_calls == [("owner@example.com", _MACHINE_RESIZE_HOST_ID, 16, None)]


@pytest.mark.witnesses(
    "machine-size.imbue-cloud-quota-refusal-is-explained",
    partial="the page's rendering is covered by the frontend tests",
)
def test_machine_size_change_explains_an_imbue_cloud_quota_refusal(tmp_path: Path) -> None:
    agent_id = AgentId()
    client, cli = _imbue_cloud_resize_client(tmp_path, agent_id, HostState.RUNNING)
    cli.resize_error_to_raise = ImbueCloudQuotaExceededCliError(
        "machines resize: Quota exceeded: active machine units limit is 16 (currently 8)"
    )

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"memory_gb": 32}
    )

    assert response.status_code == 409
    body = json.loads(response.data)
    assert body["reason"] == "PLAN_LIMIT"
    # The connector's own words go with it, for the settings page's details.
    assert body["detail"] == "Quota exceeded: active machine units limit is 16 (currently 8)"


def test_machine_size_change_quotes_the_imbue_cloud_plugins_refusal(tmp_path: Path) -> None:
    agent_id = AgentId()
    client, cli = _imbue_cloud_resize_client(tmp_path, agent_id, HostState.RUNNING)
    # The wrapper's own phrasing of a non-quota plugin failure (see ImbueCloudCli._expect_success).
    cli.resize_error_to_raise = ImbueCloudCliError(
        "machines resize failed: Disk never shrinks: target_disk_gb=20 is below the machine's current 28GB"
    )

    response = client.post(f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"disk_gb": 20})

    assert response.status_code == 502
    body = json.loads(response.data)
    assert body["reason"] == "SIZE_REFUSED"
    assert body["detail"] == "Disk never shrinks: target_disk_gb=20 is below the machine's current 28GB"


def test_machine_size_change_keeps_a_refusal_the_wrapper_did_not_prefix_whole(tmp_path: Path) -> None:
    agent_id = AgentId()
    client, cli = _imbue_cloud_resize_client(tmp_path, agent_id, HostState.RUNNING)
    # A too-old refusal carries the plugin's message verbatim, with no command prefix in front of it.
    cli.resize_error_to_raise = ImbueCloudClientTooOldCliError("Client too old: update to 1.2 or newer")

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"memory_gb": 16}
    )

    assert response.status_code == 502
    assert json.loads(response.data)["detail"] == "Client too old: update to 1.2 or newer"


def test_machine_size_change_on_an_imbue_cloud_machine_takes_no_cpu_count(tmp_path: Path) -> None:
    agent_id = AgentId()
    client, cli = _imbue_cloud_resize_client(tmp_path, agent_id, HostState.RUNNING)

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"cpu_count": 4}
    )

    assert response.status_code == 400
    assert json.loads(response.data)["error"] == "Nothing to resize: pass memory_gb or disk_gb."
    assert cli.resize_calls == []


def test_machine_size_change_refuses_an_imbue_cloud_machine_with_no_linked_account(tmp_path: Path) -> None:
    agent_id = AgentId()
    resolver = _resolver_for_machine_resize(agent_id, AgentId(), "imbue_cloud_someone", HostState.RUNNING)
    cli = make_fake_imbue_cloud_cli()
    client = _build_client(
        tmp_path, resolver, imbue_cloud_cli=cli, session_store=make_session_store_for_test(tmp_path / "s", cli=cli)
    )

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"memory_gb": 16}
    )

    assert response.status_code == 409
    assert json.loads(response.data)["reason"] == "NOT_LINKED"


def test_machine_size_change_on_an_imbue_cloud_machine_is_refused_under_a_running_operation(tmp_path: Path) -> None:
    agent_id = AgentId()
    client, cli = _imbue_cloud_resize_client(tmp_path, agent_id, HostState.RUNNING)
    registry = get_state(client.application).workspace_operation_registry
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc), None)

    response = client.post(
        f"/api/v1/workspaces/{agent_id}/machine-size", headers=_auth_header(), json={"memory_gb": 16}
    )

    assert response.status_code == 409
    body = json.loads(response.data)
    assert body["reason"] == "OPERATION_IN_PROGRESS"
    assert body["error"].startswith("A restore is already in progress")
    assert cli.resize_calls == []


def test_machine_size_change_requires_bearer(tmp_path: Path) -> None:
    agent_id = AgentId()
    resolver = _resolver_for_machine_resize(agent_id, AgentId(), "docker", HostState.RUNNING)
    client = _build_client(tmp_path, resolver)

    response = client.post(f"/api/v1/workspaces/{agent_id}/machine-size", json={"cpu_count": 2})

    assert response.status_code == 401


def _wait_for_operation_to_end(client: FlaskClient, agent_id: AgentId) -> None:
    """Tail the workspace operation's stored log to its terminal chunk (condition-based, no arbitrary sleeps)."""
    registry = get_state(client.application).workspace_operation_registry
    from_index = 0
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        chunk = registry.read_log_chunk(agent_id, from_index, timeout_seconds=1.0)
        assert chunk is not None
        from_index = chunk.next_index
        if chunk.is_terminal:
            break


def _wait_for_restart_worker_and_get_status(client: FlaskClient, agent_id: AgentId) -> dict[str, Any]:
    """Wait for the dispatched restart worker to finish, then fetch its status.

    Returns the parsed body of the typed restart-operation resource, asserting
    the resource responds 200.
    """
    _wait_for_operation_to_end(client, agent_id)
    status_resp = client.get(f"/api/v1/workspaces/operations/restart/{agent_id}", headers=_auth_header())
    assert status_resp.status_code == 200
    return json.loads(status_resp.data)


def test_restart_dispatches_for_never_probed_workspace(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A recovery-page dispatch for a never-probed machine must actually restart.

    A machine whose host has been offline since before this process started is
    never enrolled as a probe suspect, so the tracker reports default-HEALTHY for
    it. A veto keyed on that reading would drop the recovery page's
    unconditional entry dispatch (host scope + ``start_only``), stranding the
    machine on the loader forever. The dispatch must proceed to a real restart
    operation -- self-recovery races are absorbed by ``mngr start`` only
    targeting STOPPED agents, not by an endpoint-side veto.
    """
    agent_id = AgentId()
    services_id = AgentId()
    resolver = _resolver_with_services_agent(agent_id, services_id)
    fake_mngr = _write_fake_mngr(tmp_path / "bin")
    tracker = SystemInterfaceHealthTracker()
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        mngr_binary=fake_mngr,
        mngr_host_dir=tmp_path / "host",
        system_interface_health_tracker=tracker,
    )

    # Tracker has no record for this workspace (never probed): the dispatch must
    # still go through rather than being vetoed off the default-HEALTHY reading.
    response = client.post(
        f"/api/v1/workspaces/{agent_id}/restart",
        headers=_auth_header(),
        json={"scope": "host", "start_only": True},
    )

    assert response.status_code == 202
    assert json.loads(response.data) == {"operation_id": str(agent_id), "kind": "restart"}

    # Confirm a real restart operation ran to DONE (with no mngr_forward_port
    # wired, a clean dispatch counts as success).
    body = _wait_for_restart_worker_and_get_status(client, agent_id)
    assert body["kind"] == "restart"
    assert body["status"] == "DONE"


def test_workspace_restart_registers_operation_reaching_done(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # End-to-end: a dispatched restart registers a restart operation that the
    # operations resource reports as kind=restart and that reaches DONE once the
    # (faked) stop/start steps complete. With no mngr_forward_port wired, a clean
    # dispatch counts as success.
    agent_id = AgentId()
    services_id = AgentId()
    resolver = _resolver_with_services_agent(agent_id, services_id)
    fake_mngr = _write_fake_mngr(tmp_path / "bin")
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        mngr_binary=fake_mngr,
        mngr_host_dir=tmp_path / "host",
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
    )

    dispatch = client.post(f"/api/v1/workspaces/{agent_id}/restart", headers=_auth_header(), json={"scope": "host"})
    assert dispatch.status_code == 202

    body = _wait_for_restart_worker_and_get_status(client, agent_id)
    assert body["kind"] == "restart"
    assert body["is_done"] is True
    assert body["status"] == "DONE"


def test_restart_operation_status_reports_registry_record(tmp_path: Path) -> None:
    # The typed restart endpoint reports a restart registry record keyed by the
    # workspace agent id as kind=restart, transitioning RUNNING -> DONE.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.RECOVERY, datetime.now(timezone.utc))

    running = json.loads(client.get(f"/api/v1/workspaces/operations/restart/{agent_id}", headers=_auth_header()).data)
    assert running["kind"] == "restart"
    assert running["status"] == "RUNNING"
    assert running["is_done"] is False

    registry.complete(agent_id)
    done = json.loads(client.get(f"/api/v1/workspaces/operations/restart/{agent_id}", headers=_auth_header()).data)
    assert done["is_done"] is True
    assert done["status"] == "DONE"
    assert done["warning"] is None


def test_restart_operation_status_reports_a_declined_start_as_neither_done_nor_failed(tmp_path: Path) -> None:
    # A start the connector refused as an operator hold: the record is DECLINED
    # with the refusal as its warning, so the frontend shows the sentence
    # without reading the machine as answering (is_done) or the recovery as
    # failed (error).
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.RECOVERY, datetime.now(timezone.utc))
    registry.decline(agent_id, "This workspace is undergoing maintenance and will be back shortly.")

    body = json.loads(client.get(f"/api/v1/workspaces/operations/restart/{agent_id}", headers=_auth_header()).data)

    assert body["status"] == "DECLINED"
    assert body["is_done"] is False
    assert body["error"] is None
    assert body["warning"] == "This workspace is undergoing maintenance and will be back shortly."


def test_restart_operation_status_hides_backup_operation_records(tmp_path: Path) -> None:
    # Kind segregation in the restart direction: a backup update record for the
    # same workspace agent id must not read as a restart through the typed
    # restart endpoint (mirrors the backup endpoint hiding restart records).
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_UPDATE, datetime.now(timezone.utc))

    response = client.get(f"/api/v1/workspaces/operations/restart/{agent_id}", headers=_auth_header())

    assert response.status_code == 404


def test_typed_operation_routes_report_independently_for_one_agent_id(tmp_path: Path) -> None:
    # The whole point of type-segmenting the operations resource: a destroy and a
    # (stale, never-pruned) restart record for the *same* workspace agent id no
    # longer shadow each other -- each typed endpoint reports only its own kind.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.RECOVERY, datetime.now(timezone.utc))
    registry.complete(agent_id)

    # Write an on-disk destroy record (a live pid -> RUNNING) for the same id,
    # matching the layout documented in ``destroying.py``.
    destroy_dir = tmp_path / "minds" / "destroying" / str(agent_id)
    destroy_dir.mkdir(parents=True)
    (destroy_dir / "pid").write_text(f"{os.getpid()}\n")

    destroy_body = json.loads(
        client.get(f"/api/v1/workspaces/operations/destroy/{agent_id}", headers=_auth_header()).data
    )
    assert destroy_body["kind"] == "destroy"
    assert destroy_body["status"] == "RUNNING"

    restart_body = json.loads(
        client.get(f"/api/v1/workspaces/operations/restart/{agent_id}", headers=_auth_header()).data
    )
    assert restart_body["kind"] == "restart"


def test_operation_logs_streams_restart_log_lines(tmp_path: Path) -> None:
    # A restart op's logs stream from the in-memory registry queue, ending with a
    # terminal done frame when the operation completes.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.RECOVERY, datetime.now(timezone.utc))
    registry.append_log(agent_id, "restarting now")
    registry.complete(agent_id)

    response = client.get(f"/api/v1/workspaces/operations/restart/{agent_id}/logs", headers=_auth_header())

    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "restarting now" in text
    assert '"done": true' in text


def test_workspace_backup_check_reports_offline_workspace_with_verification_enabled(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # With no discovery host-state data the workspace reads OFFLINE, so the
    # route answers from local data alone (no exec into the workspace).
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)

    response = client.get(f"/api/v1/workspaces/{agent_id}/backup-check", headers=_auth_header())

    assert response.status_code == 200
    entry = json.loads(response.data)
    assert entry["agent_id"] == str(agent_id)
    assert entry["check_state"] == "OFFLINE"
    assert entry["problems"] == []
    assert entry["is_verification_enabled"] is True


def test_workspace_backup_check_reports_disabled_verification_without_exec(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # Verification disabled: no exec runs and the check reports DISABLED.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)
    facts_cache = get_state(client.application).workspace_facts_cache
    assert facts_cache is not None
    facts_cache.set_backup_verification_enabled(agent_id, False)

    response = client.get(f"/api/v1/workspaces/{agent_id}/backup-check", headers=_auth_header())

    assert response.status_code == 200
    entry = json.loads(response.data)
    assert entry["check_state"] == "DISABLED"
    assert entry["is_verification_enabled"] is False


def test_workspace_backups_route_no_longer_carries_the_check_fields(tmp_path: Path) -> None:
    # The snapshot route must never wait on (or leak) the exec-based check:
    # its response carries only the snapshot picture.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.get(f"/api/v1/workspaces/{agent_id}/backups", headers=_auth_header())

    assert response.status_code == 200
    entry = json.loads(response.data)
    assert "check_state" not in entry
    assert "problems" not in entry
    assert entry["is_configured"] is False
    assert entry["snapshots"] == []


def test_backup_service_update_unknown_workspace_returns_404(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    resolver = make_resolver_with_data(make_agents_json(AgentId()))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)

    response = client.post(f"/api/v1/workspaces/{AgentId()}/backup-service/update", headers=_auth_header(), json={})

    assert response.status_code == 404


def test_backup_service_update_unavailable_without_concurrency_group_returns_503(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    response = client.post(f"/api/v1/workspaces/{agent_id}/backup-service/update", headers=_auth_header(), json={})

    assert response.status_code == 503


def test_backup_service_update_conflicts_with_a_running_operation(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # Any RUNNING operation for the workspace (here a host recovery) makes a
    # second dispatch a 409 instead of stacking a second worker.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.RECOVERY, datetime.now(timezone.utc))

    response = client.post(f"/api/v1/workspaces/{agent_id}/backup-service/update", headers=_auth_header(), json={})

    assert response.status_code == 409
    assert "A workspace recovery is already in progress" in json.loads(response.data)["error"]
    # The dispatch did not replace the running record.
    record = registry.get(agent_id)
    assert record is not None
    assert record.kind == WorkspaceOperationKind.RECOVERY


def test_backup_service_update_refuses_a_machine_below_the_in_place_floor(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A machine too old for today's backup service is refused at the route, before any worker.

    The worker refuses it too, but only after the button has started a spinner
    the machine can never end.
    """
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        # Without a health tracker the update machinery is not assembled at all,
        # and the route would read no version and dispatch regardless.
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
    )
    update_service = get_state(client.application).workspace_update_service
    assert update_service is not None
    update_service.state_store.record_detection(
        agent_id,
        detection=UpdateDetection(availability=UpdateAvailability.NEEDS_RECREATION),
        current_version="minds-v0.3.9",
        supported_version="",
        is_readable=True,
    )

    response = client.post(f"/api/v1/workspaces/{agent_id}/backup-service/update", headers=_auth_header(), json={})

    assert response.status_code == 409
    assert json.loads(response.data) == {"error": BELOW_UPDATE_FLOOR_MESSAGE, "code": "BELOW_UPDATE_FLOOR"}
    # Refused outright: no operation was claimed, so the workspace is still free.
    assert get_state(client.application).workspace_operation_registry.get(agent_id) is None


def test_workspace_restart_conflicts_with_a_running_backup_operation(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # The reverse serialization direction: a restart dispatched while a backup
    # update is RUNNING must 409 instead of replacing the registry record (and
    # bouncing the host under the in-flight backup mutation).
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(
        tmp_path,
        resolver,
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
    )
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_UPDATE, datetime.now(timezone.utc))

    response = client.post(f"/api/v1/workspaces/{agent_id}/restart", headers=_auth_header(), json={"scope": "host"})

    assert response.status_code == 409
    assert "backup software update is already in progress" in json.loads(response.data)["error"]
    # The desktop words the conflict from the operation it names.
    assert json.loads(response.data)["operation_kind"] == "BACKUP_UPDATE"
    # The running backup operation's record was not replaced.
    record = registry.get(agent_id)
    assert record is not None
    assert record.kind == WorkspaceOperationKind.BACKUP_UPDATE
    assert record.status == WorkspaceOperationStatus.RUNNING


def test_backup_service_update_cancel_without_an_update_returns_404(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    cancel_url = f"/api/v1/workspaces/{agent_id}/backup-service/update/cancel"

    # No operation at all.
    assert client.post(cancel_url, headers=_auth_header()).status_code == 404

    # A non-backup-update record (a restart) must not be cancellable through
    # the backup route either.
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.RECOVERY, datetime.now(timezone.utc))
    assert client.post(cancel_url, headers=_auth_header()).status_code == 404


def test_backup_service_update_cancel_flags_a_running_update(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_UPDATE, datetime.now(timezone.utc))

    response = client.post(f"/api/v1/workspaces/{agent_id}/backup-service/update/cancel", headers=_auth_header())

    assert response.status_code == 200
    assert registry.is_cancel_requested(agent_id) is True


def test_backup_restore_unknown_workspace_returns_404(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    resolver = make_resolver_with_data(make_agents_json(AgentId()))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)

    response = client.post(f"/api/v1/workspaces/{AgentId()}/backups/abc123/restore", headers=_auth_header(), json={})

    assert response.status_code == 404


def test_backup_restore_unconfigured_workspace_returns_409(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # Without a canonical restic.env there is no repository to restore from,
    # so the dispatch is rejected up front instead of spawning a worker.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)

    response = client.post(f"/api/v1/workspaces/{agent_id}/backups/abc123/restore", headers=_auth_header(), json={})

    assert response.status_code == 409
    assert json.loads(response.data)["code"] == "BACKUPS_NOT_CONFIGURED"
    # No operation record was created.
    assert get_state(client.application).workspace_operation_registry.get(agent_id) is None


def test_backup_restore_from_an_unknown_previous_storage_returns_404(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # A restore may name one of the workspace's previous backup destinations
    # (an archived canonical env); an archive id that names none, or that is
    # not a bare archive timestamp, is refused before any worker is claimed.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)
    paths = InstallationPaths(data_dir=tmp_path / "minds")
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=/tmp/old-repo\nRESTIC_PASSWORD=pw\n")
    archive_canonical_env(paths, agent_id, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    write_canonical_env(paths, agent_id, "RESTIC_REPOSITORY=/tmp/repo\nRESTIC_PASSWORD=pw\n")

    for archive_id in ("20260301T000000Z", f"../{agent_id}.env.20260101T000000Z"):
        response = client.post(
            f"/api/v1/workspaces/{agent_id}/backups/abc123/restore",
            headers=_auth_header(),
            json={"repository": archive_id},
        )
        assert response.status_code == 404, archive_id
        assert "No previous backup storage" in json.loads(response.data)["error"]
    assert get_state(client.application).workspace_operation_registry.get(agent_id) is None


def test_backup_restore_conflicts_with_a_running_operation(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # Any RUNNING operation (including a double-pressed restore) makes a
    # second dispatch a 409 instead of stacking a second worker.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)
    write_canonical_env(
        InstallationPaths(data_dir=tmp_path / "minds"),
        agent_id,
        "RESTIC_REPOSITORY=/tmp/repo\nRESTIC_PASSWORD=pw\n",
    )
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))

    response = client.post(f"/api/v1/workspaces/{agent_id}/backups/abc123/restore", headers=_auth_header(), json={})

    assert response.status_code == 409
    body = json.loads(response.data)
    assert "restore is already in progress" in body["error"]
    # Uncoded: the SPA reads every uncoded 409 of these routes as losing to a running operation.
    assert "code" not in body
    record = registry.get(agent_id)
    assert record is not None
    assert record.kind == WorkspaceOperationKind.BACKUP_RESTORE


def test_backup_service_update_cancel_flags_a_running_restore(tmp_path: Path) -> None:
    # The shared cancel route also covers a waiting restore (same slot, same
    # cancellable waiting phase).
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))

    response = client.post(f"/api/v1/workspaces/{agent_id}/backup-service/update/cancel", headers=_auth_header())

    assert response.status_code == 200
    assert registry.is_cancel_requested(agent_id) is True


def test_backup_operation_status_reports_a_restore(tmp_path: Path) -> None:
    # A BACKUP_RESTORE record is visible through the shared backup operations
    # endpoint (the settings page polls it with the same code as update).
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))

    body = json.loads(client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data)

    assert body["kind"] == "backup_restore"
    assert body["status"] == "RUNNING"


def test_backup_operation_status_reports_the_snapshot_a_restore_targets(tmp_path: Path) -> None:
    # A restore reports itself on its table row, so a page loaded mid-restore
    # needs to be told which row: without the snapshot id it would show an idle
    # table over a busy workspace.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    assert registry.start_if_idle(
        agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc), "abc123"
    )

    body = json.loads(client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data)

    assert body["snapshot_id"] == "abc123"


def test_backup_operation_status_reports_no_snapshot_for_a_whole_workspace_operation(tmp_path: Path) -> None:
    # An update acts on the workspace, not a snapshot, so it claims no row.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    assert registry.start_if_idle(agent_id, WorkspaceOperationKind.BACKUP_UPDATE, datetime.now(timezone.utc), None)

    body = json.loads(client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data)

    assert body["snapshot_id"] is None


def test_backup_operation_status_reports_cancellable_only_before_mutation(tmp_path: Path) -> None:
    # The UI drives the Cancel button off is_cancellable: offered while the
    # operation is still waiting, withdrawn the moment its worker claims the
    # point of no return.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))

    waiting = json.loads(client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data)
    assert waiting["is_cancellable"] is True

    assert registry.begin_mutation(agent_id) is True
    mutating = json.loads(client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data)
    assert mutating["is_cancellable"] is False
    assert mutating["status"] == "RUNNING"


def test_backup_operation_status_reports_configure_as_never_cancellable(tmp_path: Path) -> None:
    # Configure operations have no waiting phase, so a Cancel would always be
    # a lie; the status must never offer it.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_CONFIGURE, datetime.now(timezone.utc))

    body = json.loads(client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data)

    assert body["is_cancellable"] is False


def test_backup_operation_status_reports_a_cancelled_operation_neutrally(tmp_path: Path) -> None:
    # A cancel honored before mutation ends the operation as CANCELLED: not
    # done, but with no error either -- the UI renders a neutral notice, never
    # a red failure box, for something the user asked for.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))
    registry.cancel(agent_id)

    body = json.loads(client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data)

    assert body["status"] == "CANCELLED"
    assert body["is_done"] is False
    assert body["error"] is None
    assert body["is_cancellable"] is False


def test_backup_operation_status_carries_a_completion_warning(tmp_path: Path) -> None:
    # A restore that succeeded but whose chained update failed ends DONE with
    # a warning; the status must surface it so the UI can show success plus
    # the caveat.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))
    registry.complete_with_warning(agent_id, "The backup service update failed afterwards.")

    body = json.loads(client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data)

    assert body["is_done"] is True
    assert body["error"] is None
    assert body["warning"] == "The backup service update failed afterwards."


def test_backup_operation_status_carries_why_it_failed_and_what_a_restore_left_behind(tmp_path: Path) -> None:
    # The UI words a failure from its reason and keeps the raw text for See
    # details; what a restore left behind (programs down, a restored service
    # configuration that could not be read) rides as data, done or failed.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))
    registry.fail_with_reason(
        agent_id, "pre-restore safety snapshot failed: disk full", BackupProgramFailureReason.SAFETY_SNAPSHOT_FAILED
    )

    failed = json.loads(client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data)

    assert failed["failure_reason"] == "SAFETY_SNAPSHOT_FAILED"
    assert failed["error"] == "pre-restore safety snapshot failed: disk full"

    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))
    registry.complete_restore(
        agent_id, "The restore succeeded, but ...", True, ("browser", "xvfb"), "ERROR: CANT_REREAD: bad section"
    )

    done = json.loads(client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data)

    assert done["is_done"] is True
    assert done["failure_reason"] is None
    assert done["warning"] == "The restore succeeded, but ..."
    assert done["is_update_suggested"] is True
    assert done["services_down"] == ["browser", "xvfb"]
    assert done["service_config_error"] == "ERROR: CANT_REREAD: bad section"

    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))
    registry.fail_restore(
        agent_id,
        "restored, but uv sync failed: resolver error",
        OperationFailureReason.RESTORE_INCOMPLETE,
        "ERROR: CANT_REREAD: bad section",
    )

    failed_with_config_error = json.loads(
        client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data
    )

    assert failed_with_config_error["failure_reason"] == "RESTORE_INCOMPLETE"
    assert failed_with_config_error["service_config_error"] == "ERROR: CANT_REREAD: bad section"


def test_backup_operation_logs_replay_full_history_to_a_late_reader(tmp_path: Path) -> None:
    # The log is stored on the operation, not consumed from a queue: a stream
    # opened after lines were appended (or after the operation finished) still
    # sees the complete history, so a page attaching mid-operation shows the
    # same accounting as the dispatching page.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))
    registry.append_log(agent_id, "phase one")
    registry.append_log(agent_id, "phase two")
    registry.complete(agent_id)

    # Each streaming response is consumed fully before the next request opens
    # (the test client keeps one request context alive per unconsumed stream).
    for _ in range(2):
        response = client.get(f"/api/v1/workspaces/operations/backup/{agent_id}/logs", headers=_auth_header())
        assert response.status_code == 200
        text = response.get_data(as_text=True)
        assert '"phase one"' in text
        assert '"phase two"' in text
        assert '"done": true' in text


def test_backup_service_update_cancel_rejects_a_too_late_cancel(tmp_path: Path) -> None:
    # Once the operation started mutating, a cancel must fail loudly (409)
    # instead of pretending it took effect while the restore runs on.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_RESTORE, datetime.now(timezone.utc))
    assert registry.begin_mutation(agent_id) is True

    response = client.post(f"/api/v1/workspaces/{agent_id}/backup-service/update/cancel", headers=_auth_header())

    assert response.status_code == 409
    assert "no longer be cancelled" in json.loads(response.data)["error"]
    assert registry.is_cancel_requested(agent_id) is False


def test_backup_service_update_cancel_finds_nothing_to_cancel_once_the_operation_finished(tmp_path: Path) -> None:
    # The registry keeps the finished record, but a cancel arriving after the
    # end must neither read as success nor as a still-running task: the SPA
    # says there is nothing to cancel for a 404 and "too late" for a 409.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_UPDATE, datetime.now(timezone.utc))
    registry.complete(agent_id)

    response = client.post(f"/api/v1/workspaces/{agent_id}/backup-service/update/cancel", headers=_auth_header())

    assert response.status_code == 404
    assert registry.is_cancel_requested(agent_id) is False


def test_backup_service_configure_refusals_name_the_input_that_was_wrong(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    # The UI words each refusal from its code. This client has no session
    # store, so the workspace belongs to no account.
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)
    _sign_in_as_the_window(client)
    configure_url = f"/api/v1/workspaces/{agent_id}/backup-service/configure"

    def refusal_code(body: dict[str, str]) -> str:
        response = client.post(configure_url, json=body)
        assert response.status_code == 400
        return json.loads(response.data)["code"]

    assert refusal_code({"backup_provider": "CONFIGURE_LATER"}) == "BACKUP_CHOICE_INVALID"
    assert refusal_code({"backup_provider": "NOT_A_PROVIDER"}) == "BACKUP_CHOICE_INVALID"
    assert refusal_code({"backup_provider": "IMBUE_CLOUD"}) == "BACKUP_ACCOUNT_MISSING"
    assert (
        refusal_code({"backup_provider": "API_KEY", "api_key_env": "RESTIC_REPOSITORY=/tmp/repo\nRESTIC_PASSWORD=x\n"})
        == "RESTIC_PASSWORD_SET"
    )


def test_backup_service_disable_unknown_workspace_returns_404(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    resolver = make_resolver_with_data(make_agents_json(AgentId()))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)
    _sign_in_as_the_window(client)

    response = client.post(f"/api/v1/workspaces/{AgentId()}/backup-service/disable")

    assert response.status_code == 404


def test_backup_service_disable_conflicts_with_a_running_operation(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    client = _build_client(tmp_path, resolver, root_concurrency_group=root_concurrency_group)
    _sign_in_as_the_window(client)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.RECOVERY, datetime.now(timezone.utc))

    response = client.post(f"/api/v1/workspaces/{agent_id}/backup-service/disable")

    assert response.status_code == 409


def test_backup_operation_status_unknown_or_wrong_kind_returns_404(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    status_url = f"/api/v1/workspaces/operations/backup/{agent_id}"

    # No operation at all.
    assert client.get(status_url, headers=_auth_header()).status_code == 404

    # Kind segregation: a restart record is not visible through the backup
    # operations endpoint.
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.RECOVERY, datetime.now(timezone.utc))
    assert client.get(status_url, headers=_auth_header()).status_code == 404


def test_backup_operation_status_reports_running_then_done(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_CONFIGURE, datetime.now(timezone.utc))
    status_url = f"/api/v1/workspaces/operations/backup/{agent_id}"

    running = json.loads(client.get(status_url, headers=_auth_header()).data)
    assert running["kind"] == "backup_configure"
    assert running["status"] == "RUNNING"
    assert running["is_done"] is False
    assert running["blocked_chats"] == []

    registry.complete(agent_id)
    done = json.loads(client.get(status_url, headers=_auth_header()).data)
    assert done["is_done"] is True
    assert done["status"] == "DONE"


def test_backup_operation_status_surfaces_blocked_chats(tmp_path: Path) -> None:
    # A failure with the structured blocked-by-running-chats error exposes the
    # chat names so the UI can offer "Stop all chats and retry".
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_UPDATE, datetime.now(timezone.utc))
    registry.fail(agent_id, f"{BLOCKED_BY_RUNNING_CHATS_PREFIX}chat-1,chat-2")

    body = json.loads(client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header()).data)

    assert body["kind"] == "backup_update"
    assert body["is_done"] is False
    assert body["blocked_chats"] == ["chat-1", "chat-2"]


def test_backup_verification_toggle_round_trips(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    _sign_in_as_the_window(client)
    facts_cache = get_state(client.application).workspace_facts_cache
    assert facts_cache is not None
    toggle_url = f"/api/v1/workspaces/{agent_id}/backup-service/verification"

    disabled = client.post(toggle_url, json={"enabled": False})
    assert disabled.status_code == 200
    assert is_backup_verification_enabled(facts_cache, agent_id) is False

    enabled = client.post(toggle_url, json={"enabled": True})
    assert enabled.status_code == 200
    assert is_backup_verification_enabled(facts_cache, agent_id) is True


def test_backup_verification_toggle_requires_the_enabled_field(tmp_path: Path) -> None:
    # A missing ``enabled`` is a structural failure, so spectree rejects it up
    # front with the uniform 422 contract.
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    _sign_in_as_the_window(client)

    response = client.post(f"/api/v1/workspaces/{agent_id}/backup-service/verification", json={})

    assert response.status_code == 422
    errors = json.loads(response.data)["errors"]
    assert any(error["field"] == "enabled" for error in errors)


def test_backup_verification_toggle_unknown_workspace_returns_404(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())
    _sign_in_as_the_window(client)

    response = client.post(f"/api/v1/workspaces/{AgentId()}/backup-service/verification", json={"enabled": False})

    assert response.status_code == 404


@pytest.mark.parametrize("is_over_the_local_socket", [False, True], ids=["bearer", "local-socket"])
@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("configure", {"backup_provider": "IMBUE_CLOUD"}),
        ("disable", None),
        ("verification", {"enabled": False}),
    ],
)
def test_an_agent_is_told_that_backups_are_changed_in_the_window(
    tmp_path: Path, route: str, body: dict[str, object] | None, is_over_the_local_socket: bool
) -> None:
    """The permission to manage a workspace's backups does not cover what the window composes."""
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    facts_cache = get_state(client.application).workspace_facts_cache
    assert facts_cache is not None

    # An agent reaches the API through the gateway, with the bearer, or over the local socket, with no credential.
    response = client.post(
        f"/api/v1/workspaces/{agent_id}/backup-service/{route}",
        headers=None if is_over_the_local_socket else _auth_header(),
        environ_base={LOCAL_TRUSTED_ENVIRON_KEY: True} if is_over_the_local_socket else {},
        json=body,
    )

    assert response.status_code == 409
    answer = json.loads(response.data)
    assert answer["code"] == "WINDOW_ONLY"
    assert "changed in Imbue Studio's window" in answer["error"]
    assert get_state(client.application).workspace_operation_registry.get(agent_id) is None
    assert is_backup_verification_enabled(facts_cache, agent_id) is True


def test_an_agent_may_still_cancel_an_update_of_the_backup_service(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)
    registry = get_state(client.application).workspace_operation_registry
    registry.start(agent_id, WorkspaceOperationKind.BACKUP_UPDATE, datetime.now(timezone.utc))

    response = client.post(f"/api/v1/workspaces/{agent_id}/backup-service/update/cancel", headers=_auth_header())

    assert response.status_code == 200
    assert registry.is_cancel_requested(agent_id) is True


def test_backup_routes_require_bearer(tmp_path: Path) -> None:
    agent_id = AgentId()
    client = _client_with_workspace(tmp_path, agent_id)

    assert client.get(f"/api/v1/workspaces/{agent_id}/backups").status_code == 401
    assert client.post(f"/api/v1/workspaces/{agent_id}/backup-service/update", json={}).status_code == 401
    assert (
        client.post(f"/api/v1/workspaces/{agent_id}/backup-service/verification", json={"enabled": False}).status_code
        == 401
    )


_CONNECTIONS_ROOT_NAME = "minds-dev-tname"
_CONNECTION_OWNER_ID = "3f2a9c1e-5b7d-4a8e-9c0f-1d2e3f4a5b6c"
_CONNECTION_OWNER_EMAIL = "owner@example.com"


class _ConnectionClientParts(FrozenModel):
    """A desktop client with connections wired up, plus the stores the tests assert on."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: FlaskClient
    connection_store: ConnectionStore
    session_store: MultiAccountSessionStore
    cli: FakeImbueCloudCli
    settings_path: Path
    stub_argv_path: Path


class _FinishedResponse(FrozenModel):
    """A connection add or update driven to its end: the status and body the synchronous route used to answer with."""

    status_code: int
    data: bytes


def _finish_connection_operation(client: FlaskClient, response: TestResponse) -> _FinishedResponse:
    """Poll a 202 handle until the worker ends; anything else is returned as it was answered."""
    if response.status_code != 202:
        return _FinishedResponse(status_code=response.status_code, data=response.data)
    operation_id = json.loads(response.data)["operation_id"]

    def _terminal() -> dict[str, Any] | None:
        polled = client.get(f"/api/v1/desktop/cloud-accounts/operations/{operation_id}", headers=_auth_header())
        assert polled.status_code == 200, polled.data
        info = json.loads(polled.data)
        return info if info["status"] in ("DONE", "FAILED") else None

    info, _poll_count, _elapsed = poll_for_value(_terminal, timeout=20.0, poll_interval=0.05)
    assert info is not None, "the connection operation never ended"
    if info["status"] == "DONE":
        return _FinishedResponse(status_code=200, data=json.dumps(info["account"]).encode())
    body: dict[str, Any] = {"error": info["error"]}
    if info["code"] is not None:
        body["code"] = info["code"]
    return _FinishedResponse(status_code=info["status_code"], data=json.dumps(body).encode())


def _post_connection(parts: _ConnectionClientParts, body: Mapping[str, object]) -> _FinishedResponse:
    """Register a connection and wait for its worker, as the modal does."""
    response = parts.client.post("/api/v1/desktop/cloud-accounts", headers=_auth_header(), json=body)
    return _finish_connection_operation(parts.client, response)


def _put_connection(
    parts: _ConnectionClientParts, instance_name: str, body: Mapping[str, object]
) -> _FinishedResponse:
    """Update a connection's credentials and wait for its worker."""
    response = parts.client.put(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header(), json=body)
    return _finish_connection_operation(parts.client, response)


def _connection_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root_concurrency_group: ConcurrencyGroup,
    resolver: BackendResolverInterface,
    stub_exit_code: int,
    minds_config: MindsConfig | None = None,
    agent_creator: AgentCreator | None = None,
) -> _ConnectionClientParts:
    """The cloud-connection routes' whole environment: a stubbed ``mngr`` on PATH (recording its
    argv, exiting with ``stub_exit_code``), a signed-in account, and the stores."""
    monkeypatch.setenv(MINDS_ROOT_NAME_ENV_VAR, _CONNECTIONS_ROOT_NAME)
    settings_path = stub_mngr_host_dir(monkeypatch, tmp_path, _CONNECTIONS_ROOT_NAME)
    stub_argv_path = tmp_path / "stub-argv.txt"
    install_stub_mngr_on_path(tmp_path / "bin", monkeypatch, f'echo "$@" >> "{stub_argv_path}"\nexit {stub_exit_code}')
    cli = make_fake_imbue_cloud_cli()
    cli.add_account(user_id=_CONNECTION_OWNER_ID, email=_CONNECTION_OWNER_EMAIL)
    data_dir = tmp_path / "minds"
    session_store = make_session_store_for_test(data_dir, cli)
    connection_store = make_connection_store_for_test(data_dir, cli)
    materializer = make_provider_materializer_for_test(
        _CONNECTIONS_ROOT_NAME, connection_store, session_store_account_source(session_store)
    )
    client = _build_client(
        tmp_path,
        resolver,
        imbue_cloud_cli=cli,
        session_store=session_store,
        connection_store=connection_store,
        provider_materializer=materializer,
        minds_config=minds_config,
        agent_creator=agent_creator,
        root_concurrency_group=root_concurrency_group,
    )
    return _ConnectionClientParts(
        client=client,
        connection_store=connection_store,
        session_store=session_store,
        cli=cli,
        settings_path=settings_path,
        stub_argv_path=stub_argv_path,
    )


def _modal_connection_body(owner: str) -> dict[str, str]:
    return {
        "backend": "modal",
        "alias": "eval modal",
        "owner": owner,
        "modal_token_id": "ak-token-id-1234",
        "modal_token_secret": "as-token-secret",
    }


def test_create_local_modal_connection_writes_its_block_after_a_successful_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )

    response = _post_connection(parts, _modal_connection_body("local"))

    assert response.status_code == 200, response.data
    body = json.loads(response.data)
    assert body["backend"] == "modal" and body["alias"] == "eval modal" and body["region"] == ""
    assert body["identifier"] == "ak-t…1234"
    assert body["owner_user_id"] == "local" and body["is_region_pinned"] is False
    instance_name = body["name"]
    assert instance_name.startswith("modal_")
    # The token was validated with one listing on the freshly-written instance.
    assert f"list --provider {instance_name} --format json" in parts.stub_argv_path.read_text()
    block = tomllib.loads(parts.settings_path.read_text())["providers"][instance_name]
    assert block["token_secret"] == "as-token-secret"
    assert block["user_id"] == instance_name.removeprefix("modal_")
    # A local-profile connection is never pushed.
    assert parts.cli.document_push_count == 0
    (view,) = parts.connection_store.list_all_views()
    assert view.owner_user_id == "local"


def test_create_local_modal_connection_may_name_its_modal_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The evals harness names the trial's environment after its stamped user id; the block carries it."""
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )
    body = {**_modal_connection_body("local"), "modal_user_id": "evals-ci-20261015-abcdef"}

    response = _post_connection(parts, body)

    assert response.status_code == 200, response.data
    instance_name = json.loads(response.data)["name"]
    block = tomllib.loads(parts.settings_path.read_text())["providers"][instance_name]
    assert block["user_id"] == "evals-ci-20261015-abcdef"
    (view,) = parts.connection_store.list_all_views()
    assert view.placement == {"user_id": "evals-ci-20261015-abcdef"}


def test_create_connection_refuses_a_modal_namespace_under_an_account_or_in_a_bad_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )
    protect_account_for_test(parts.cli, parts.connection_store.paths, _CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL)

    under_account = _post_connection(
        parts, {**_modal_connection_body(_CONNECTION_OWNER_ID), "modal_user_id": "evals-ci-1"}
    )
    assert under_account.status_code == 400, under_account.data
    assert json.loads(under_account.data) == {
        "error": "modal_user_id is for this-device-only connections",
        "field": "modal_user_id",
    }
    for bad_user_id in ("-leading-dash", "a" * 49, "has space", ""):
        bad_shape = _post_connection(parts, {**_modal_connection_body("local"), "modal_user_id": bad_user_id})
        if bad_user_id == "":
            # Blank means "not named": the id-derived namespace, like an omitted field.
            assert bad_shape.status_code == 200, bad_shape.data
            continue
        assert bad_shape.status_code == 400, bad_user_id
        assert json.loads(bad_shape.data)["field"] == "modal_user_id"
    assert len(parts.connection_store.list_all_views()) == 1


def test_create_connection_answers_503_and_drops_the_row_when_the_account_listing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A failed listing writes no block, so the route must not blame the credentials for the missing instance."""
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )
    parts.session_store.invalidate_identity_cache()
    parts.cli.is_auth_list_failing = True

    response = _post_connection(parts, _modal_connection_body("local"))

    assert response.status_code == 503, response.data
    assert json.loads(response.data)["code"] == "account_listing_failed"
    assert "signed-in accounts" in json.loads(response.data)["error"]
    assert parts.connection_store.list_all_views() == []
    # No validation ran against the instance whose block was never written (the stub was never invoked).
    assert not parts.stub_argv_path.exists()


def test_create_connection_answers_503_when_the_account_listing_fails_for_an_account_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A failed listing reads like no accounts; the route must not tell a signed-in owner they are signed out."""
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )
    protect_account_for_test(parts.cli, parts.connection_store.paths, _CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL)
    parts.session_store.invalidate_identity_cache()
    parts.cli.is_auth_list_failing = True

    response = _post_connection(parts, _modal_connection_body(_CONNECTION_OWNER_ID))

    assert response.status_code == 503, response.data
    assert "signed-in accounts" in json.loads(response.data)["error"]
    assert parts.connection_store.list_all_views() == []
    assert not parts.stub_argv_path.exists()


_GCP_SERVICE_ACCOUNT_KEY_JSON = json.dumps(
    {"type": "service_account", "client_email": "svc@proj.iam.gserviceaccount.com"}
)


@pytest.mark.parametrize(
    ("body", "expected_prepare", "expected_placement"),
    [
        (
            {
                "backend": "aws",
                "region": "us-west-2",
                "aws_access_key_id": "AKIA1234EXAMPLE9",
                "aws_secret_access_key": "s",
            },
            "aws prepare --provider {instance} --region us-west-2",
            {"default_region": "us-west-2", "default_instance_type": DEFAULT_AWS_INSTANCE_TYPE},
        ),
        (
            {
                "backend": "gcp",
                "region": "us-central1-a",
                "gcp_service_account_key_json": _GCP_SERVICE_ACCOUNT_KEY_JSON,
            },
            "gcp prepare --provider {instance}",
            {"default_zone": "us-central1-a", "default_machine_type": DEFAULT_GCP_MACHINE_TYPE},
        ),
        (
            {
                "backend": "azure",
                "region": "eastus",
                "azure_subscription_id": "sub",
                "azure_tenant_id": "ten",
                "azure_client_id": "cli",
                "azure_client_secret": "sec",
            },
            "azure prepare --provider {instance}",
            {"default_region": "eastus", "default_vm_size": DEFAULT_AZURE_VM_SIZE},
        ),
    ],
    ids=["aws", "gcp", "azure"],
)
def test_create_vps_connection_runs_prepare_on_its_instance_and_pins_the_placement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root_concurrency_group: ConcurrencyGroup,
    body: dict[str, str],
    expected_prepare: str,
    expected_placement: dict[str, str],
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )

    response = _post_connection(parts, {**body, "alias": "team cloud", "owner": "local"})

    assert response.status_code == 200, response.data
    summary = json.loads(response.data)
    instance_name = summary["name"]
    assert instance_name.startswith(f"{body['backend']}_")
    assert summary["is_region_pinned"] is True and summary["owner_user_id"] == "local"
    assert expected_prepare.format(instance=instance_name) in parts.stub_argv_path.read_text()
    block = tomllib.loads(parts.settings_path.read_text())["providers"][instance_name]
    assert {key: block[key] for key in expected_placement} == expected_placement
    if body["backend"] == "azure":
        assert block["resource_group"] == f"mngr-{instance_name.removeprefix('azure_')}-eastus"


@pytest.mark.parametrize(
    ("body", "expected_prepare", "expected_block_keys", "forbidden_block_keys", "expected_placement"),
    [
        (
            {"backend": "aws", "region": "us-west-2", "credential_source": "local_profile", "aws_profile": "work"},
            "aws prepare --provider {instance} --region us-west-2",
            {"aws_profile": "work"},
            ("aws_access_key_id", "aws_secret_access_key"),
            {"default_region": "us-west-2", "default_instance_type": DEFAULT_AWS_INSTANCE_TYPE, "aws_profile": "work"},
        ),
        (
            {
                "backend": "azure",
                "region": "eastus",
                "credential_source": "local_profile",
                "azure_subscription_id": "sub-0123456789",
                "azure_tenant_id": "tenant-1",
            },
            "azure prepare --provider {instance}",
            {"subscription_id": "sub-0123456789", "tenant_id": "tenant-1", "use_azure_cli_login": True},
            ("client_id", "client_secret"),
            {"default_region": "eastus", "default_vm_size": DEFAULT_AZURE_VM_SIZE, "tenant_id": "tenant-1"},
        ),
        (
            {"backend": "modal", "credential_source": "local_profile", "modal_profile": "work"},
            "list --provider {instance} --format json",
            {"modal_profile": "work"},
            ("token_id", "token_secret"),
            {"modal_profile": "work"},
        ),
    ],
    ids=["aws", "azure", "modal"],
)
def test_create_local_profile_connection_writes_a_block_naming_the_login_and_no_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root_concurrency_group: ConcurrencyGroup,
    body: dict[str, str],
    expected_prepare: str,
    expected_block_keys: dict[str, object],
    forbidden_block_keys: tuple[str, ...],
    expected_placement: dict[str, str],
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )
    protect_account_for_test(parts.cli, parts.connection_store.paths, _CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL)

    response = _post_connection(parts, {**body, "alias": "work cloud", "owner": _CONNECTION_OWNER_ID})

    assert response.status_code == 200, response.data
    summary = json.loads(response.data)
    instance_name = summary["name"]
    assert summary["credential_source"] == "local_profile"
    assert expected_prepare.format(instance=instance_name) in parts.stub_argv_path.read_text()
    block = tomllib.loads(parts.settings_path.read_text())["providers"][instance_name]
    assert {key: block[key] for key in expected_block_keys} == expected_block_keys
    assert not any(key in block for key in forbidden_block_keys)
    # The login rides the synced metadata in plaintext; the document carries no payload at all.
    (stored,) = parts.cli.sync_documents_by_email[_CONNECTION_OWNER_EMAIL]["connection"].values()
    assert stored["encrypted_payload"] is None
    assert {key: stored["metadata"]["placement"][key] for key in expected_placement} == expected_placement
    assert stored["metadata"]["credential_source"] == "local_profile"


def test_create_local_profile_connection_rejects_gcp_a_blank_profile_and_an_unknown_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )

    gcp = _post_connection(
        parts,
        {
            "backend": "gcp",
            "alias": "g",
            "owner": "local",
            "region": "us-central1-a",
            "credential_source": "local_profile",
        },
    )
    assert gcp.status_code == 400 and json.loads(gcp.data)["field"] == "credential_source"
    blank_profile = _post_connection(
        parts, {"backend": "modal", "alias": "m", "owner": "local", "credential_source": "local_profile"}
    )
    assert blank_profile.status_code == 400 and json.loads(blank_profile.data)["field"] == "modal_profile"
    half_azure = _post_connection(
        parts,
        {
            "backend": "azure",
            "alias": "a",
            "owner": "local",
            "region": "eastus",
            "credential_source": "local_profile",
            "azure_subscription_id": "sub",
        },
    )
    assert half_azure.status_code == 400 and json.loads(half_azure.data)["field"] == "azure_subscription_id"
    unknown = _post_connection(
        parts, {"backend": "modal", "alias": "m", "owner": "local", "credential_source": "vault", "modal_profile": "w"}
    )
    assert unknown.status_code == 400 and json.loads(unknown.data)["field"] == "credential_source"
    assert parts.connection_store.list_all_views() == []
    assert not parts.stub_argv_path.exists()


def test_local_profiles_route_lists_this_machines_logins_per_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )
    (tmp_path / "aws-config").write_text("[profile work]\nregion = eu-west-1\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws-credentials"))

    response = parts.client.get("/api/v1/desktop/cloud-accounts/local-profiles?backend=aws", headers=_auth_header())

    assert response.status_code == 200, response.data
    assert json.loads(response.data) == {
        "backend": "aws",
        "profiles": [
            {
                "name": "work",
                "label": "work",
                "region": "eu-west-1",
                "tenant_id": None,
                "subscription_id": None,
                "unusable_reason": "",
            }
        ],
    }
    unknown = parts.client.get("/api/v1/desktop/cloud-accounts/local-profiles?backend=nope", headers=_auth_header())
    assert unknown.status_code == 400


def test_recheck_route_bounces_discovery_for_a_known_connection_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )
    created = _post_connection(
        parts,
        {
            "backend": "modal",
            "alias": "m",
            "owner": "local",
            "credential_source": "local_profile",
            "modal_profile": "w",
        },
    )
    assert created.status_code == 200, created.data
    instance_name = json.loads(created.data)["name"]

    # No forward supervisor is wired in tests, so the bounce is a no-op; the route still answers.
    response = parts.client.post(f"/api/v1/desktop/cloud-accounts/{instance_name}/recheck", headers=_auth_header())
    assert response.status_code == 200, response.data
    missing = parts.client.post(
        "/api/v1/desktop/cloud-accounts/modal_" + "0" * 32 + "/recheck", headers=_auth_header()
    )
    assert missing.status_code == 404


_AWS_SSH_RANGE_WARNING: Final[str] = (
    "WARNING: AWS allowed_ssh_cidrs includes 0.0.0.0/0; auto-created security group 'mngr-aws' will permit SSH "
    "from the public internet."
)
_AWS_WRONG_SECRET_KEY_FAILURE: Final[str] = (
    "mngr aws prepare for region us-west-2 failed (exit code 1):\n"
    f"{_AWS_SSH_RANGE_WARNING}\n"
    "Error: VPS API error 401: AuthFailure: AWS was not able to validate the provided access credentials"
)
_GCP_MISSING_FIREWALL_PERMISSION_FAILURE: Final[str] = (
    "mngr gcp prepare for provider gcp_61841d60eb37466580bc125c17e6332b failed (exit code 1):\n"
    "WARNING: GCP allowed_ssh_cidrs includes 0.0.0.0/0; firewall rule 'mngr-gcp-ssh' will permit SSH from the "
    "public internet.\n"
    "Error: VPS API error 403: POST https://compute.googleapis.com/compute/v1/projects/imbue-mngr-ci/global/firewalls: "
    "Required 'compute.firewalls.create' permission for "
    "'projects/imbue-mngr-ci/global/firewalls/mngr-gcp-ssh-published'"
)


def test_credentials_rejected_message_says_aws_did_not_accept_pasted_keys() -> None:
    message = _credentials_rejected_message(
        ConnectionBackend.AWS, ConnectionCredentialSource.PASTED, _AWS_WRONG_SECRET_KEY_FAILURE
    )

    assert message == (
        "AWS didn't accept these keys. Check the access key ID and the secret access key, then try again."
        "\n\nNothing was saved."
    )


def test_credentials_rejected_message_names_the_permission_the_credentials_lack() -> None:
    message = _credentials_rejected_message(
        ConnectionBackend.GCP, ConnectionCredentialSource.PASTED, _GCP_MISSING_FIREWALL_PERMISSION_FAILURE
    )

    assert message == (
        "These credentials can't set up GCP for Imbue Studio: they lack the compute.firewalls.create permission. "
        "Grant it, or ask an administrator to run `mngr gcp prepare` once, then try again."
        "\n\nNothing was saved."
    )


@pytest.mark.parametrize(
    ("backend", "credential_source", "error_line"),
    [
        # Neither a refused key pair nor a missing permission.
        (
            ConnectionBackend.AZURE,
            ConnectionCredentialSource.PASTED,
            "Error: VPS API error 500: The server encountered an internal error",
        ),
        # Refusals with the same statuses, but without the cloud's own words for the two this app knows.
        (
            ConnectionBackend.AWS,
            ConnectionCredentialSource.PASTED,
            "Error: VPS API error 401: SignatureDoesNotMatch: The request signature does not match",
        ),
        (
            ConnectionBackend.AWS,
            ConnectionCredentialSource.PASTED,
            "Error: VPS API error 403: UnauthorizedOperation: You are not authorized to perform this operation",
        ),
        # A login on this device has no pasted keys to check.
        (
            ConnectionBackend.AWS,
            ConnectionCredentialSource.LOCAL_PROFILE,
            "Error: VPS API error 401: AuthFailure: AWS was not able to validate the provided access credentials",
        ),
    ],
)
def test_credentials_rejected_message_keeps_the_commands_own_words_for_any_other_failure(
    backend: ConnectionBackend, credential_source: ConnectionCredentialSource, error_line: str
) -> None:
    header = "mngr prepare for provider instance_77012 failed (exit code 1):"

    message = _credentials_rejected_message(
        backend, credential_source, f"{header}\n{_AWS_SSH_RANGE_WARNING}\n{error_line}"
    )

    assert message == (
        f"Account setup failed: {header}\n{error_line}"
        "\n\nNothing was saved; fix the keys or permissions and try again."
    )


def test_credentials_rejected_message_leaves_out_every_warning_line() -> None:
    command_failure = (
        "mngr azure prepare for provider azure_52907 failed (exit code 1):\n"
        "WARNING: Azure allowed_ssh_cidrs includes 0.0.0.0/0; NSG 'mngr-azure' will permit SSH from the public "
        "internet.\n"
        "Registering resource providers\n"
        "WARNING: Resource provider Microsoft.Network is still registering\n"
        "WARNING: Resource provider Microsoft.Compute is still registering\n"
        "Error: Timed out waiting for the resource group"
    )

    message = _credentials_rejected_message(
        ConnectionBackend.AZURE, ConnectionCredentialSource.PASTED, command_failure
    )

    assert "WARNING" not in message
    assert message == (
        "Account setup failed: mngr azure prepare for provider azure_52907 failed (exit code 1):\n"
        "Registering resource providers\n"
        "Error: Timed out waiting for the resource group"
        "\n\nNothing was saved; fix the keys or permissions and try again."
    )


def test_credentials_rejected_message_recognizes_a_refusal_behind_several_warnings() -> None:
    command_failure = _AWS_WRONG_SECRET_KEY_FAILURE.replace(
        _AWS_SSH_RANGE_WARNING, f"{_AWS_SSH_RANGE_WARNING}\nWARNING: Could not read the region preference"
    )

    message = _credentials_rejected_message(ConnectionBackend.AWS, ConnectionCredentialSource.PASTED, command_failure)

    assert message.startswith("AWS didn't accept these keys.")
    assert "WARNING" not in message


def test_create_connection_says_what_to_do_when_aws_does_not_accept_the_pasted_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 1
    )
    # What the prepare writes to stderr for a wrong secret key: its warning about the SSH range, then the refusal.
    stderr_lines = _AWS_WRONG_SECRET_KEY_FAILURE.splitlines()[1:]
    install_stub_mngr_on_path(
        tmp_path / "bin", monkeypatch, "\n".join(f"echo {shlex.quote(line)} >&2" for line in stderr_lines) + "\nexit 1"
    )

    response = _post_connection(
        parts,
        {
            "backend": "aws",
            "alias": "team aws",
            "owner": "local",
            "region": "us-west-2",
            "aws_access_key_id": "AKIA1234EXAMPLE9",
            "aws_secret_access_key": "wrong-secret-41877",
        },
    )

    assert response.status_code == 502, response.data
    failure = json.loads(response.data)
    assert failure["code"] == "credentials_rejected"
    assert failure["error"] == (
        "AWS didn't accept these keys. Check the access key ID and the secret access key, then try again."
        "\n\nNothing was saved."
    )
    assert parts.connection_store.list_all_views() == []


def test_create_connection_rolls_back_when_the_credentials_fail_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 6
    )

    response = _post_connection(parts, _modal_connection_body("local"))

    assert response.status_code == 502
    assert json.loads(response.data)["code"] == "credentials_rejected"
    assert "Account setup failed" in json.loads(response.data)["error"]
    assert parts.connection_store.list_all_views() == []
    providers = tomllib.loads(parts.settings_path.read_text()).get("providers", {})
    assert not any(name.startswith("modal_") for name in providers)


def test_create_connection_rolls_back_when_the_validation_command_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A failure that is not the provider's own refusal (here: no runnable mngr) must not leave the row or its block."""
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )
    # No mngr anywhere on PATH (every other binary stays reachable), so the spawn itself
    # fails before any exit code.
    (tmp_path / "bin" / MNGR_BINARY).unlink()
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join(
            entry for entry in os.environ["PATH"].split(os.pathsep) if not (Path(entry) / MNGR_BINARY).exists()
        ),
    )

    response = _post_connection(parts, _modal_connection_body("local"))

    assert response.status_code == 500, response.data
    assert parts.connection_store.list_all_views() == []
    providers = tomllib.loads(parts.settings_path.read_text()).get("providers", {})
    assert not any(name.startswith("modal_") for name in providers)


def test_create_synced_connection_requires_an_unlocked_account_with_a_master_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )

    response = _post_connection(parts, _modal_connection_body(_CONNECTION_OWNER_ID))

    assert response.status_code == 409
    assert json.loads(response.data)["code"] == "master_password_required"
    assert "local account" in json.loads(response.data)["error"]
    assert parts.connection_store.list_all_views() == []


def test_create_synced_connection_pushes_the_document_to_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )
    protect_account_for_test(parts.cli, parts.connection_store.paths, _CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL)

    response = _post_connection(parts, _modal_connection_body(_CONNECTION_OWNER_ID))

    assert response.status_code == 200, response.data
    instance_name = json.loads(response.data)["name"]
    documents = parts.cli.sync_documents_by_email[_CONNECTION_OWNER_EMAIL]["connection"]
    (stored,) = documents.values()
    assert stored["metadata"]["alias"] == "eval modal" and stored["revision"] == 1
    assert instance_name == f"modal_{ConnectionId(str(stored['doc_id'])).get_uuid().hex}"
    assert instance_name in tomllib.loads(parts.settings_path.read_text())["providers"]


def test_create_synced_connection_rolls_back_when_the_push_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """Adding a synced connection requires connectivity: a failed push leaves no row, block, or document."""
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )
    protect_account_for_test(parts.cli, parts.connection_store.paths, _CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL)
    parts.cli.is_sync_offline = True

    response = _post_connection(parts, _modal_connection_body(_CONNECTION_OWNER_ID))

    assert response.status_code == 502, response.data
    assert json.loads(response.data)["code"] == "sync_failed"
    assert "Could not sync the connection" in json.loads(response.data)["error"]
    assert parts.connection_store.list_all_views() == []
    assert parts.cli.sync_documents_by_email.get(_CONNECTION_OWNER_EMAIL, {}).get("connection", {}) == {}
    assert not any(
        name.startswith("modal_") for name in tomllib.loads(parts.settings_path.read_text()).get("providers", {})
    )


def test_create_connection_without_an_owner_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """There is no install-wide default account: the window adding a connection names the owner itself."""
    parts = _connection_client(
        tmp_path,
        monkeypatch,
        root_concurrency_group,
        StaticBackendResolver(url_by_agent_and_service={}),
        0,
    )
    protect_account_for_test(parts.cli, parts.connection_store.paths, _CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL)
    body = {key: value for key, value in _modal_connection_body("").items() if key != "owner"}

    response = _post_connection(parts, body)

    assert response.status_code == 400, response.data
    assert json.loads(response.data)["field"] == "owner"
    assert parts.connection_store.list_all_views() == []


def test_create_connection_rejects_an_unknown_owner_a_missing_token_a_blank_alias_and_a_blank_region(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )

    unknown_owner = _post_connection(parts, _modal_connection_body(str(uuid4())))
    assert unknown_owner.status_code == 400
    assert json.loads(unknown_owner.data)["field"] == "owner"
    missing_token = _post_connection(
        parts, {"backend": "modal", "alias": "x", "owner": "local", "modal_token_id": "ak"}
    )
    assert missing_token.status_code == 400
    assert json.loads(missing_token.data)["field"] == "modal_token_id"
    # Spectree's min_length passes a whitespace-only alias; the route rejects it once stripped.
    blank_alias = _post_connection(parts, {**_modal_connection_body("local"), "alias": "  "})
    assert blank_alias.status_code == 400
    assert json.loads(blank_alias.data)["field"] == "alias"
    # Same for a placed backend's region, which Modal bodies do not carry at all.
    blank_region = _post_connection(
        parts,
        {
            "backend": "aws",
            "alias": "work aws",
            "owner": "local",
            "region": "  ",
            "aws_access_key_id": "AKIA1234EXAMPLE9",
            "aws_secret_access_key": "very-secret",
        },
    )
    assert blank_region.status_code == 400
    assert json.loads(blank_region.data)["field"] == "region"
    assert parts.connection_store.list_all_views() == []


def _resolver_with_workspace_on(provider_name: str, agent_id: AgentId) -> MngrCliBackendResolver:
    resolver = MngrCliBackendResolver()
    agent = DiscoveredAgent(
        host_id=HostId.generate(),
        agent_id=agent_id,
        agent_name=AgentName("system-services"),
        provider_name=ProviderInstanceName(provider_name),
        certified_data={"labels": {"is_primary": "true"}},
    )
    resolver.update_agents(ParsedAgentsResult(agent_ids=(agent.agent_id,), discovered_agents=(agent,)))
    return resolver


def _rebuild_with_resolver(
    tmp_path: Path, parts: _ConnectionClientParts, resolver: BackendResolverInterface
) -> _ConnectionClientParts:
    """The same stores behind a fresh client whose discovery view is ``resolver``."""
    session_store = make_session_store_for_test(tmp_path / "minds", parts.cli)
    return _ConnectionClientParts(
        client=_build_client(
            tmp_path,
            resolver,
            imbue_cloud_cli=parts.cli,
            session_store=session_store,
            connection_store=parts.connection_store,
            provider_materializer=make_provider_materializer_for_test(
                _CONNECTIONS_ROOT_NAME, parts.connection_store, session_store_account_source(session_store)
            ),
        ),
        connection_store=parts.connection_store,
        session_store=session_store,
        cli=parts.cli,
        settings_path=parts.settings_path,
        stub_argv_path=parts.stub_argv_path,
    )


def test_delete_connection_refuses_while_a_workspace_uses_it_then_removes_its_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    resolver = MngrCliBackendResolver()
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, resolver, 0)
    created = _post_connection(parts, _modal_connection_body("local"))
    instance_name = json.loads(created.data)["name"]
    busy_parts = _rebuild_with_resolver(tmp_path, parts, _resolver_with_workspace_on(instance_name, AgentId()))

    refused = busy_parts.client.delete(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header())
    assert refused.status_code == 409
    assert json.loads(refused.data)["code"] == "connection_in_use"
    assert json.loads(refused.data)["error"].startswith("A workspace is still on this connection.")
    assert instance_name in tomllib.loads(parts.settings_path.read_text())["providers"]

    removed = parts.client.delete(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header())
    assert removed.status_code == 200
    assert instance_name not in tomllib.loads(parts.settings_path.read_text())["providers"]
    assert parts.connection_store.list_all_views() == []
    unknown = parts.client.delete(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header())
    assert unknown.status_code == 404


def test_delete_account_connection_tombstones_its_document_and_removes_its_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    protect_account_for_test(parts.cli, parts.connection_store.paths, _CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL)
    created = _post_connection(parts, _modal_connection_body(_CONNECTION_OWNER_ID))
    assert created.status_code == 200, created.data
    instance_name = json.loads(created.data)["name"]

    removed = parts.client.delete(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header())

    assert removed.status_code == 200, removed.data
    (stored,) = parts.cli.sync_documents_by_email[_CONNECTION_OWNER_EMAIL]["connection"].values()
    assert stored["state"] == "deleted" and stored["encrypted_payload"] is None and stored["revision"] == 2
    assert parts.connection_store.list_all_views() == []
    assert instance_name not in tomllib.loads(parts.settings_path.read_text())["providers"]


def test_delete_connection_refuses_a_connection_a_newer_app_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    protect_account_for_test(parts.cli, parts.connection_store.paths, _CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL)
    connection_id = ConnectionId.generate()
    parts.cli.seed_connection_document(
        _CONNECTION_OWNER_EMAIL,
        str(connection_id),
        {"connection_format": 99, "backend": "modal", "alias": "from the future", "identifier": "", "placement": {}},
    )
    assert parts.connection_store.pull(_CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL).is_changed is True
    instance_name = provider_instance_name_for_connection(ConnectionBackend.MODAL, connection_id)

    refused = parts.client.delete(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header())

    assert refused.status_code == 409, refused.data
    assert json.loads(refused.data)["code"] == "connection_too_new"
    (view,) = parts.connection_store.list_all_views()
    assert view.connection_id == str(connection_id)


def test_delete_local_connection_refuses_while_an_accounts_records_hold_a_workspace_on_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A workspace on a this-device-only connection may be recorded under an account, so every replica counts."""
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    created = _post_connection(parts, _modal_connection_body("local"))
    instance_name = json.loads(created.data)["name"]
    record_store = parts.session_store.record_store
    assert record_store is not None
    record_store.upsert_local_record(
        _CONNECTION_OWNER_ID,
        _CONNECTION_OWNER_EMAIL,
        ReplicaRecord(
            host_id=str(HostId.generate()),
            agent_id=str(AgentId()),
            display_name="on the device connection",
            provider_kind=instance_name,
            hosting_device_id="this-device",
            device_label="here",
            state=RECORD_STATE_ACTIVE,
        ),
    )

    refused = parts.client.delete(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header())

    assert refused.status_code == 409, refused.data
    assert json.loads(refused.data)["error"].startswith("A workspace is still on this connection.")
    assert instance_name in tomllib.loads(parts.settings_path.read_text())["providers"]


def test_delete_connection_counts_a_workspace_in_both_discovery_and_the_owners_records_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A workspace hosted here is in local discovery AND mirrored into the owner's records: one workspace, not two."""
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    protect_account_for_test(parts.cli, parts.connection_store.paths, _CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL)
    created = _post_connection(parts, _modal_connection_body(_CONNECTION_OWNER_ID))
    assert created.status_code == 200, created.data
    instance_name = json.loads(created.data)["name"]
    hosted_here = AgentId()
    busy_parts = _rebuild_with_resolver(tmp_path, parts, _resolver_with_workspace_on(instance_name, hosted_here))
    record_store = busy_parts.session_store.record_store
    assert record_store is not None
    for agent_id, device_id in ((hosted_here, "this-device"), (AgentId(), None)):
        record_store.upsert_local_record(
            _CONNECTION_OWNER_ID,
            _CONNECTION_OWNER_EMAIL,
            ReplicaRecord(
                host_id=str(HostId.generate()),
                agent_id=str(agent_id),
                display_name="on the connection",
                provider_kind=instance_name,
                hosting_device_id=device_id,
                device_label="somewhere",
                state=RECORD_STATE_ACTIVE,
            ),
        )

    refused = busy_parts.client.delete(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header())

    assert refused.status_code == 409
    # The hosted-here workspace appears in both sources; the other only in the records.
    assert json.loads(refused.data)["error"].startswith("2 workspaces are still on this connection.")


def _rotated_modal_body() -> dict[str, str]:
    return {
        "backend": "modal",
        "alias": "rotated modal",
        "modal_token_id": "ak-token-id-5678",
        "modal_token_secret": "as-rotated-secret",
    }


def _created_synced_modal_connection(parts: _ConnectionClientParts) -> str:
    protect_account_for_test(parts.cli, parts.connection_store.paths, _CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL)
    created = _post_connection(parts, _modal_connection_body(_CONNECTION_OWNER_ID))
    assert created.status_code == 200, created.data
    return json.loads(created.data)["name"]


def test_update_connection_rotates_the_credentials_in_place_and_pushes_the_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    instance_name = _created_synced_modal_connection(parts)

    response = _put_connection(parts, instance_name, _rotated_modal_body())

    assert response.status_code == 200, response.data
    summary = json.loads(response.data)
    assert summary["name"] == instance_name and summary["alias"] == "rotated modal"
    assert summary["identifier"] == "ak-t…5678" and summary["owner_user_id"] == _CONNECTION_OWNER_ID
    block = tomllib.loads(parts.settings_path.read_text())["providers"][instance_name]
    assert block["token_id"] == "ak-token-id-5678" and block["token_secret"] == "as-rotated-secret"
    assert parts.stub_argv_path.read_text().count(f"list --provider {instance_name} --format json") == 2
    (stored,) = parts.cli.sync_documents_by_email[_CONNECTION_OWNER_EMAIL]["connection"].values()
    assert stored["metadata"]["alias"] == "rotated modal" and stored["revision"] == 2
    (record,) = parts.connection_store.list_connections(_CONNECTION_OWNER_ID)
    assert record.validation_rollback is None and record.is_dirty is False


def test_update_connection_switches_a_pasted_connection_to_a_local_profile_and_drops_the_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    instance_name = _created_synced_modal_connection(parts)

    response = _put_connection(
        parts, instance_name, {"backend": "modal", "credential_source": "local_profile", "modal_profile": "work"}
    )

    assert response.status_code == 200, response.data
    summary = json.loads(response.data)
    assert summary["name"] == instance_name and summary["credential_source"] == "local_profile"
    assert summary["identifier"] == "profile work"
    block = tomllib.loads(parts.settings_path.read_text())["providers"][instance_name]
    assert block["modal_profile"] == "work"
    assert "token_id" not in block and "token_secret" not in block
    # The environment the connection's hosts live in is unchanged by the switch.
    assert block["user_id"] == instance_name.removeprefix("modal_")
    (stored,) = parts.cli.sync_documents_by_email[_CONNECTION_OWNER_EMAIL]["connection"].values()
    assert stored["encrypted_payload"] is None and stored["metadata"]["credential_source"] == "local_profile"
    assert stored["metadata"]["placement"]["modal_profile"] == "work"


def test_update_connection_restores_the_previous_credentials_when_the_new_ones_fail_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    instance_name = _created_synced_modal_connection(parts)
    failing_parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 6)

    response = _put_connection(failing_parts, instance_name, _rotated_modal_body())

    assert response.status_code == 502, response.data
    assert "Account setup failed" in json.loads(response.data)["error"]
    block = tomllib.loads(parts.settings_path.read_text())["providers"][instance_name]
    assert block["token_id"] == "ak-token-id-1234"
    (record,) = parts.connection_store.list_connections(_CONNECTION_OWNER_ID)
    assert record.validation_rollback is None and record.metadata["alias"] == "eval modal"
    (stored,) = parts.cli.sync_documents_by_email[_CONNECTION_OWNER_EMAIL]["connection"].values()
    assert stored["revision"] == 1


def test_update_connection_restores_the_previous_credentials_when_the_push_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    instance_name = _created_synced_modal_connection(parts)
    parts.cli.is_sync_offline = True

    response = _put_connection(parts, instance_name, _rotated_modal_body())

    assert response.status_code == 502, response.data
    assert "Could not sync the connection" in json.loads(response.data)["error"]
    block = tomllib.loads(parts.settings_path.read_text())["providers"][instance_name]
    assert block["token_id"] == "ak-token-id-1234"
    (record,) = parts.connection_store.list_connections(_CONNECTION_OWNER_ID)
    assert record.validation_rollback is None and record.metadata["alias"] == "eval modal"


def test_update_connection_answers_409_when_the_connection_was_removed_on_another_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    instance_name = _created_synced_modal_connection(parts)
    (doc_id,) = parts.cli.sync_documents_by_email[_CONNECTION_OWNER_EMAIL]["connection"]
    parts.cli.tombstone_connection_document(_CONNECTION_OWNER_EMAIL, doc_id)

    response = _put_connection(parts, instance_name, _rotated_modal_body())

    assert response.status_code == 409, response.data
    assert json.loads(response.data)["error"] == "This connection was removed on another device."
    assert json.loads(response.data)["code"] == "connection_removed_elsewhere"
    block = tomllib.loads(parts.settings_path.read_text())["providers"][instance_name]
    assert block["token_id"] == "ak-token-id-1234"
    # The restored row is clean, so the next pull retires it like any removal from elsewhere.
    parts.connection_store.pull(_CONNECTION_OWNER_ID, _CONNECTION_OWNER_EMAIL)
    assert parts.connection_store.list_connections(_CONNECTION_OWNER_ID) == []


def test_update_connection_rejects_another_backend_and_a_missing_credential_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    created = _post_connection(parts, _modal_connection_body("local"))
    instance_name = json.loads(created.data)["name"]

    other_backend = _put_connection(
        parts, instance_name, {"backend": "aws", "aws_access_key_id": "AKIA1234EXAMPLE9", "aws_secret_access_key": "s"}
    )
    assert other_backend.status_code == 400
    assert json.loads(other_backend.data)["field"] == "backend"
    missing_secret = _put_connection(parts, instance_name, {"backend": "modal", "modal_token_id": "ak-token-id-5678"})
    assert missing_secret.status_code == 400
    assert json.loads(missing_secret.data)["field"] == "modal_token_id"
    unknown = parts.client.put(
        "/api/v1/desktop/cloud-accounts/modal_" + "0" * 32, headers=_auth_header(), json=_rotated_modal_body()
    )
    assert unknown.status_code == 404
    block = tomllib.loads(parts.settings_path.read_text())["providers"][instance_name]
    assert block["token_id"] == "ak-token-id-1234"


def test_update_connection_keeps_the_alias_when_the_body_leaves_it_out_or_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    created = _post_connection(parts, _modal_connection_body("local"))
    instance_name = json.loads(created.data)["name"]

    credentials_only = {key: value for key, value in _rotated_modal_body().items() if key != "alias"}
    for body in (credentials_only, {**credentials_only, "alias": None}):
        response = _put_connection(parts, instance_name, body)
        assert response.status_code == 200, response.data
        assert json.loads(response.data)["alias"] == "eval modal"


def test_delete_and_update_refuse_a_connection_whose_credentials_are_still_being_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The update route settles the row when its validation ends; a removal meanwhile would be undone by that."""
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    created = _post_connection(parts, _modal_connection_body("local"))
    instance_name = json.loads(created.data)["name"]
    (view,) = parts.connection_store.list_all_views()
    parts.connection_store.update_connection(
        LOCAL_PROFILE_USER_ID,
        view.connection_id,
        alias="mid update",
        identifier="ak-t…5678",
        credentials=ConnectionCredentials(token_id="ak-token-id-5678", token_secret=SecretStr("as-rotated-secret")),
    )

    refused_delete = parts.client.delete(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header())
    refused_update = _put_connection(parts, instance_name, _rotated_modal_body())

    for refused in (refused_delete, refused_update):
        assert refused.status_code == 409, refused.data
        assert json.loads(refused.data) == {
            "error": UPDATE_IN_FLIGHT_ON_CONNECTION_MESSAGE,
            "code": "connection_in_use",
        }
    (record,) = parts.connection_store.list_connections(LOCAL_PROFILE_USER_ID)
    assert record.validation_rollback is not None and record.metadata["alias"] == "mid update"
    assert instance_name in tomllib.loads(parts.settings_path.read_text())["providers"]


def test_delete_and_update_refuse_a_connection_whose_registration_is_still_validating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The row exists once the add route answered 202; its worker still has to read it back or roll it back.

    An update meanwhile must not touch the row either: its block is what the
    registration's validation is running against.
    """
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    release_path = tmp_path / "release-validation"
    install_stub_mngr_on_path(tmp_path / "bin", monkeypatch, blocking_release_wait_body(release_path) + "\nexit 0")

    accepted = parts.client.post(
        "/api/v1/desktop/cloud-accounts", headers=_auth_header(), json=_modal_connection_body("local")
    )
    assert accepted.status_code == 202, accepted.data
    instance_name = json.loads(accepted.data)["operation_id"]
    try:
        refused_delete = parts.client.delete(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header())
        refused_update = parts.client.put(
            f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header(), json=_rotated_modal_body()
        )
        (record,) = parts.connection_store.list_connections(LOCAL_PROFILE_USER_ID)
    finally:
        release_path.touch()

    for refused in (refused_delete, refused_update):
        assert refused.status_code == 409, refused.data
        assert json.loads(refused.data) == {
            "error": REGISTRATION_IN_FLIGHT_ON_CONNECTION_MESSAGE,
            "code": "connection_in_use",
        }
    # The refused update never replaced the row the registration is validating.
    assert record.validation_rollback is None and record.metadata["alias"] == "eval modal"
    registered = _finish_connection_operation(parts.client, accepted)
    assert registered.status_code == 200, registered.data
    removed = parts.client.delete(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header())
    assert removed.status_code == 200, removed.data
    assert parts.connection_store.list_all_views() == []


def test_connection_operation_routes_answer_404_for_an_unknown_id_and_replay_the_prepare_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The dialog tails the logs route for the prepare's output; a Modal listing's stdout is JSON, not progress."""
    parts = _connection_client(
        tmp_path, monkeypatch, root_concurrency_group, StaticBackendResolver(url_by_agent_and_service={}), 0
    )
    install_stub_mngr_on_path(
        tmp_path / "bin", monkeypatch, 'echo "stdout-listing-noise"\necho "checking the Modal token" >&2\nexit 0'
    )
    unknown_status = parts.client.get(
        "/api/v1/desktop/cloud-accounts/operations/modal_unknown", headers=_auth_header()
    )
    unknown_logs = parts.client.get(
        "/api/v1/desktop/cloud-accounts/operations/modal_unknown/logs", headers=_auth_header()
    )
    assert unknown_status.status_code == 404, unknown_status.data
    assert unknown_logs.status_code == 404, unknown_logs.data

    accepted = parts.client.post(
        "/api/v1/desktop/cloud-accounts", headers=_auth_header(), json=_modal_connection_body("local")
    )

    assert accepted.status_code == 202, accepted.data
    handle = json.loads(accepted.data)
    assert handle["kind"] == "connection_add"
    operation_id = handle["operation_id"]
    registered = _finish_connection_operation(parts.client, accepted)
    assert registered.status_code == 200, registered.data
    status = json.loads(
        parts.client.get(f"/api/v1/desktop/cloud-accounts/operations/{operation_id}", headers=_auth_header()).data
    )
    assert status["kind"] == "connection_add" and status["is_done"] is True
    assert status["account"]["name"] == operation_id and status["error"] is None
    logs = parts.client.get(f"/api/v1/desktop/cloud-accounts/operations/{operation_id}/logs", headers=_auth_header())
    assert logs.status_code == 200
    text = logs.get_data(as_text=True)
    assert '"checking the Modal token"' in text
    assert "stdout-listing-noise" not in text
    assert '"done": true' in text


def test_update_connection_answers_409_when_its_owner_signs_out_during_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A signout drops the row mid-update; the settlement finds nothing to clear or restore, and the route says so."""
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    instance_name = _created_synced_modal_connection(parts)
    release_path = tmp_path / "release-validation"
    install_stub_mngr_on_path(tmp_path / "bin", monkeypatch, blocking_release_wait_body(release_path) + "\nexit 0")

    accepted = parts.client.put(
        f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header(), json=_rotated_modal_body()
    )
    assert accepted.status_code == 202, accepted.data
    try:
        wait_for(
            lambda: any(
                record.validation_rollback is not None
                for record in parts.connection_store.list_connections(_CONNECTION_OWNER_ID)
            ),
            timeout=10.0,
            poll_interval=0.05,
            error_message="the update never reached its validation",
        )
        parts.connection_store.retain_unpushed_removals(_CONNECTION_OWNER_ID)
    finally:
        release_path.touch()
    response = _finish_connection_operation(parts.client, accepted)

    assert response.status_code == 409, response.data
    assert json.loads(response.data) == {"error": CONNECTION_GONE_DURING_UPDATE_MESSAGE}
    assert parts.connection_store.list_connections(_CONNECTION_OWNER_ID) == []
    assert instance_name not in tomllib.loads(parts.settings_path.read_text())["providers"]


@pytest.mark.parametrize("is_create_on_the_connection", [True, False])
def test_delete_connection_waits_for_a_workspace_still_being_created_on_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root_concurrency_group: ConcurrencyGroup,
    is_create_on_the_connection: bool,
) -> None:
    """A create holds no record until `mngr create` returns, so the gate reads the creates in flight too."""
    parts = _connection_client(tmp_path, monkeypatch, root_concurrency_group, MngrCliBackendResolver(), 0)
    created = _post_connection(parts, _modal_connection_body("local"))
    instance_name = json.loads(created.data)["name"]
    in_flight_provider = instance_name if is_create_on_the_connection else "docker"
    busy_parts = _connection_client(
        tmp_path,
        monkeypatch,
        root_concurrency_group,
        MngrCliBackendResolver(),
        0,
        agent_creator=make_in_flight_agent_creator(
            tmp_path,
            root_concurrency_group,
            (InFlightCreateAttempt(provider_instance_name=in_flight_provider, host_name="still-creating"),),
        ),
    )

    response = busy_parts.client.delete(f"/api/v1/desktop/cloud-accounts/{instance_name}", headers=_auth_header())

    if is_create_on_the_connection:
        assert response.status_code == 409, response.data
        assert json.loads(response.data)["error"] == CREATE_IN_FLIGHT_ON_CONNECTION_MESSAGE
        assert json.loads(response.data)["code"] == "connection_in_use"
        assert instance_name in tomllib.loads(parts.settings_path.read_text())["providers"]
    else:
        assert response.status_code == 200, response.data
        assert instance_name not in tomllib.loads(parts.settings_path.read_text())["providers"]


class _NameConflictAgentCreator(_RecordingAgentCreator):
    """Recording creator whose ``start_create_attempt`` always reports an in-flight name conflict."""

    def start_create_attempt(
        self,
        repo_source: str,
        host_name: str = "",
        display_name: str = "",
        branch: str = "",
        launch_mode: LaunchMode = LaunchMode.DOCKER,
        account_email: str = "",
        branch_or_tag: str = "",
        region: str = "",
        cloud_account: str = "",
        instance_type: str = "",
        machine_size: MachineSizeSelection | None = None,
        modal_sandbox_timeout_seconds: int | None = None,
        on_created: Callable[[AgentId, HostId], None] | None = None,
        backup_request: BackupSetupRequest | None = None,
        color: str | None = None,
        docker_runtime: DockerRuntime = DockerRuntime.RUNC,
        original_minds_version: str = "",
        account_id: str = "",
        is_machine_on_doorway: bool = False,
        initial_data: WorkspaceInitialData | None = None,
        write_record: Callable[[AgentId, HostId], None] | None = None,
        app_source: AppSource | None = None,
    ) -> CreateAttemptId:
        raise WorkspaceNameInUseError(
            "A machine named 'contended' is already being created. "
            "Wait for that create attempt to finish or pick a different name."
        )


def test_create_workspace_in_flight_name_conflict_returns_409(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _NameConflictAgentCreator(
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
    )
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "host_name": "contended"},
    )

    assert response.status_code == 409
    body = json.loads(response.data)
    assert body["field"] == "host_name"
    assert "already being created" in body["error"]


class _InFlightNamesRecordingCreator(_RecordingAgentCreator):
    """Recording creator that also reports fixed in-flight names (any provider)."""

    fixed_in_flight_names: tuple[str, ...] = ()

    def live_in_flight_host_names(self, provider_instance_name: str | None = None) -> set[str]:
        del provider_instance_name
        return {name.casefold() for name in self.fixed_in_flight_names}


def test_create_workspace_auto_namer_avoids_in_flight_names(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # ``workspace`` is known to discovery and ``workspace-2`` is held by a
    # live in-flight create attempt (invisible to discovery); the automatic name
    # must skip both and be ``workspace-3``.
    existing_id = AgentId()
    resolver = make_resolver_with_data(
        make_agents_json(existing_id, labels={"is_primary": "true"}, host_name="workspace"),
    )
    creator = _InFlightNamesRecordingCreator(
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        root_concurrency_group=root_concurrency_group,
        system_interface_health_tracker=SystemInterfaceHealthTracker(),
        fixed_in_flight_names=("workspace-2",),
    )
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, resolver=resolver, agent_creator=creator)

    response = client.post("/api/v1/workspaces", headers=_auth_header(), json={"git_url": "https://example/repo"})

    assert response.status_code == 202
    assert str(creator.last_call["host_name"]) == "workspace-3"


def test_create_workspace_threads_account_id_to_start_create_attempt(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # The account id must reach start_create_attempt so the pending-create-attempt record
    # (the crash-safe association) can carry it.
    creator, client = _recording_creator_and_client_under_account(
        tmp_path, root_concurrency_group, user_id="user-77120", email="user-77120@example.com"
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "host_name": "with-account", "account_id": "user-77120"},
    )

    assert response.status_code == 202
    assert creator.last_call["account_id"] == "user-77120"


def test_create_workspace_under_an_account_defaults_to_imbue_backups(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """A create that names an account and no backup provider is backed up like one from the form.

    Every agent-driven create leaves the backup fields out, so without this
    default a workspace created from inside another came up with no backups
    until the user enabled them by hand.
    """
    creator, client = _recording_creator_and_client_under_account(
        tmp_path, root_concurrency_group, user_id="user-48213", email="user-48213@example.com"
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "host_name": "backed-up", "account_id": "user-48213"},
    )

    assert response.status_code == 202
    backup_request = _recorded_backup_request(creator)
    assert backup_request.backup_provider is BackupProvider.IMBUE_CLOUD
    assert backup_request.account_email == "user-48213@example.com"


def test_create_workspace_under_no_account_defaults_to_no_backups(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """Without an account there is no backup store to back up to, so the default stays "configure later"."""
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "host_name": "private"},
    )

    assert response.status_code == 202
    backup_request = _recorded_backup_request(creator)
    assert backup_request.backup_provider is BackupProvider.CONFIGURE_LATER


def test_create_workspace_honours_an_explicit_backup_provider_under_an_account(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """The default only fills a body that names no provider; a create that asks for no backups gets none."""
    creator, client = _recording_creator_and_client_under_account(
        tmp_path, root_concurrency_group, user_id="user-59301", email="user-59301@example.com"
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/repo",
            "host_name": "unbacked",
            "account_id": "user-59301",
            "backup_provider": "CONFIGURE_LATER",
        },
    )

    assert response.status_code == 202
    backup_request = _recorded_backup_request(creator)
    assert backup_request.backup_provider is BackupProvider.CONFIGURE_LATER


_LOCAL_CREATE_WITH_BACKUPS: Final[dict[str, str]] = {
    "git_url": "https://example/repo",
    "launch_mode": "DOCKER",
    "backup_provider": "IMBUE_CLOUD",
}


def _client_under_an_account_with_no_master_password(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, *, user_id: str, email: str
) -> tuple[_RecordingAgentCreator, FlaskClient, FakeImbueCloudCli, MindsConfig]:
    """A client whose one signed-in account has no master password and has been asked nothing yet."""
    fake_cli = make_fake_imbue_cloud_cli()
    fake_cli.add_account(user_id=user_id, email=email)
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    minds_config = MindsConfig(data_dir=tmp_path / "minds-config")
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        agent_creator=creator,
        session_store=make_session_store_for_test(tmp_path / "sessions", cli=fake_cli),
        minds_config=minds_config,
    )
    return creator, client, fake_cli, minds_config


# this tests: IF a workspace on this computer is created with backups under an account that has no master password,
# and its owner has not been asked THEN: the create is refused with the sentence an agent passes on, and nothing starts
def test_create_workspace_that_raises_the_master_password_question_is_refused(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator, client, _cli, _minds_config = _client_under_an_account_with_no_master_password(
        tmp_path, root_concurrency_group, user_id="user-30517", email="user-30517@example.com"
    )

    response = client.post(
        "/api/v1/workspaces", headers=_auth_header(), json={**_LOCAL_CREATE_WITH_BACKUPS, "account_id": "user-30517"}
    )

    assert response.status_code == 409
    assert json.loads(response.data) == snapshot(
        {
            "error": "The backups of a workspace that is not on Imbue Cloud, such as one on this computer, can be "
            "restored from another computer only if its account has a master password, and this account has none. "
            "The user sets one in Imbue Studio under Settings > Account, in a window of this account, or declines by "
            "creating such a workspace themselves once, in the app. A create with backups off (backup_provider "
            "CONFIGURE_LATER) or on Imbue Cloud (launch_mode IMBUE_CLOUD) needs no answer.",
            "code": "master_password_required",
        }
    )
    assert creator._last_call is None


# this tests: IF a workspace on Imbue Cloud is created with backups to storage of the user's own under an account
# that has no master password THEN: the create is refused on its backup provider, and nothing starts
def test_create_workspace_on_imbue_cloud_with_own_storage_needs_its_account_to_have_a_master_password(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator, client, _cli, _minds_config = _client_under_an_account_with_no_master_password(
        tmp_path, root_concurrency_group, user_id="user-30519", email="user-30519@example.com"
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/repo",
            "launch_mode": "IMBUE_CLOUD",
            "backup_provider": "API_KEY",
            "backup_api_key_env": "RESTIC_REPOSITORY=s3:https://s3.example/alice-backups\n",
            "account_id": "user-30519",
        },
    )

    assert response.status_code == 400
    body = json.loads(response.data)
    assert body["field"] == "backup_provider"
    assert "only if its account has a master password" in body["error"]
    assert creator._last_call is None


def test_create_workspace_under_an_account_is_refused_by_default_since_its_backups_default_to_on(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """An agent's create names neither a compute nor a backup provider, which is a local create with backups."""
    creator, client, _cli, _minds_config = _client_under_an_account_with_no_master_password(
        tmp_path, root_concurrency_group, user_id="user-30518", email="user-30518@example.com"
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "account_id": "user-30518"},
    )

    assert response.status_code == 409
    assert json.loads(response.data)["code"] == "master_password_required"
    assert creator._last_call is None


def test_create_workspace_is_accepted_once_not_now_is_recorded_for_its_account(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator, client, _cli, minds_config = _client_under_an_account_with_no_master_password(
        tmp_path, root_concurrency_group, user_id="user-30519", email="user-30519@example.com"
    )
    body = {**_LOCAL_CREATE_WITH_BACKUPS, "account_id": "user-30519"}
    assert client.post("/api/v1/workspaces", headers=_auth_header(), json=body).status_code == 409

    minds_config.set_is_master_password_declined_for_local_backups("user-30519", True)
    response = client.post("/api/v1/workspaces", headers=_auth_header(), json=body)

    assert response.status_code == 202, response.data
    assert _recorded_backup_request(creator).backup_provider is BackupProvider.IMBUE_CLOUD


def test_create_workspace_is_accepted_once_its_account_has_a_master_password(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator, client, fake_cli, minds_config = _client_under_an_account_with_no_master_password(
        tmp_path, root_concurrency_group, user_id="user-30520", email="user-30520@example.com"
    )
    body = {**_LOCAL_CREATE_WITH_BACKUPS, "account_id": "user-30520"}
    assert client.post("/api/v1/workspaces", headers=_auth_header(), json=body).status_code == 409

    protect_account_for_test(
        fake_cli, InstallationPaths(data_dir=tmp_path / "sessions"), "user-30520", "user-30520@example.com"
    )
    response = client.post("/api/v1/workspaces", headers=_auth_header(), json=body)

    assert response.status_code == 202, response.data
    assert creator.last_call["account_id"] == "user-30520"
    assert minds_config.get_is_master_password_declined_for_local_backups("user-30520") is False


@pytest.mark.parametrize(
    "changed_fields",
    [
        pytest.param({"backup_provider": "CONFIGURE_LATER"}, id="backups_off"),
        pytest.param(
            {
                "account_id": "",
                "backup_provider": "API_KEY",
                "backup_api_key_env": "RESTIC_REPOSITORY=s3:https://s3.example.com/bucket\n",
            },
            id="no_account",
        ),
    ],
)
def test_create_workspace_that_raises_no_master_password_question_needs_no_answer(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, changed_fields: dict[str, str]
) -> None:
    creator, client, _cli, _minds_config = _client_under_an_account_with_no_master_password(
        tmp_path, root_concurrency_group, user_id="user-30521", email="user-30521@example.com"
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={**_LOCAL_CREATE_WITH_BACKUPS, "account_id": "user-30521", **changed_fields},
    )

    assert response.status_code == 202, response.data
    assert creator._last_call is not None


def _recorded_initial_data(creator: _RecordingAgentCreator) -> WorkspaceInitialData:
    initial_data = creator.last_call["initial_data"]
    assert isinstance(initial_data, WorkspaceInitialData)
    return initial_data


# this tests: IF a workspace is created under an account, with the account's default backups
# THEN: the create is handed initial data built for that account (its profile, the app's release channel and the
# Imbue Cloud destination with no storage), and the hook that writes its record apart from the after-create hook
def test_create_workspace_hands_the_create_initial_data_built_for_the_account(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator, client = _recording_creator_and_client_under_account(
        tmp_path, root_concurrency_group, user_id="user-73190", email="user-73190@example.com"
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "host_name": "handed-over", "account_id": "user-73190"},
    )

    assert response.status_code == 202, response.data
    initial_data = _recorded_initial_data(creator)
    assert initial_data.profile is not None
    assert initial_data.profile["account_id"] == "user-73190"
    assert initial_data.profile["owner_user_id"] == "user-73190"
    assert initial_data.update_settings is not None
    assert initial_data.update_settings.channel == "stable"
    assert initial_data.backups == WorkspaceBackupDestinationRequest(
        destination=WorkspaceBackupDestination.IMBUE_CLOUD, imbue_cloud_storage=None, own_storage=None
    )
    on_created = creator.last_call["on_created"]
    assert isinstance(on_created, CreateOnCreatedCallback)
    assert creator.last_call["write_record"] == on_created.write_record


def test_create_workspace_under_no_account_hands_over_the_devices_profile_and_no_backups(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces", headers=_auth_header(), json={"git_url": "https://example/repo", "host_name": "private"}
    )

    assert response.status_code == 202, response.data
    initial_data = _recorded_initial_data(creator)
    assert initial_data.profile is not None and initial_data.profile["account_id"] == LOCAL_PROFILE_USER_ID
    assert initial_data.backups is not None
    assert initial_data.backups.destination is WorkspaceBackupDestination.NONE


# this tests: IF a create sends its backups to storage of the user's own
# THEN: the initial data carries the repository and the variables as typed, for the workspace to set up from
def test_create_workspace_hands_over_the_users_own_backup_storage_as_typed(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/repo",
            "host_name": "own-storage",
            "backup_provider": "API_KEY",
            "backup_api_key_env": "RESTIC_REPOSITORY=s3:https://s3.example.com/bucket\nAWS_ACCESS_KEY_ID=access-key\n",
        },
    )

    assert response.status_code == 202, response.data
    backups = _recorded_initial_data(creator).backups
    assert backups is not None and backups.destination is WorkspaceBackupDestination.OWN_STORAGE
    assert backups.own_storage == WorkspaceOwnStorage(
        repository="s3:https://s3.example.com/bucket", backend_env={"AWS_ACCESS_KEY_ID": "access-key"}
    )


# this tests: IF the user's own storage names no repository
# THEN: the create is refused on the form's field, before any create attempt starts
def test_create_workspace_refuses_own_backup_storage_that_names_no_repository(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={
            "git_url": "https://example/repo",
            "backup_provider": "API_KEY",
            "backup_api_key_env": "AWS_ACCESS_KEY_ID=access-key\n",
        },
    )

    assert response.status_code == 400
    body = json.loads(response.data)
    assert body["field"] == "backup_api_key_env"
    assert "RESTIC_REPOSITORY" in body["error"]
    assert creator._last_call is None


def test_create_workspace_accepts_and_ignores_the_retired_onboarding_examples_flag(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    """A client from before the creation page stopped showing examples still sends the flag with its create."""
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, agent_creator=creator)

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "host_name": "asked-create", "is_onboarding_driven_by_agent": True},
    )

    assert response.status_code == 202
    assert creator.last_call["host_name"] == "asked-create"


def test_create_workspace_marks_onboarding_complete(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
) -> None:
    # Starting any create is the point past which the first-run start flow is no
    # longer useful, so the front door records it for every surface.
    minds_config = MindsConfig(data_dir=tmp_path / "minds-config")
    creator = _make_recording_creator(tmp_path, root_concurrency_group)
    client = _client_with_agent_creator(
        tmp_path,
        root_concurrency_group,
        agent_creator=creator,
        minds_config=minds_config,
    )

    response = client.post(
        "/api/v1/workspaces",
        headers=_auth_header(),
        json={"git_url": "https://example/repo", "host_name": "first-ever-workspace"},
    )

    assert response.status_code == 202
    assert minds_config.get_is_onboarding_complete() is True


# The stderr an `mngr exec` run really produced against a healthy pre-declutter
# workspace: three warnings about orphaned key dirs for long-gone hosts, and not
# one word about the host that was actually asked for.
_UNRELATED_HOST_WARNINGS = (
    "WARNING: imbue_cloud[imbue_cloud_acct] outer SSH unreachable for host host-a15c1302: "
    "Host not found: host-a15c1302\n"
    "WARNING: imbue_cloud[imbue_cloud_acct] outer SSH unreachable for host host-0b17800a: "
    "Host not found: host-0b17800a\n"
)


def test_describe_mngr_exec_failure_leads_with_the_target_not_the_unrelated_warnings() -> None:
    """The per-agent reason must come first, with the warnings kept behind it.

    Leading with stderr told the caller the hub could not reach *some other*
    workspace's host, which reads as "your box is down" and sent an agent off to
    restore from backups instead of retrying. Dropping the warnings instead would
    trade that for a different loss: they are real diagnostics (these ones are a
    genuine orphaned-key-dir bug), and a caller on another host has no other copy.
    """
    envelope = json.dumps(
        {
            "results": [],
            "failed_agents": [{"agent": "system-services", "error": "Agent system-services not found on host"}],
            "total_executed": 0,
            "total_failed": 1,
        }
    )

    description = _describe_mngr_exec_failure(envelope, _UNRELATED_HOST_WARNINGS)

    assert description.startswith("system-services: Agent system-services not found on host")
    # The warnings survive, in full, behind the verdict.
    assert "outer SSH unreachable for host host-a15c1302" in description
    assert "outer SSH unreachable for host host-0b17800a" in description


def test_describe_mngr_exec_failure_caps_a_runaway_stderr() -> None:
    """Discovery can warn about every unreachable host, so the appended context is bounded."""
    envelope = json.dumps({"results": [], "failed_agents": [{"agent": "a", "error": "boom"}], "total_failed": 1})

    description = _describe_mngr_exec_failure(envelope, "WARNING: noise\n" * 5000)

    assert description.startswith("a: boom")
    assert "truncated" in description
    assert len(description) < 3000


def test_describe_mngr_exec_failure_falls_back_to_stderr_without_an_envelope() -> None:
    """A run that died before emitting JSON still has to report something."""
    assert _describe_mngr_exec_failure("", "mngr: command not found") == "mngr: command not found"


def test_describe_mngr_exec_failure_falls_back_when_no_agent_carries_a_reason() -> None:
    """A well-formed envelope with nothing useful in it must not report an empty reason."""
    envelope = json.dumps({"results": [], "failed_agents": [], "total_executed": 0, "total_failed": 0})

    assert _describe_mngr_exec_failure(envelope, "something went wrong") == "something went wrong"


def test_workspace_sharing_routes_resolve_the_workspace_to_its_machine(tmp_path: Path) -> None:
    """The workspace-keyed sharing routes serve the same documents as the host-keyed shims."""
    agent_id = AgentId()
    client = _sharing_client(tmp_path, agent_id, _fake_sharing_cli())

    by_workspace = client.get(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())
    assert by_workspace.status_code == 200
    assert json.loads(by_workspace.data)["enabled"] is False

    # A legacy host coordinate is accepted at the same route.
    by_host = client.get(f"/api/v1/workspace-sharing/{_TEST_HOST_ID}", headers=_auth_header())
    assert by_host.status_code == 200

    unknown = client.get(f"/api/v1/workspace-sharing/{AgentId()}", headers=_auth_header())
    assert unknown.status_code == 404


def test_workspace_sharing_put_delete_and_readiness_accept_the_workspace_coordinate(tmp_path: Path) -> None:
    """The mutating and readiness workspace-keyed routes resolve to the same machine as the shims."""
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    enabled = client.put(
        f"/api/v1/workspace-sharing/{agent_id}",
        headers=_auth_header(),
        json={"workspace": {"emails": ["viewer@example.com"]}},
    )
    assert enabled.status_code == 200
    assert json.loads(enabled.data)["enabled"] is True
    assert cli.created_shares == [_TEST_HOST_ID]

    readiness = client.get(f"/api/v1/workspace-sharing/{agent_id}/readiness", headers=_auth_header())
    assert readiness.status_code == 200
    assert json.loads(readiness.data)["ready"] is False

    disabled = client.delete(f"/api/v1/workspace-sharing/{agent_id}", headers=_auth_header())
    assert disabled.status_code == 200
    assert json.loads(disabled.data)["enabled"] is False
    assert cli.deleted_shares == [_TEST_HOST_ID]


# Invitations (specs/inviting-granted-visitors/spec.md)


_INVITED_WORKSPACE_NAME: Final[str] = "Robot Butler"


def _invitation_client(
    tmp_path: Path, agent_id: AgentId, cli: FakeSharingCli, extra_service_logs: str = ""
) -> FlaskClient:
    """A sharing client whose workspace is published, carries a display name, and whose shell registered its label."""
    cli.share = _active_share()
    service_logs = {
        str(agent_id): make_service_log("system_interface", "http://localhost:8000", "system_interface-shl1")
        + extra_service_logs
    }
    return _sharing_client(
        tmp_path,
        agent_id,
        cli,
        service_logs=service_logs,
        agent_labels={"is_primary": "true", WORKSPACE_DISPLAY_NAME_LABEL: _INVITED_WORKSPACE_NAME},
    )


def test_workspace_sharing_grants_put_pushes_the_document_to_imbue_cloud_while_published(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        share=_active_share(), mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True)
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": ["viewer@example.com"]}}},
    )

    assert response.status_code == 200
    assert json.loads(response.data)["grants_synced"] is True
    ((account, host_id, document),) = cli.pushed_grants_documents
    assert host_id == _TEST_HOST_ID
    assert document["workspace"]["emails"] == ["viewer@example.com"]


def test_workspace_sharing_grants_put_reports_a_failed_push_as_not_synced(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        share=_active_share(),
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True),
        is_grants_push_failing=True,
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": ["viewer@example.com"]}}},
    )

    # The save itself landed; only the mirror did not.
    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    assert body["grants_synced"] is False


def test_workspace_sharing_grants_put_learns_the_share_from_the_push_and_reads_no_status(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        share=_active_share(),
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True),
        invitation_outcomes_to_return=[
            InvitationOutcomeCliEntry(kind="email", value="viewer@example.com", app="system_interface", outcome=None)
        ],
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": ["viewer@example.com"]}}},
    )

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is True
    assert body["url"] == f"https://{_TEST_HOST_ID}.owner1234.us1.shares.example/"
    assert body["grants_synced"] is True
    assert [(entry["value"], entry["outcome"]) for entry in body["invitation_outcomes"]] == [
        ("viewer@example.com", None)
    ]
    assert cli.share_status_call_count == 0
    assert len(cli.pushed_grants_documents) == 1


def test_workspace_sharing_grants_put_falls_back_to_a_status_read_when_the_push_fails(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        share=_active_share(),
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True),
        is_grants_push_failing=True,
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": ["viewer@example.com"]}}},
    )

    assert response.status_code == 200
    body = json.loads(response.data)
    # The save landed and the switch stays on; only the mirror did not, and the
    # panel has nothing new to learn about invitations.
    assert body["enabled"] is True
    assert body["grants_synced"] is False
    assert body["invitation_outcomes"] is None
    assert cli.share_status_call_count == 1


def test_workspace_sharing_grants_put_treats_a_not_published_refusal_as_unpublished(tmp_path: Path) -> None:
    # The workspace still holds share materials, but the connector says the share
    # is gone (unpublished from another device): the save lands and reports off.
    agent_id = AgentId()
    inactive = _active_share().model_copy_update(to_update(_active_share().field_ref().state, "inactive"))
    cli = _fake_sharing_cli(share=inactive, mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": ["viewer@example.com"]}}},
    )

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["enabled"] is False
    assert body["grants_synced"] is None
    assert body["grants"]["workspace"]["emails"] == ["viewer@example.com"]
    assert cli.share_status_call_count == 0


def test_workspace_sharing_grants_put_pushes_nothing_while_unpublished(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.put(
        f"/api/v1/workspace-sharing/{agent_id}/grants",
        headers=_auth_header(),
        json={"grants": {"workspace": {"emails": ["viewer@example.com"]}}},
    )

    assert response.status_code == 200
    assert json.loads(response.data)["grants_synced"] is None
    assert cli.pushed_grants_documents == []


def test_workspace_sharing_invite_carries_the_targets_link_and_reports_the_outcome(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True))
    client = _invitation_client(tmp_path, agent_id, cli)

    response = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/invitations",
        headers=_auth_header(),
        json={"email": "bob@example.com"},
    )

    assert response.status_code == 200, response.data
    assert json.loads(response.data) == {"outcome": "invited", "invited_at": "2026-09-30T12:00:00+00:00"}
    (call,) = cli.invite_calls
    assert call["email"] == "bob@example.com"
    assert call["user_id"] is None
    assert call["app"] is None
    assert call["link"] == f"https://system_interface-shl1.{_TEST_HOST_ID}.owner1234.us1.shares.example/"
    assert call["workspace_name"] == _INVITED_WORKSPACE_NAME
    # The whole machine is named for what it grants, never after the shell app.
    assert call["app_display_name"] is None


def test_workspace_sharing_invite_carries_the_name_a_person_reads_for_the_app(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True))
    client = _invitation_client(
        tmp_path,
        agent_id,
        cli,
        extra_service_logs=make_service_log(
            "world-of-nonsense", "http://localhost:8100", "world-of-nonsense-fs6k", "World of Nonsense"
        ),
    )

    response = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/invitations",
        headers=_auth_header(),
        json={"email": "bob@example.com", "app": "world-of-nonsense"},
    )

    assert response.status_code == 200, response.data
    (call,) = cli.invite_calls
    assert call["app"] == "world-of-nonsense"
    assert call["app_display_name"] == "World of Nonsense"
    assert call["link"] == f"https://world-of-nonsense-fs6k.{_TEST_HOST_ID}.owner1234.us1.shares.example/"


def test_workspace_sharing_invite_sends_no_app_name_when_the_app_registered_none(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True))
    client = _invitation_client(
        tmp_path,
        agent_id,
        cli,
        extra_service_logs=make_service_log("web", "http://localhost:8100", "web-fs6k"),
    )

    response = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/invitations",
        headers=_auth_header(),
        json={"email": "bob@example.com", "app": "web"},
    )

    assert response.status_code == 200, response.data
    (call,) = cli.invite_calls
    assert call["app"] == "web"
    assert call["app_display_name"] is None


def _out_of_date_error() -> ImbueCloudShareRefusedCliError:
    out_of_date = ImbueCloudShareRefusedCliError("shares invite: refused")
    out_of_date.code = "grants_out_of_date"
    return out_of_date


def test_workspace_sharing_invite_pushes_the_document_and_retries_once_when_out_of_date(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True),
        invite_results=[
            _out_of_date_error(),
            InvitationCliResult(outcome="invited", invited_at="2026-09-30T12:00:00+00:00"),
        ],
    )
    client = _invitation_client(tmp_path, agent_id, cli)

    response = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/invitations", headers=_auth_header(), json={"email": "bob@example.com"}
    )

    assert response.status_code == 200, response.data
    assert json.loads(response.data)["outcome"] == "invited"
    assert len(cli.invite_calls) == 2
    assert len(cli.pushed_grants_documents) == 1


def test_workspace_sharing_invite_reports_a_refusal_by_its_code(tmp_path: Path) -> None:
    agent_id = AgentId()
    not_invitable = ImbueCloudShareRefusedCliError("shares invite: this person has already joined")
    not_invitable.code = "not_invitable"
    cli = _fake_sharing_cli(
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True), invite_results=[not_invitable]
    )
    client = _invitation_client(tmp_path, agent_id, cli)

    refused = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/invitations", headers=_auth_header(), json={"email": "bob@example.com"}
    )
    two_subjects = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/invitations",
        headers=_auth_header(),
        json={"email": "bob@example.com", "user_id": "u-1"},
    )

    assert refused.status_code == 409
    assert json.loads(refused.data)["error"] == "not_invitable"
    assert two_subjects.status_code == 400
    assert len(cli.invite_calls) == 1


def _unverified_error(command: str) -> ImbueCloudEmailNotVerifiedCliError:
    unverified = ImbueCloudEmailNotVerifiedCliError(f"{command}: this action requires a verified email")
    unverified.email = "owner@example.com"
    return unverified


@pytest.mark.parametrize(
    "earlier_results", [[], [_out_of_date_error()]], ids=["first_attempt", "retry_after_out_of_date"]
)
def test_workspace_sharing_invite_names_the_address_an_unverified_granter_must_verify(
    tmp_path: Path, earlier_results: list[ImbueCloudShareRefusedCliError]
) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True),
        invite_results=[*earlier_results, _unverified_error("shares invite")],
    )
    client = _invitation_client(tmp_path, agent_id, cli)

    refused = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/invitations", headers=_auth_header(), json={"email": "bob@example.com"}
    )

    assert refused.status_code == 409
    body = json.loads(refused.data)
    assert body["error"] == "email_not_verified"
    assert body["email"] == "owner@example.com"
    assert len(cli.invite_calls) == len(earlier_results) + 1


def test_workspace_sharing_invite_refuses_an_unpublished_workspace(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path))
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/invitations", headers=_auth_header(), json={"email": "bob@example.com"}
    )

    assert response.status_code == 502
    assert "Publish" in json.loads(response.data)["error"]
    assert cli.invite_calls == []


def test_workspace_sharing_invitation_outcomes_lists_each_entry(tmp_path: Path) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True),
        invitation_outcomes_to_return=[
            InvitationOutcomeCliEntry(
                kind="email",
                value="bob@example.com",
                app="system_interface",
                outcome="invited",
                invited_at="2026-09-30T12:00:00+00:00",
            ),
            InvitationOutcomeCliEntry(
                kind="user", value="u-2", app="notes", outcome="joined", joined_at="2026-09-29T00:00:00+00:00"
            ),
        ],
    )
    client = _invitation_client(tmp_path, agent_id, cli)

    response = client.get(f"/api/v1/workspace-sharing/{agent_id}/invitation-outcomes", headers=_auth_header())

    assert response.status_code == 200, response.data
    outcomes = json.loads(response.data)["outcomes"]
    assert [(entry["app"], entry["value"], entry["outcome"]) for entry in outcomes] == [
        ("system_interface", "bob@example.com", "invited"),
        ("notes", "u-2", "joined"),
    ]
    assert outcomes[1]["joined_at"] == "2026-09-29T00:00:00+00:00"
    assert outcomes[0]["last_visited_at"] is None


def test_workspace_sharing_invitation_outcomes_is_empty_while_unpublished(tmp_path: Path) -> None:
    agent_id = AgentId()
    not_published = ImbueCloudShareRefusedCliError("shares invitation-outcomes: not published")
    not_published.code = "not_published"
    cli = _fake_sharing_cli(
        mngr_caller=_share_probe_caller(tmp_path), invitation_outcomes_error_to_raise=not_published
    )
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.get(f"/api/v1/workspace-sharing/{agent_id}/invitation-outcomes", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data) == {"outcomes": []}


def test_workspace_sharing_mobile_access_link_carries_the_whole_workspaces_link_and_its_name(
    tmp_path: Path,
) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True))
    client = _invitation_client(tmp_path, agent_id, cli)

    response = client.post(f"/api/v1/workspace-sharing/{agent_id}/mobile-access-link", headers=_auth_header())

    assert response.status_code == 200, response.data
    assert json.loads(response.data)["outcome"] == "sent"
    (call,) = cli.mobile_access_link_calls
    assert call["link"] == f"https://system_interface-shl1.{_TEST_HOST_ID}.owner1234.us1.shares.example/"
    assert call["workspace_name"] == _INVITED_WORKSPACE_NAME
    assert call["app_name"] is None


def test_workspace_sharing_mobile_access_link_for_an_app_carries_the_apps_link_and_the_name_the_panel_shows(
    tmp_path: Path,
) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True))
    client = _invitation_client(
        tmp_path,
        agent_id,
        cli,
        extra_service_logs=make_service_log(
            "world-of-nonsense", "http://localhost:8100", "world-of-nonsense-fs6k", "World of Nonsense"
        )
        + make_service_log("web", "http://localhost:8200", "web-fs6k"),
    )

    named = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/mobile-access-link",
        headers=_auth_header(),
        json={"app": "world-of-nonsense"},
    )
    unnamed = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/mobile-access-link", headers=_auth_header(), json={"app": "web"}
    )

    assert named.status_code == 200, named.data
    assert unnamed.status_code == 200, unnamed.data
    named_call, unnamed_call = cli.mobile_access_link_calls
    assert named_call["link"] == f"https://world-of-nonsense-fs6k.{_TEST_HOST_ID}.owner1234.us1.shares.example/"
    assert named_call["app_name"] == "World of Nonsense"
    assert named_call["workspace_name"] == _INVITED_WORKSPACE_NAME
    # An app that registered no display name goes by its service name, as the panel shows it.
    assert unnamed_call["link"] == f"https://web-fs6k.{_TEST_HOST_ID}.owner1234.us1.shares.example/"
    assert unnamed_call["app_name"] == "web"


def test_workspace_sharing_mobile_access_link_leaves_an_app_with_no_link_yet_to_imbue_cloud(tmp_path: Path) -> None:
    # An app registers its address when it first starts; until then the desktop
    # asks with the app's name and no link, which the connector refuses.
    agent_id = AgentId()
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True))
    client = _invitation_client(tmp_path, agent_id, cli)

    response = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/mobile-access-link", headers=_auth_header(), json={"app": "notes"}
    )

    assert response.status_code == 200, response.data
    (call,) = cli.mobile_access_link_calls
    assert call["link"] is None
    assert call["app_name"] == "notes"


def test_workspace_sharing_mobile_access_link_reports_a_refusal_by_its_code(tmp_path: Path) -> None:
    agent_id = AgentId()
    no_link = ImbueCloudShareRefusedCliError("shares mobile-access-link: no link yet")
    no_link.code = "no_workspace_link"
    cli = _fake_sharing_cli(
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True), mobile_access_link_results=[no_link]
    )
    client = _invitation_client(tmp_path, agent_id, cli)

    response = client.post(f"/api/v1/workspace-sharing/{agent_id}/mobile-access-link", headers=_auth_header())

    assert response.status_code == 409
    assert json.loads(response.data)["error"] == "no_workspace_link"


def test_workspace_sharing_mobile_access_link_names_the_address_an_unverified_account_must_verify(
    tmp_path: Path,
) -> None:
    agent_id = AgentId()
    cli = _fake_sharing_cli(
        mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True),
        mobile_access_link_results=[_unverified_error("shares mobile-access-link")],
    )
    client = _invitation_client(tmp_path, agent_id, cli)

    response = client.post(f"/api/v1/workspace-sharing/{agent_id}/mobile-access-link", headers=_auth_header())

    assert response.status_code == 409
    body = json.loads(response.data)
    assert body["error"] == "email_not_verified"
    assert body["email"] == "owner@example.com"


def test_workspace_sharing_mobile_access_link_leaves_an_unshared_workspace_to_imbue_cloud(
    tmp_path: Path,
) -> None:
    # The desktop makes no judgment of its own about the share's state: it asks
    # with no link, and the connector answers the refusal the panel shows.
    agent_id = AgentId()
    not_published = ImbueCloudShareRefusedCliError("shares mobile-access-link: not published")
    not_published.code = "not_published"
    cli = _fake_sharing_cli(mngr_caller=_share_probe_caller(tmp_path), mobile_access_link_results=[not_published])
    client = _sharing_client(tmp_path, agent_id, cli)

    response = client.post(f"/api/v1/workspace-sharing/{agent_id}/mobile-access-link", headers=_auth_header())

    assert response.status_code == 409
    assert json.loads(response.data)["error"] == "not_published"
    (call,) = cli.mobile_access_link_calls
    assert call["link"] is None


_FOLDER_SYNC_DEVICE_ID: Final[str] = "host-0f0e0d0c0b0a09080706050403020100"
_FOLDER_SYNC_START_TIMEOUT_SECONDS: Final[float] = 20.0


def _client_with_folder_syncs(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    workspace_agent_id: AgentId,
    chat_agent_id: AgentId,
) -> tuple[FlaskClient, FolderSyncManager]:
    """A client whose folder syncs run against the stand-in ``mngr`` and a workspace with a chat in it."""
    resolver = ChatInWorkspaceResolver(
        url_by_agent_and_service={}, workspace_agent_id=workspace_agent_id, chat_agent_id=chat_agent_id
    )
    manager = FolderSyncManager(
        concurrency_group=root_concurrency_group,
        mngr_binary=str(write_fake_mngr_pair_script(tmp_path, tmp_path / "argv.json")),
        mngr_host_dir=tmp_path / ".mngr",
        home_dir=tmp_path,
        device_id=_FOLDER_SYNC_DEVICE_ID,
        backend_resolver=resolver,
        store=FolderSyncStore(records_dir=tmp_path / "folder_syncs"),
    )
    app = create_desktop_client(
        auth_store=FileAuthStore(data_directory=tmp_path / "auth"),
        backend_resolver=resolver,
        http_client=None,
        paths=InstallationPaths(data_dir=tmp_path / "minds"),
        minds_api_key=_TEST_KEY,
        mngr_caller=RecordingMngrCaller(),
        folder_sync_manager=manager,
        device_id=_FOLDER_SYNC_DEVICE_ID,
    )
    return app.test_client(), manager


def test_folder_syncs_answers_any_agent_of_the_workspace_with_the_workspaces_syncs(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A chat asks under its own id, and is answered with what is filed under the primary's."""
    workspace_agent_id, chat_agent_id = AgentId(), AgentId()
    client, manager = _client_with_folder_syncs(tmp_path, root_concurrency_group, workspace_agent_id, chat_agent_id)
    local_folder = tmp_path / "notes"
    local_folder.mkdir()
    manager.start(str(workspace_agent_id), str(local_folder), FolderSyncDirection.BOTH, FolderSyncConflict.NEWER)
    try:
        manager.wait_until_started(str(workspace_agent_id), str(local_folder), _FOLDER_SYNC_START_TIMEOUT_SECONDS)
        wait_until_synced(manager, str(workspace_agent_id), str(local_folder), _FOLDER_SYNC_START_TIMEOUT_SECONDS)

        response = client.get(f"/api/v1/agents/{chat_agent_id}/folder-syncs", headers=_auth_header())
    finally:
        manager.stop_all()

    assert response.status_code == 200
    body = json.loads(response.data)
    assert body["device_id"] == _FOLDER_SYNC_DEVICE_ID
    (sync,) = body["syncs"]
    assert sync["local_path"] == str(local_folder)
    assert sync["workspace_path"] == f"~/synced_folders/{_FOLDER_SYNC_DEVICE_ID}{local_folder}"
    assert sync["activity"] == "ACTIVE"
    assert sync["state"] == "SYNCED"
    assert sync["message"] is None
    assert sync["bytes_done"] is None and sync["bytes_total"] is None
    assert sync["direction"] == "BOTH"
    assert sync["conflict"] == "NEWER"


def test_folder_syncs_reports_where_a_turned_off_syncs_copy_was_set_aside(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    workspace_agent_id, chat_agent_id = AgentId(), AgentId()
    client, manager = _client_with_folder_syncs(tmp_path, root_concurrency_group, workspace_agent_id, chat_agent_id)
    local_folder = tmp_path / "notes"
    local_folder.mkdir()
    manager.start(str(workspace_agent_id), str(local_folder), FolderSyncDirection.BOTH, FolderSyncConflict.NEWER)
    manager.wait_until_started(str(workspace_agent_id), str(local_folder), _FOLDER_SYNC_START_TIMEOUT_SECONDS)
    manager.stop(str(workspace_agent_id), str(local_folder))
    assert manager.wait_until_settled(str(workspace_agent_id), str(local_folder), _FOLDER_SYNC_START_TIMEOUT_SECONDS)
    manager.forget(str(workspace_agent_id), str(local_folder))

    response = client.get(f"/api/v1/agents/{workspace_agent_id}/folder-syncs", headers=_auth_header())

    (sync,) = json.loads(response.data)["syncs"]
    assert sync["activity"] == "INACTIVE"
    assert sync["state"] == "STOPPED"
    assert sync["workspace_path"] == f"~/inactive_synced_folders/{_FOLDER_SYNC_DEVICE_ID}{local_folder}"


def test_folder_syncs_refuses_an_agent_this_desktop_does_not_know(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    client, _manager = _client_with_folder_syncs(tmp_path, root_concurrency_group, AgentId(), AgentId())

    response = client.get(f"/api/v1/agents/{AgentId()}/folder-syncs", headers=_auth_header())

    assert response.status_code == 404


def test_folder_syncs_answers_with_none_in_a_build_that_cannot_sync(tmp_path: Path) -> None:
    workspace_agent_id, chat_agent_id = AgentId(), AgentId()
    client, _app = _client_with_chat(tmp_path, workspace_agent_id, chat_agent_id)

    response = client.get(f"/api/v1/agents/{chat_agent_id}/folder-syncs", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data)["syncs"] == []


# Visiting agents: the Share panel's routes onto the workspace's agent-access CLI.


class _VisitingAgentsCaller(WorkspaceDirectoryMngrCaller):
    """A workspace holding share files, also answering every ``agent-access`` exec with ``agent_access_answer``."""

    agent_access_answer: str = Field(default="{}", description="The JSON the CLI prints")
    agent_access_returncode: int = Field(default=0, description="The CLI's exit code")
    agent_access_stderr: str = Field(default="", description="What the CLI says on stderr when it refuses")

    def call(
        self,
        argv: Sequence[str],
        timeout: float | None = None,
        env_overrides: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> MngrCallResult:
        if len(argv) > 2 and "agent-access" in argv[2]:
            RecordingMngrCaller.call(self, argv, timeout=timeout, env_overrides=env_overrides, cwd=cwd)
            envelope = {
                "results": [
                    {
                        "agent": "system-services",
                        "stdout": self.agent_access_answer,
                        "stderr": self.agent_access_stderr,
                        "success": self.agent_access_returncode == 0,
                    }
                ]
            }
            return MngrCallResult(
                returncode=self.agent_access_returncode, stdout=json.dumps(envelope), stderr=self.agent_access_stderr
            )
        return super().call(argv, timeout=timeout, env_overrides=env_overrides, cwd=cwd)


def _visiting_agents_caller(
    tmp_path: Path,
    *,
    is_share_env_present: bool = False,
    agent_access_answer: str = "{}",
    agent_access_returncode: int = 0,
    agent_access_stderr: str = "",
) -> _VisitingAgentsCaller:
    workspace = _share_probe_caller(tmp_path, is_share_env_present=is_share_env_present)
    return _VisitingAgentsCaller(
        work_dir=workspace.work_dir,
        agent_access_answer=agent_access_answer,
        agent_access_returncode=agent_access_returncode,
        agent_access_stderr=agent_access_stderr,
    )


def _is_share_env_present(workspace: WorkspaceDirectoryMngrCaller) -> bool:
    return (workspace.work_dir / "data" / ".secrets" / "share.env").exists()


def _visiting_agents_client(
    tmp_path: Path, agent_id: AgentId, caller: _VisitingAgentsCaller, cli: FakeSharingCli | None = None
) -> FlaskClient:
    sharing_cli = cli if cli is not None else _fake_sharing_cli(mngr_caller=caller)
    resolver = make_resolver_with_data(make_agents_json(agent_id))
    store = _associated_session_store(
        tmp_path, sharing_cli, agent_id, user_id="33333333-3333-3333-3333-333333333333", email="owner@example.com"
    )
    return _build_client(
        tmp_path,
        resolver,
        imbue_cloud_cli=sharing_cli,
        session_store=store,
        client_env_config=_TEST_CLIENT_ENV_CONFIG,
        mngr_caller=caller,
    )


def _agent_access_exec_commands(caller: _VisitingAgentsCaller) -> list[str]:
    """The CLI invocation inside each agent-access exec, without the template-capability check around it."""
    commands: list[str] = []
    for call in caller.calls:
        if len(call) > 2 and "agent-access" in call[2]:
            assert call[2].startswith("if [ -f system/services/share_gateway/src/share_gateway/agent_cli.py ]; then ")
            commands.append(call[2].split("; then ", 1)[1].split("; else ", 1)[0])
    return commands


def test_visiting_agents_list_runs_the_workspaces_cli_and_reports_its_agents(tmp_path: Path) -> None:
    agent_id = AgentId()
    caller = _visiting_agents_caller(
        tmp_path,
        is_share_env_present=True,
        agent_access_answer=json.dumps(
            {
                "agents": [
                    {
                        "agent_id": "va-" + "1" * 32,
                        "name": "Josh Claude",
                        "fingerprint": "SHA256:abc",
                        "scope": "workspace",
                        "granter": "user:33333333-3333-3333-3333-333333333333",
                        "created_at": "2026-10-15T18:00:00+00:00",
                        "expires_at": None,
                        "last_seen_at": None,
                    }
                ]
            }
        ),
    )
    client = _visiting_agents_client(tmp_path, agent_id, caller)

    response = client.get(f"/api/v1/workspace-sharing/{agent_id}/agents", headers=_auth_header())

    assert response.status_code == 200, response.data
    assert json.loads(response.data) == {
        "agents": [
            {
                "agent_id": "va-" + "1" * 32,
                "name": "Josh Claude",
                "fingerprint": "SHA256:abc",
                "scope": "workspace",
                "granter": "user:33333333-3333-3333-3333-333333333333",
                "created_at": "2026-10-15T18:00:00+00:00",
                "expires_at": None,
                "last_seen_at": None,
            }
        ],
        "operations": [],
    }
    assert _agent_access_exec_commands(caller) == ["uv run --no-sync agent-access list --json"]


def test_visiting_agents_invite_publishes_an_unpublished_workspace_then_mints_as_the_owner(tmp_path: Path) -> None:
    agent_id = AgentId()
    caller = _visiting_agents_caller(
        tmp_path,
        is_share_env_present=False,
        agent_access_answer=json.dumps(
            {
                "code": "7K3M-QX9A-2PFH",
                "expires_at": "2026-10-15T18:15:00+00:00",
                "scope": "workspace",
                "granter": "user:33333333-3333-3333-3333-333333333333",
                "auth_origin": "https://auth-x.alpha.example.com",
                "is_published": True,
                "instructions": "Join at https://auth-x.alpha.example.com with 7K3M-QX9A-2PFH",
            }
        ),
    )
    cli = _fake_sharing_cli(mngr_caller=caller)
    client = _visiting_agents_client(tmp_path, agent_id, caller, cli)

    response = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/agents/invites",
        headers=_auth_header(),
        json={"scope": "workspace", "name_hint": "Josh Claude"},
    )

    assert response.status_code == 200, response.data
    body = json.loads(response.data)
    assert body["code"] == "7K3M-QX9A-2PFH" and body["auth_origin"] == "https://auth-x.alpha.example.com"
    assert "7K3M-QX9A-2PFH" in body["instructions"] and body["scope"] == "workspace"
    # The workspace was published first (the share was created and its materials written), then the CLI ran.
    assert len(cli.created_shares) == 1
    assert _is_share_env_present(caller)
    assert _agent_access_exec_commands(caller) == [
        "uv run --no-sync agent-access invite --granter user:33333333-3333-3333-3333-333333333333 "
        "--scope workspace --name-hint 'Josh Claude' --json"
    ]


def test_visiting_agents_invite_does_not_republish_a_published_workspace_and_passes_an_app_scope(
    tmp_path: Path,
) -> None:
    agent_id = AgentId()
    caller = _visiting_agents_caller(
        tmp_path,
        is_share_env_present=True,
        agent_access_answer=json.dumps(
            {
                "code": "C",
                "expires_at": "2026-10-15T18:15:00+00:00",
                "scope": ["chat"],
                "granter": "user:33333333-3333-3333-3333-333333333333",
                "auth_origin": "https://auth-x.alpha.example.com",
                "is_published": True,
                "instructions": "x",
            }
        ),
    )
    cli = _fake_sharing_cli(share=_active_share(), mngr_caller=caller)
    client = _visiting_agents_client(tmp_path, agent_id, caller, cli)

    response = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/agents/invites",
        headers=_auth_header(),
        json={"scope": ["chat"], "expires_in_days": 7},
    )

    assert response.status_code == 200, response.data
    assert json.loads(response.data)["scope"] == ["chat"]
    assert cli.created_shares == []
    assert _agent_access_exec_commands(caller) == [
        "uv run --no-sync agent-access invite --granter user:33333333-3333-3333-3333-333333333333 "
        "--scope chat --expires-in-days 7.0 --json"
    ]


def test_visiting_agents_invite_refuses_when_the_share_never_reached_the_workspace(tmp_path: Path) -> None:
    """The connector holds a share but the workspace has no materials: the CLI's placeholder origin is not handed out."""
    agent_id = AgentId()
    caller = _visiting_agents_caller(
        tmp_path,
        is_share_env_present=False,
        agent_access_answer=json.dumps(
            {
                "code": "C",
                "expires_at": "2026-10-15T18:15:00+00:00",
                "scope": "workspace",
                "granter": "user:33333333-3333-3333-3333-333333333333",
                "auth_origin": "",
                "is_published": False,
                "instructions": "Join at https://<the workspace's address once it is published>",
            }
        ),
    )
    cli = _fake_sharing_cli(share=_active_share(), mngr_caller=caller)
    client = _visiting_agents_client(tmp_path, agent_id, caller, cli)

    response = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/agents/invites", headers=_auth_header(), json={"scope": "workspace"}
    )

    assert response.status_code == 502, response.data
    assert json.loads(response.data)["reason"] == "SHARE_NOT_SET_UP"
    assert cli.created_shares == []


def test_visiting_agents_invite_reports_a_cli_refusal_as_a_bad_request(tmp_path: Path) -> None:
    agent_id = AgentId()
    caller = _visiting_agents_caller(
        tmp_path,
        is_share_env_present=True,
        agent_access_returncode=2,
        agent_access_stderr=json.dumps({"error": "not a grantable app: owner-exec", "kind": "refused"}) + "\n",
    )
    client = _visiting_agents_client(tmp_path, agent_id, caller)

    response = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/agents/invites", headers=_auth_header(), json={"scope": ["owner-exec"]}
    )

    assert response.status_code == 400
    body = json.loads(response.data)
    assert body["reason"] == "AGENT_INVITE_REFUSED"
    # The workspace's own words are kept for the panel's details.
    assert "not a grantable app" in body["error"]


def test_visiting_agents_revoke_runs_the_cli_as_the_owner_and_maps_an_unknown_agent_to_404(tmp_path: Path) -> None:
    agent_id = AgentId()
    caller = _visiting_agents_caller(
        tmp_path, is_share_env_present=True, agent_access_answer=json.dumps({"revoked": "va-" + "1" * 32, "name": "x"})
    )
    client = _visiting_agents_client(tmp_path, agent_id, caller)

    response = client.delete(f"/api/v1/workspace-sharing/{agent_id}/agents/va-{'1' * 32}", headers=_auth_header())

    assert response.status_code == 200, response.data
    assert json.loads(response.data) == {"revoked": "va-" + "1" * 32}
    assert _agent_access_exec_commands(caller) == [
        f"uv run --no-sync agent-access revoke va-{'1' * 32} --revoker user:33333333-3333-3333-3333-333333333333 "
        "--owner --json"
    ]

    caller.agent_access_returncode = 2
    caller.agent_access_stderr = json.dumps({"error": f"no agent va-{'f' * 32}", "kind": "refused"}) + "\n"
    missing = client.delete(f"/api/v1/workspace-sharing/{agent_id}/agents/va-{'f' * 32}", headers=_auth_header())
    assert missing.status_code == 404
    assert json.loads(missing.data)["reason"] == "AGENT_GONE"

    # A value that is not an agent id is refused before anything runs in the workspace.
    malformed = client.delete(f"/api/v1/workspace-sharing/{agent_id}/agents/--json", headers=_auth_header())
    assert malformed.status_code == 400
    assert len(_agent_access_exec_commands(caller)) == 2


def test_visiting_agents_list_passes_on_the_operations_the_workspace_names_and_none_for_an_older_one(
    tmp_path: Path,
) -> None:
    agent_id = AgentId()
    caller = _visiting_agents_caller(
        tmp_path,
        is_share_env_present=True,
        agent_access_answer=json.dumps(
            {"agents": [], "operations": ["grants.apps.write", "invites.read", "invites.cancel", "a.later.one", 7]}
        ),
    )
    client = _visiting_agents_client(tmp_path, agent_id, caller)

    named = client.get(f"/api/v1/workspace-sharing/{agent_id}/agents", headers=_auth_header())

    assert named.status_code == 200, named.data
    assert json.loads(named.data) == {
        "agents": [],
        "operations": ["grants.apps.write", "invites.read", "invites.cancel", "a.later.one"],
    }
    # A template from before the list names nothing, so nothing beyond invite, list and revoke is offered.
    caller.agent_access_answer = json.dumps({"agents": []})
    older = client.get(f"/api/v1/workspace-sharing/{agent_id}/agents", headers=_auth_header())
    assert json.loads(older.data) == {"agents": [], "operations": []}


def test_visiting_agent_edit_runs_the_cli_as_the_owner_and_answers_the_grant_as_it_stands(tmp_path: Path) -> None:
    agent_id = AgentId()
    visiting_id = "va-" + "1" * 32
    edited_grant = {
        "agent_id": visiting_id,
        "name": "Ada Codex",
        "fingerprint": "SHA256:def",
        "scope": ["chat", "files"],
        "granter": "user:owner",
        "created_at": "2026-10-16T09:00:00+00:00",
        "expires_at": None,
        "last_seen_at": None,
    }
    caller = _visiting_agents_caller(
        tmp_path, is_share_env_present=True, agent_access_answer=json.dumps({"agent": edited_grant, "revoked": None})
    )
    client = _visiting_agents_client(tmp_path, agent_id, caller)
    route = f"/api/v1/workspace-sharing/{agent_id}/agents/{visiting_id}"

    added = client.patch(route, headers=_auth_header(), json={"add_apps": ["files"], "remove_apps": ["notes", "web"]})

    assert added.status_code == 200, added.data
    assert json.loads(added.data) == {"agent": edited_grant, "revoked": None}
    assert _agent_access_exec_commands(caller) == [
        f"uv run --no-sync agent-access edit {visiting_id} --editor user:33333333-3333-3333-3333-333333333333 "
        "--owner --add-apps files --remove-apps notes,web --json"
    ]

    # Removing the last app removes the agent, which the workspace answers as a revoke.
    caller.agent_access_answer = json.dumps({"agent": None, "revoked": visiting_id})
    last = client.patch(route, headers=_auth_header(), json={"remove_apps": ["chat", "files"]})
    assert json.loads(last.data) == {"agent": None, "revoked": visiting_id}

    caller.agent_access_returncode = 2
    caller.agent_access_stderr = (
        json.dumps({"error": f"agent {visiting_id} has access to the whole workspace", "kind": "refused"}) + "\n"
    )
    refused = client.patch(route, headers=_auth_header(), json={"remove_apps": ["chat"]})
    assert refused.status_code == 409
    assert json.loads(refused.data)["reason"] == "AGENT_EDIT_REFUSED"
    assert "whole workspace" in json.loads(refused.data)["error"]

    # A value that is not an agent id is refused before anything runs in the workspace.
    malformed = client.patch(
        f"/api/v1/workspace-sharing/{agent_id}/agents/--owner", headers=_auth_header(), json={"add_apps": ["files"]}
    )
    assert malformed.status_code == 400
    assert len(_agent_access_exec_commands(caller)) == 3


def test_visiting_agent_invites_are_listed_and_cancelled_through_the_workspaces_cli(tmp_path: Path) -> None:
    agent_id = AgentId()
    invite_id = "vi-" + "2" * 32
    waiting = {
        "invite_id": invite_id,
        "scope": ["chat"],
        "granter": "user:owner",
        "name_hint": "Ada",
        "created_at": "2026-10-15T18:00:00+00:00",
        "expires_at": "2026-10-16T18:00:00+00:00",
        "grant_expires_at": None,
        "a_later_field": "ignored",
    }
    caller = _visiting_agents_caller(
        tmp_path, is_share_env_present=True, agent_access_answer=json.dumps({"invites": [waiting]})
    )
    client = _visiting_agents_client(tmp_path, agent_id, caller)

    listed = client.get(f"/api/v1/workspace-sharing/{agent_id}/agents/invites", headers=_auth_header())

    assert listed.status_code == 200, listed.data
    assert json.loads(listed.data) == {
        "invites": [{key: value for key, value in waiting.items() if key != "a_later_field"}]
    }

    caller.agent_access_answer = json.dumps({"cancelled": invite_id})
    cancelled = client.delete(
        f"/api/v1/workspace-sharing/{agent_id}/agents/invites/{invite_id}", headers=_auth_header()
    )
    assert cancelled.status_code == 200, cancelled.data
    assert json.loads(cancelled.data) == {"cancelled": invite_id}
    assert _agent_access_exec_commands(caller) == [
        "uv run --no-sync agent-access invites --json",
        f"uv run --no-sync agent-access cancel-invite {invite_id} --canceller "
        "user:33333333-3333-3333-3333-333333333333 --owner --json",
    ]

    caller.agent_access_returncode = 2
    caller.agent_access_stderr = json.dumps({"error": f"no invite {invite_id} is waiting", "kind": "refused"}) + "\n"
    gone = client.delete(f"/api/v1/workspace-sharing/{agent_id}/agents/invites/{invite_id}", headers=_auth_header())
    assert gone.status_code == 404
    assert json.loads(gone.data)["reason"] == "AGENT_INVITE_GONE"

    malformed = client.delete(f"/api/v1/workspace-sharing/{agent_id}/agents/invites/--json", headers=_auth_header())
    assert malformed.status_code == 400
    assert len(_agent_access_exec_commands(caller)) == 3


def test_visiting_agents_on_a_workspace_without_the_cli_answer_409_with_the_update_hint(tmp_path: Path) -> None:
    """The exec's own capability check answers the CLI's refusal shape with kind ``unsupported``."""
    agent_id = AgentId()
    caller = _visiting_agents_caller(
        tmp_path,
        is_share_env_present=True,
        agent_access_returncode=3,
        agent_access_stderr=json.dumps({"error": "predates visiting agents; update it", "kind": "unsupported"}),
    )
    client = _visiting_agents_client(tmp_path, agent_id, caller)

    response = client.get(f"/api/v1/workspace-sharing/{agent_id}/agents", headers=_auth_header())

    assert response.status_code == 409, response.data
    assert json.loads(response.data)["reason"] == "AGENTS_UNSUPPORTED"
    assert "update it" in json.loads(response.data)["error"]


def test_visiting_agents_routes_require_auth_and_a_known_workspace(tmp_path: Path) -> None:
    agent_id = AgentId()
    caller = _visiting_agents_caller(
        tmp_path, is_share_env_present=True, agent_access_answer=json.dumps({"agents": []})
    )
    client = _visiting_agents_client(tmp_path, agent_id, caller)
    assert client.get(f"/api/v1/workspace-sharing/{agent_id}/agents").status_code == 401
    assert client.get(f"/api/v1/workspace-sharing/{AgentId()}/agents", headers=_auth_header()).status_code == 404
    # A legacy machine coordinate resolves to the machine's agent, as on every sharing route; an unknown one is 404.
    assert client.get(f"/api/v1/workspace-sharing/{_TEST_HOST_ID}/agents", headers=_auth_header()).status_code == 200
    unknown_host = client.get(f"/api/v1/workspace-sharing/host-{'f' * 32}/agents", headers=_auth_header())
    assert unknown_host.status_code == 404, unknown_host.data
    # Only the resolved coordinate reached the workspace's CLI.
    assert len(_agent_access_exec_commands(caller)) == 1


class _PlacementSeededResolver(StaticBackendResolver):
    """Static resolver carrying the display info and labels the workspace listing reads."""

    display_info_by_agent_id: dict[str, AgentDisplayInfo] = Field(default_factory=dict, frozen=True)
    labels_by_agent_id: dict[str, dict[str, str]] = Field(default_factory=dict, frozen=True)

    def get_agent_display_info(self, agent_id: AgentId) -> AgentDisplayInfo | None:
        return self.display_info_by_agent_id.get(str(agent_id))

    def get_agent_label(self, agent_id: AgentId, label_key: str) -> str | None:
        return self.labels_by_agent_id.get(str(agent_id), {}).get(label_key)


def test_list_workspaces_reports_the_placement_and_size_discovery_recorded(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """An agent inside a workspace reads its own placement and size here rather than off the sandbox."""
    agent_id = AgentId()
    host_id = HostId()
    connection = f"aws_{uuid4().hex}"
    resolver = _PlacementSeededResolver(
        url_by_agent_and_service={str(agent_id): {}},
        display_info_by_agent_id={
            str(agent_id): AgentDisplayInfo(
                agent_name="system-services", host_id=str(host_id), provider_name=connection
            )
        },
        labels_by_agent_id={str(agent_id): {"launch_mode": "AWS", "instance_type": "t3.2xlarge"}},
        host_size_by_host_id={str(host_id): DiscoveredHostSize(cpu_count=8, memory_gb=32.0, disk_gb=300.0)},
    )
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, resolver=resolver)

    response = client.get("/api/v1/workspaces", headers=_auth_header())

    assert response.status_code == 200
    (workspace,) = json.loads(response.data)["workspaces"]
    assert workspace["provider_name"] == connection
    assert workspace["launch_mode"] == "AWS"
    assert workspace["instance_type"] == "t3.2xlarge"
    assert workspace["cpu_count"] == 8
    assert workspace["memory_gb"] == 32.0
    assert workspace["disk_gb"] == 300.0


@pytest.mark.parametrize(
    ("labels", "connection_backend", "expected_launch_mode"),
    [
        ({}, "gcp", "GCP"),
        ({"launch_mode": "SPACE"}, "azure", "AZURE"),
    ],
    ids=["created-before-the-stamp", "stamped-with-a-value-that-is-not-a-mode"],
)
def test_list_workspaces_reads_the_launch_mode_off_the_provider_instance_when_the_stamp_is_unusable(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    labels: dict[str, str],
    connection_backend: str,
    expected_launch_mode: str,
) -> None:
    """A workspace without a usable ``launch_mode`` label is still placed: its provider instance implies the mode."""
    agent_id = AgentId()
    resolver = _PlacementSeededResolver(
        url_by_agent_and_service={str(agent_id): {}},
        display_info_by_agent_id={
            str(agent_id): AgentDisplayInfo(
                agent_name="system-services", host_id="localhost", provider_name=f"{connection_backend}_{uuid4().hex}"
            )
        },
        labels_by_agent_id={str(agent_id): labels},
    )
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, resolver=resolver)

    response = client.get("/api/v1/workspaces", headers=_auth_header())

    assert response.status_code == 200
    (workspace,) = json.loads(response.data)["workspaces"]
    assert workspace["launch_mode"] == expected_launch_mode
    assert workspace["instance_type"] is None


def test_list_workspaces_reports_null_placement_and_size_when_none_is_recorded(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.get("/api/v1/workspaces", headers=_auth_header())

    assert response.status_code == 200
    (workspace,) = json.loads(response.data)["workspaces"]
    assert workspace["launch_mode"] is None
    assert workspace["instance_type"] is None
    assert workspace["cpu_count"] is None
    assert workspace["memory_gb"] is None
    assert workspace["disk_gb"] is None


def test_list_cloud_accounts_names_each_usable_connection_without_its_credentials(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The listing is the create form's connection picker: the ``cloud_account`` value, a masked hint, no secret.

    A connection whose account is locked on this device cannot be created on, so it is left out.
    """
    owner_user_id = "11111111-1111-1111-1111-111111111111"
    locked_user_id = "22222222-2222-2222-2222-222222222222"
    data_dir = tmp_path / "sessions"
    paths = InstallationPaths(data_dir=data_dir)
    unlock_account_with_master_password_for_test(paths, owner_user_id)
    unlock_account_with_master_password_for_test(paths, locked_user_id)
    connection_store = make_connection_store_for_test(data_dir)
    connection_id = ConnectionId.generate()
    connection_store.add_connection(
        owner_user_id,
        connection_id,
        ConnectionBackend.AWS,
        "Work AWS",
        "AKIA…PLE9",
        {"default_region": "us-west-2", "default_instance_type": "t3.large"},
        ConnectionCredentials(aws_access_key_id="AKIA1234EXAMPLE9", aws_secret_access_key=SecretStr("very-secret")),
    )
    add_modal_connection_for_test(connection_store, locked_user_id, "Locked Modal")
    delete_dek(paths, locked_user_id)
    client = _client_with_agent_creator(tmp_path, root_concurrency_group, connection_store=connection_store)

    response = client.get("/api/v1/workspaces/cloud-accounts", headers=_auth_header())

    assert response.status_code == 200
    (account,) = json.loads(response.data)["cloud_accounts"]
    assert account["name"] == provider_instance_name_for_connection(ConnectionBackend.AWS, connection_id)
    assert account["alias"] == "Work AWS"
    assert account["backend"] == "aws"
    assert account["region"] == "us-west-2"
    assert account["is_region_pinned"] is True
    assert account["identifier"] == "AKIA…PLE9"
    assert "very-secret" not in response.get_data(as_text=True)
    assert "AKIA1234EXAMPLE9" not in response.get_data(as_text=True)


def test_list_cloud_accounts_is_empty_without_a_connection_store(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.get("/api/v1/workspaces/cloud-accounts", headers=_auth_header())

    assert response.status_code == 200
    assert json.loads(response.data) == {"cloud_accounts": []}


def test_list_cloud_accounts_requires_bearer(tmp_path: Path) -> None:
    client = _client_with_workspace(tmp_path, AgentId())

    response = client.get("/api/v1/workspaces/cloud-accounts")

    assert response.status_code == 401


_NEWER_WORKSPACE_REFUSAL: Final[dict[str, str]] = {
    "error": NEWER_WORKSPACE_SENTENCE,
    "code": NEWER_WORKSPACE_CODE,
    "remedy": str(ErrorRemedy.UPDATE_APP),
}


def _client_of_an_owned_workspace(
    tmp_path: Path, agent_id: AgentId, root_concurrency_group: ConcurrencyGroup, handler: ForwardHandler
) -> tuple[FakeSharingCli, FlaskClient]:
    """The app in front of one workspace owned by a signed-in account, with ``handler`` standing in for its shell.

    Also the cloud CLI, whose caller records every ``mngr`` call.
    """
    cli = _fake_sharing_cli(
        share=_active_share(), mngr_caller=_share_probe_caller(tmp_path, is_share_env_present=True)
    )
    store = _associated_session_store(
        tmp_path, cli, agent_id, user_id="33333333-3333-3333-3333-333333333333", email="owner@example.com"
    )
    client = _build_client(
        tmp_path,
        make_resolver_with_data(make_agents_json(agent_id)),
        root_concurrency_group=root_concurrency_group,
        imbue_cloud_cli=cli,
        session_store=store,
        client_env_config=_TEST_CLIENT_ENV_CONFIG,
        mngr_caller=cli.mngr_caller,
        workspace_routes_client=make_fake_workspace_routes_client(handler),
    )
    return cli, client


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/backup-service/configure", {"backup_provider": "IMBUE_CLOUD"}),
        ("/backup-service/configure", {"backup_provider": "API_KEY", "api_key_env": "RESTIC_REPOSITORY=s3:x"}),
        ("/backup-service/disable", None),
    ],
)
def test_this_apps_own_backup_setup_and_turn_off_refuse_a_workspace_that_sets_up_its_own_backups(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup, path: str, body: dict[str, object] | None
) -> None:
    agent_id = AgentId()
    # A workspace on a current template: its status names the route a destination is written through.
    requests, handler = routing_workspace_forward({})
    cli, client = _client_of_an_owned_workspace(tmp_path, agent_id, root_concurrency_group, handler)
    _sign_in_as_the_window(client)

    response = client.post(f"/api/v1/workspaces/{agent_id}{path}", json=body)

    assert response.status_code == 409, response.data
    assert json.loads(response.data)["code"] == "WORKSPACE_SETS_UP_ITS_OWN_BACKUPS"
    # Neither the connector nor the workspace was asked for anything, and no operation was claimed.
    assert _recorded_mngr_calls(cli) == []
    assert workspace_route_requests(requests) == []
    assert get_state(client.application).workspace_operation_registry.get(agent_id) is None


@pytest.mark.parametrize(
    "status",
    [
        httpx2.Response(502, headers={PROXY_REASON_HEADER: "UNREACHABLE"}),
        httpx2.Response(503),
        httpx2.ConnectError("refused"),
    ],
    ids=["forward-unreachable", "status-503", "no-answer"],
)
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/backup-service/configure", {"backup_provider": "API_KEY", "api_key_env": "RESTIC_REPOSITORY=s3:x"}),
        ("/backup-service/disable", None),
    ],
)
def test_this_apps_own_backup_setup_and_turn_off_refuse_a_workspace_that_could_not_be_asked_what_it_serves(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    status: httpx2.Response | Exception,
    path: str,
    body: dict[str, object] | None,
) -> None:
    agent_id = AgentId()
    # The workspace may set up its own backups: reading it as one on an older template would ask the connector
    # for its repository again and write over its ``restic.env``.
    requests, handler = routing_workspace_forward({}, status=status)
    cli, client = _client_of_an_owned_workspace(tmp_path, agent_id, root_concurrency_group, handler)
    _sign_in_as_the_window(client)

    response = client.post(f"/api/v1/workspaces/{agent_id}{path}", json=body)

    assert response.status_code == 502, response.data
    assert json.loads(response.data)["code"] == "BACKUP_WORKSPACE_UNREACHED"
    assert _recorded_mngr_calls(cli) == []
    assert workspace_route_requests(requests) == []
    assert get_state(client.application).workspace_operation_registry.get(agent_id) is None


def _client_of_a_too_new_workspace(
    tmp_path: Path, agent_id: AgentId, root_concurrency_group: ConcurrencyGroup
) -> tuple[list[httpx2.Request], FakeSharingCli, FlaskClient]:
    """The app in front of one workspace, owned by a signed-in account, that is too new for this build.

    Also what the workspace's shell was sent, and the cloud CLI, whose caller records every ``mngr`` call.
    """
    requests, handler = too_new_workspace_forward()
    cli, client = _client_of_an_owned_workspace(tmp_path, agent_id, root_concurrency_group, handler)
    return requests, cli, client


@pytest.mark.parametrize(
    ("method", "path", "body", "is_asked_by_the_window"),
    [
        ("GET", "/version", None, False),
        ("GET", "/backup-check", None, False),
        ("POST", "/backups/0123abcd/restore", {}, False),
        ("POST", "/backup-service/update", {}, False),
        (
            "POST",
            "/backup-service/configure",
            {"backup_provider": "API_KEY", "api_key_env": "RESTIC_REPOSITORY=s3:x"},
            True,
        ),
        ("POST", "/backup-service/disable", None, True),
        ("POST", "/backup-service/verification", {"enabled": False}, True),
        (
            "POST",
            "/ssh",
            {"public_key": "ssh-ed25519 AAAAC3Nz test", "requester_workspace_id": "agent-" + "9" * 32},
            False,
        ),
        ("PATCH", "", {"account_id": None}, False),
        ("PATCH", "", {"color": "#112233"}, False),
        ("POST", "/rename", {"name": "renamed"}, False),
    ],
)
def test_a_route_that_would_run_something_inside_a_workspace_that_is_too_new_refuses_and_runs_nothing(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    method: str,
    path: str,
    body: dict[str, object] | None,
    is_asked_by_the_window: bool,
) -> None:
    agent_id = AgentId()
    requests, cli, client = _client_of_a_too_new_workspace(tmp_path, agent_id, root_concurrency_group)
    # A change to a workspace's backups is the window's alone: an agent is refused it before the workspace is asked.
    if is_asked_by_the_window:
        _sign_in_as_the_window(client)
    headers = None if is_asked_by_the_window else _auth_header()

    response = client.open(f"/api/v1/workspaces/{agent_id}{path}", method=method, headers=headers, json=body)

    assert response.status_code == 409, response.data
    assert json.loads(response.data) == _NEWER_WORKSPACE_REFUSAL
    assert _recorded_mngr_calls(cli) == []
    assert workspace_route_requests(requests) == []
    # No operation was claimed for the workspace, and its account is still linked.
    status = client.get(f"/api/v1/workspaces/operations/backup/{agent_id}", headers=_auth_header())
    assert (status.status_code, json.loads(status.data)) == (404, {"error": f"Unknown operation {agent_id}"})
    assert cli.deleted_share_host_ids == []
    session_store = get_state(client.application).session_store
    assert session_store is not None
    account = session_store.get_account_for_workspace(str(agent_id))
    assert account is not None and account.email == "owner@example.com"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "", None),
        ("GET", "/local", None),
        ("PUT", "", None),
        ("DELETE", "", None),
        ("PUT", "/grants", {"grants": {"workspace": {"emails": ["friend@example.com"]}, "services": {}}}),
        ("GET", "/agents", None),
        ("POST", "/agents/invites", {"scope": "workspace"}),
        ("GET", "/agents/invites", None),
        ("DELETE", "/agents/invites/vi-" + "1" * 32, None),
        ("PATCH", "/agents/va-" + "1" * 32, {"add_apps": ["files"]}),
        ("DELETE", "/agents/va-" + "1" * 32, None),
    ],
)
def test_a_sharing_route_of_a_workspace_that_is_too_new_refuses_with_the_reason_and_leaves_its_share_alone(
    tmp_path: Path,
    root_concurrency_group: ConcurrencyGroup,
    method: str,
    path: str,
    body: dict[str, object] | None,
) -> None:
    agent_id = AgentId()
    requests, cli, client = _client_of_a_too_new_workspace(tmp_path, agent_id, root_concurrency_group)

    response = client.open(
        f"/api/v1/workspace-sharing/{agent_id}{path}", method=method, headers=_auth_header(), json=body
    )

    assert response.status_code == 409, response.data
    assert json.loads(response.data) == {**_NEWER_WORKSPACE_REFUSAL, "reason": "NEWER_WORKSPACE"}
    assert _recorded_mngr_calls(cli) == []
    assert workspace_route_requests(requests) == []
    assert cli.deleted_share_host_ids == []
    assert cli.pushed_grants_documents == []


def test_an_invite_refused_as_out_of_date_reads_nothing_from_a_workspace_that_is_too_new(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    agent_id = AgentId()
    requests, cli, client = _client_of_a_too_new_workspace(tmp_path, agent_id, root_concurrency_group)
    cli.invite_results.append(_out_of_date_error())

    response = client.post(
        f"/api/v1/workspace-sharing/{agent_id}/invitations", headers=_auth_header(), json={"email": "bob@example.com"}
    )

    assert response.status_code == 409, response.data
    assert json.loads(response.data) == {**_NEWER_WORKSPACE_REFUSAL, "reason": "NEWER_WORKSPACE"}
    assert len(cli.invite_calls) == 1
    assert _recorded_mngr_calls(cli) == []
    assert workspace_route_requests(requests) == []
    assert cli.pushed_grants_documents == []
