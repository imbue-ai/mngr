"""REST API v1 blueprint for the Imbue Studio desktop client.

The central Imbue Studio API key is the ``Authorization: Bearer <key>`` credential
where ``<key>`` is from :mod:`api_key_store`. The latchkey gateway's bundled
``minds-api-proxy`` extension injects that header on every forwarded request,
so an agent in a workspace reaches us by hitting
``$LATCHKEY_GATEWAY/minds-api-proxy/api/v1/...``.

*Every* ``/api/v1`` route uses one auth implementation
(:func:`require_api_or_cookie_auth`): it accepts *either* that bearer (agents,
via the gateway) *or* the desktop client's session cookie, so the browser
UI and in-workspace agents call the same versioned API over one HTTP surface.
Agent reachability of any given route is decided separately, by whether a
``minds-workspaces-<verb>`` schema matches its path at the gateway; routes with
no matching verb (e.g. the ``/desktop`` namespace) are simply unreachable by
agents (deny-all baseline) while still cookie-reachable by the UI.

Agent identity, when a route needs it, comes from the URL path's
``<agent_id>`` parameter -- *not* from the bearer token. The gateway's
per-host permissions file is what gates which agent ids a given caller
can talk about: the desktop client registers every agent discovery
reports into its host's allowlist, which is what lifts
``/minds-api-proxy/api/v1/agents/<agent_id>/...`` out of the baseline's
reject shortcut for unregistered ids (see ``docs/latchkey-permissions.md``
for the rule ordering that implements it). So a request that reaches a
route with a given ``<agent_id>`` has already been authorized by the
gateway as "this is an agent that lives on the caller's host".
"""

import itertools
import json
import os
import queue
import re
import threading
import time
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Final
from typing import assert_never

from flask import Blueprint
from flask import Response
from flask import request
from loguru import logger
from pydantic import Field
from pydantic import SecretStr

from imbue.concurrency_group.concurrency_group import ConcurrencyExceptionGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.concurrency_group import ConcurrencyGroupError
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.imbue_common.mutable_model import MutableModel
from imbue.imbue_common.profiling import get_profiler
from imbue.imbue_common.pure import pure
from imbue.minds.config.data_types import InstallationPaths
from imbue.minds.desktop_client import backup_status
from imbue.minds.desktop_client import backup_update as backup_update_module
from imbue.minds.desktop_client import backup_verification
from imbue.minds.desktop_client import create_attempt_discard
from imbue.minds.desktop_client import desktop_control
from imbue.minds.desktop_client import destroying
from imbue.minds.desktop_client import restic_cli
from imbue.minds.desktop_client import workspace_settings
from imbue.minds.desktop_client import workspace_ssh
from imbue.minds.desktop_client import workspace_ssh_tunnel
from imbue.minds.desktop_client import workspace_version
from imbue.minds.desktop_client.account_settings_store import SETTINGS_UNREADABLE_SENTENCE
from imbue.minds.desktop_client.agent_address import build_agent_address
from imbue.minds.desktop_client.agent_creator import AgentCreateAttemptStatus
from imbue.minds.desktop_client.agent_creator import AgentCreator
from imbue.minds.desktop_client.agent_creator import CREATE_ATTEMPT_LOG_REPLAY_MAX_LINES
from imbue.minds.desktop_client.agent_creator import CreateAttemptLogSink
from imbue.minds.desktop_client.agent_creator import LOG_SENTINEL
from imbue.minds.desktop_client.agent_creator import OutputCallback
from imbue.minds.desktop_client.agent_creator import is_doorway_available_for_launch
from imbue.minds.desktop_client.agent_creator import launch_mode_for_provider_name
from imbue.minds.desktop_client.agent_creator import make_log_callback
from imbue.minds.desktop_client.agent_creator import provider_instance_name_for_launch
from imbue.minds.desktop_client.agent_creator import resolve_template_version
from imbue.minds.desktop_client.agent_creator import run_mngr_aws_prepare
from imbue.minds.desktop_client.agent_creator import run_mngr_modal_connection_check
from imbue.minds.desktop_client.agent_creator import run_mngr_provider_prepare
from imbue.minds.desktop_client.api_auth import handle_invalid_random_id as _handle_invalid_random_id
from imbue.minds.desktop_client.api_auth import json_error as _json_error
from imbue.minds.desktop_client.api_auth import json_field_error as _json_field_error
from imbue.minds.desktop_client.api_auth import json_response as _json_response
from imbue.minds.desktop_client.api_auth import require_api_or_cookie_auth
from imbue.minds.desktop_client.api_auth import require_api_or_local_socket_auth
from imbue.minds.desktop_client.api_auth import require_window_auth_for_backup_changes
from imbue.minds.desktop_client.api_models import AccountHostedWorkspacesResponse
from imbue.minds.desktop_client.api_models import AccountKeybindingsPutRequest
from imbue.minds.desktop_client.api_models import AccountKeybindingsResponse
from imbue.minds.desktop_client.api_models import AccountShareRemovedResponse
from imbue.minds.desktop_client.api_models import AccountSummary
from imbue.minds.desktop_client.api_models import AccountsResponse
from imbue.minds.desktop_client.api_models import AgentFolderSync
from imbue.minds.desktop_client.api_models import AgentFolderSyncsResponse
from imbue.minds.desktop_client.api_models import AgentNotificationReadRequest
from imbue.minds.desktop_client.api_models import AgentNotificationRequest
from imbue.minds.desktop_client.api_models import AppInstallStatus
from imbue.minds.desktop_client.api_models import AppVersionResponse
from imbue.minds.desktop_client.api_models import BackupRestoreRequest
from imbue.minds.desktop_client.api_models import BackupServiceConfigureRequest
from imbue.minds.desktop_client.api_models import BackupServiceUpdateRequest
from imbue.minds.desktop_client.api_models import BackupSnapshotSummary
from imbue.minds.desktop_client.api_models import BackupVerificationToggleRequest
from imbue.minds.desktop_client.api_models import BugReportRequest
from imbue.minds.desktop_client.api_models import CloudAccountCreateRequest
from imbue.minds.desktop_client.api_models import CloudAccountOperationStatusResponse
from imbue.minds.desktop_client.api_models import CloudAccountSummary
from imbue.minds.desktop_client.api_models import CloudAccountUpdateRequest
from imbue.minds.desktop_client.api_models import CloudAccountsResponse
from imbue.minds.desktop_client.api_models import CreateAttemptDiscardStatusResponse
from imbue.minds.desktop_client.api_models import CreateOperationStatusResponse
from imbue.minds.desktop_client.api_models import CreateWorkspaceRequest
from imbue.minds.desktop_client.api_models import DestroyOperationStatusResponse
from imbue.minds.desktop_client.api_models import EmptyResponse
from imbue.minds.desktop_client.api_models import EstablishSshRequest
from imbue.minds.desktop_client.api_models import IceServersResponse
from imbue.minds.desktop_client.api_models import IdentityRecordResponse
from imbue.minds.desktop_client.api_models import InvitationOutcomeEntryResponse
from imbue.minds.desktop_client.api_models import InvitationOutcomesResponse
from imbue.minds.desktop_client.api_models import InvitationResultResponse
from imbue.minds.desktop_client.api_models import InviteGranteeRequest
from imbue.minds.desktop_client.api_models import LocalCredentialProfileResponse
from imbue.minds.desktop_client.api_models import LocalCredentialProfilesResponse
from imbue.minds.desktop_client.api_models import MachineSharingRequest
from imbue.minds.desktop_client.api_models import MachineSharingResponse
from imbue.minds.desktop_client.api_models import MachineSizeChangeRequest
from imbue.minds.desktop_client.api_models import MachineSizeChangeResponse
from imbue.minds.desktop_client.api_models import MediaEndpointCandidate
from imbue.minds.desktop_client.api_models import MediaEndpointsResponse
from imbue.minds.desktop_client.api_models import MobileAccessLinkRequest
from imbue.minds.desktop_client.api_models import MobileAccessLinkResponse
from imbue.minds.desktop_client.api_models import OkResponse
from imbue.minds.desktop_client.api_models import OperationHandleResponse
from imbue.minds.desktop_client.api_models import PatchWorkspaceRequest
from imbue.minds.desktop_client.api_models import PreviousBackupRepository
from imbue.minds.desktop_client.api_models import RemoteExecutionRequest
from imbue.minds.desktop_client.api_models import RestartOperationStatusResponse
from imbue.minds.desktop_client.api_models import RestartWorkspaceRequest
from imbue.minds.desktop_client.api_models import SavedShareLinkRequest
from imbue.minds.desktop_client.api_models import SavedShareLinkResponse
from imbue.minds.desktop_client.api_models import SharingGrantsDocument
from imbue.minds.desktop_client.api_models import SharingReadinessResponse
from imbue.minds.desktop_client.api_models import SshConnectionResponse
from imbue.minds.desktop_client.api_models import StopStateContainerResponse
from imbue.minds.desktop_client.api_models import TimezoneResponse
from imbue.minds.desktop_client.api_models import UpgradeMergeSummary
from imbue.minds.desktop_client.api_models import VisitingAgentEditRequest
from imbue.minds.desktop_client.api_models import VisitingAgentEditResponse
from imbue.minds.desktop_client.api_models import VisitingAgentEntryResponse
from imbue.minds.desktop_client.api_models import VisitingAgentInviteCancelResponse
from imbue.minds.desktop_client.api_models import VisitingAgentInviteRequest
from imbue.minds.desktop_client.api_models import VisitingAgentInviteResponse
from imbue.minds.desktop_client.api_models import VisitingAgentPendingInviteResponse
from imbue.minds.desktop_client.api_models import VisitingAgentPendingInvitesResponse
from imbue.minds.desktop_client.api_models import VisitingAgentRevokeResponse
from imbue.minds.desktop_client.api_models import VisitingAgentsResponse
from imbue.minds.desktop_client.api_models import WorkspaceBackupCheckResponse
from imbue.minds.desktop_client.api_models import WorkspaceBackupsResponse
from imbue.minds.desktop_client.api_models import WorkspaceGrantsRequest
from imbue.minds.desktop_client.api_models import WorkspaceLifecycleResponse
from imbue.minds.desktop_client.api_models import WorkspaceListResponse
from imbue.minds.desktop_client.api_models import WorkspaceSummary
from imbue.minds.desktop_client.api_models import WorkspaceVersionResponse
from imbue.minds.desktop_client.api_spec import API_SPEC
from imbue.minds.desktop_client.api_spec import json_response_model
from imbue.minds.desktop_client.api_transport import agent_label_from_environ
from imbue.minds.desktop_client.api_transport import transport_for_environ
from imbue.minds.desktop_client.app_install import AppSource
from imbue.minds.desktop_client.app_install import app_install_message
from imbue.minds.desktop_client.app_install import parse_app_source
from imbue.minds.desktop_client.backend_resolver import AgentDisplayInfo
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import INSTANCE_TYPE_LABEL
from imbue.minds.desktop_client.backend_resolver import LAUNCH_MODE_LABEL
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.backend_resolver import NETWORK_RESTRICTED_LABEL
from imbue.minds.desktop_client.backend_resolver import WORKSPACE_DISPLAY_NAME_LABEL
from imbue.minds.desktop_client.backup_env_store import ArchivedBackupEnv
from imbue.minds.desktop_client.backup_env_store import has_canonical_env
from imbue.minds.desktop_client.backup_env_store import list_previous_destination_envs
from imbue.minds.desktop_client.backup_env_store import read_archived_env
from imbue.minds.desktop_client.backup_export import BackupExportError
from imbue.minds.desktop_client.backup_export import export_snapshot_zip
from imbue.minds.desktop_client.backup_provisioning import BackupSetupRequest
from imbue.minds.desktop_client.backup_provisioning import env_text_defines_restic_password
from imbue.minds.desktop_client.backup_reaper import backup_target_from_env
from imbue.minds.desktop_client.backup_reaper import is_backup_target_present
from imbue.minds.desktop_client.backup_reaper import make_quota_evictor
from imbue.minds.desktop_client.backup_verification_store import is_backup_verification_enabled
from imbue.minds.desktop_client.backup_verification_store import set_backup_verification_enabled
from imbue.minds.desktop_client.connection_operations import ConnectionOperationFailure
from imbue.minds.desktop_client.connection_operations import ConnectionOperationKind
from imbue.minds.desktop_client.connection_operations import ConnectionOperationRegistry
from imbue.minds.desktop_client.connection_operations import ConnectionOperationStatus
from imbue.minds.desktop_client.connection_operations import MODAL_CHECK_STEP
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.data_types import AwsPlacement
from imbue.minds.desktop_client.connections.data_types import AzurePlacement
from imbue.minds.desktop_client.connections.data_types import ConnectionCredentialSource
from imbue.minds.desktop_client.connections.data_types import ConnectionCredentials
from imbue.minds.desktop_client.connections.data_types import ConnectionView
from imbue.minds.desktop_client.connections.data_types import GcpPlacement
from imbue.minds.desktop_client.connections.data_types import ModalPlacement
from imbue.minds.desktop_client.connections.data_types import ProviderMaterializationOutcome
from imbue.minds.desktop_client.connections.data_types import credential_source_from_name
from imbue.minds.desktop_client.connections.data_types import credential_source_name
from imbue.minds.desktop_client.connections.local_profiles import list_local_credential_profiles
from imbue.minds.desktop_client.connections.primitives import ConnectionBackend
from imbue.minds.desktop_client.connections.primitives import ConnectionId
from imbue.minds.desktop_client.connections.primitives import IMBUE_CLOUD_PROVIDER_NAME_PREFIX
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.connections.primitives import MODAL_USER_ID_RE
from imbue.minds.desktop_client.connections.primitives import azure_resource_group_for_connection
from imbue.minds.desktop_client.connections.primitives import connection_backend_from_name
from imbue.minds.desktop_client.connections.primitives import is_local_profile_supported_for_backend
from imbue.minds.desktop_client.connections.primitives import is_region_pinned_for_backend
from imbue.minds.desktop_client.connections.primitives import mngr_backend_name
from imbue.minds.desktop_client.connections.primitives import provider_instance_name_for_connection
from imbue.minds.desktop_client.connections.provider_settings import ProviderSettingsMaterializer
from imbue.minds.desktop_client.create_helpers import REMOTE_SIGNIN_REDIRECT_URL
from imbue.minds.desktop_client.create_helpers import color_for_new_workspace
from imbue.minds.desktop_client.create_helpers import existing_workspace_display_names
from imbue.minds.desktop_client.create_helpers import existing_workspace_host_names
from imbue.minds.desktop_client.create_helpers import taken_host_names_on_provider
from imbue.minds.desktop_client.create_progress import OperationProgressTracker
from imbue.minds.desktop_client.create_progress import TrackerEventSink
from imbue.minds.desktop_client.create_status import status_text_for
from imbue.minds.desktop_client.data_types import MachineSizeSelection
from imbue.minds.desktop_client.data_types import ShareRemovalOutcome
from imbue.minds.desktop_client.host_names import normalize_host_name_slug
from imbue.minds.desktop_client.host_names import owner_first_name_for_workspace_names
from imbue.minds.desktop_client.host_names import resolve_create_workspace_name
from imbue.minds.desktop_client.host_timezone import read_host_timezone
from imbue.minds.desktop_client.host_timezone import validate_iana_timezone
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCli
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudEmailNotVerifiedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudQuotaExceededCliError
from imbue.minds.desktop_client.imbue_cloud_cli import ImbueCloudShareRefusedCliError
from imbue.minds.desktop_client.imbue_cloud_cli import MACHINES_RESIZE_COMMAND_REPR
from imbue.minds.desktop_client.labeled_hosts import WORKSPACE_ID_LABELED_PROVIDER_NAMES
from imbue.minds.desktop_client.labeled_hosts import find_host_by_create_attempt_id_label
from imbue.minds.desktop_client.labeled_hosts import list_provider_hosts
from imbue.minds.desktop_client.latchkey.handlers.remote_execution import REMOTE_EXECUTION_DISABLED_CODE
from imbue.minds.desktop_client.latchkey.handlers.remote_execution import is_agent_command_execution_allowed
from imbue.minds.desktop_client.machine_size import is_machine_disk_resizable_provider
from imbue.minds.desktop_client.machine_size import is_machine_resizable_provider
from imbue.minds.desktop_client.machine_size import machine_size_resize_args
from imbue.minds.desktop_client.machine_size import narrow_machine_size_to_launch_mode
from imbue.minds.desktop_client.mngr_command import extract_exec_failure_detail
from imbue.minds.desktop_client.mngr_command import mngr_failure_verdict
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptState
from imbue.minds.desktop_client.provider_display import connection_backend_label
from imbue.minds.desktop_client.remote_command_runner import REMOTE_EXECUTION_EVENTS_RELATIVE_PATH
from imbue.minds.desktop_client.remote_command_runner import RemoteCommandAttribution
from imbue.minds.desktop_client.remote_command_runner import RemoteCommandExecution
from imbue.minds.desktop_client.remote_command_runner import RemoteCommandLog
from imbue.minds.desktop_client.remote_command_runner import RemoteCommandRequestCode
from imbue.minds.desktop_client.remote_command_runner import resolve_remote_command
from imbue.minds.desktop_client.responses import make_file_response
from imbue.minds.desktop_client.responses import make_newer_workspace_response
from imbue.minds.desktop_client.responses import make_streaming_response
from imbue.minds.desktop_client.session_store import AccountSession
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.settings.keybindings import describe_keybindings_value_problem
from imbue.minds.desktop_client.settings.resolve import resolve_keybindings
from imbue.minds.desktop_client.settings.storage import load_settings_context
from imbue.minds.desktop_client.share_grant_validation import GrantRefusal
from imbue.minds.desktop_client.share_targets import WHOLE_MACHINE_SERVICE
from imbue.minds.desktop_client.shared_with_me_store import SharedWorkspaceRow
from imbue.minds.desktop_client.shared_workspaces import SHARED_WORKSPACES_PAGE_PATH
from imbue.minds.desktop_client.shared_workspaces import hosted_workspace_ids_of_account
from imbue.minds.desktop_client.shared_workspaces import stop_sharing_hosted_workspace
from imbue.minds.desktop_client.sharing_handler import GrantsRefusedError
from imbue.minds.desktop_client.sharing_handler import ShareQuotaExceededError
from imbue.minds.desktop_client.sharing_handler import SharingError
from imbue.minds.desktop_client.sharing_handler import SharingFailureReason
from imbue.minds.desktop_client.sharing_handler import get_active_share
from imbue.minds.desktop_client.sharing_handler import get_active_share_cached
from imbue.minds.desktop_client.sharing_handler import get_local_sharing
from imbue.minds.desktop_client.sharing_handler import get_share_gateway_status_cached
from imbue.minds.desktop_client.sharing_handler import get_sharing
from imbue.minds.desktop_client.sharing_handler import invite_grantee_for_workspace
from imbue.minds.desktop_client.sharing_handler import list_invitation_outcomes_for_workspace
from imbue.minds.desktop_client.sharing_handler import owner_account_for_workspace
from imbue.minds.desktop_client.sharing_handler import probe_share_readiness
from imbue.minds.desktop_client.sharing_handler import publish_workspace
from imbue.minds.desktop_client.sharing_handler import publish_workspace_with_grants
from imbue.minds.desktop_client.sharing_handler import resolve_agent_for_host
from imbue.minds.desktop_client.sharing_handler import resolve_share_target_labels_for_host
from imbue.minds.desktop_client.sharing_handler import save_grants
from imbue.minds.desktop_client.sharing_handler import send_mobile_access_link_for_workspace
from imbue.minds.desktop_client.sharing_handler import unpublish_workspace
from imbue.minds.desktop_client.state import DesktopClientState
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.supertokens_routes import bounce_latchkey_forward_supervisor
from imbue.minds.desktop_client.system_interface_health import HostRecoveryKind
from imbue.minds.desktop_client.system_interface_health import SystemInterfaceHealthTracker
from imbue.minds.desktop_client.ui_api_folder_syncs import folder_sync_rows
from imbue.minds.desktop_client.ui_api_held_settings import build_initial_data_for_create
from imbue.minds.desktop_client.ui_api_inbox import build_agent_message_card
from imbue.minds.desktop_client.ui_api_inbox import primary_agent_ids_by_workspace_name
from imbue.minds.desktop_client.ui_api_inbox import resolve_chat_agent_id
from imbue.minds.desktop_client.ui_api_inbox import workspace_agent_id_for_agent
from imbue.minds.desktop_client.ui_models import BackupOperationStatusResponse
from imbue.minds.desktop_client.ui_models import UiFolderSyncRow
from imbue.minds.desktop_client.ui_models import UiOpenHelpMessage
from imbue.minds.desktop_client.ui_models import UiWorkspaceRefreshMessage
from imbue.minds.desktop_client.visiting_agents import PendingVisitingAgentInvite
from imbue.minds.desktop_client.visiting_agents import VisitingAgent
from imbue.minds.desktop_client.visiting_agents import VisitingAgentsError
from imbue.minds.desktop_client.visiting_agents import VisitingAgentsRefusedError
from imbue.minds.desktop_client.visiting_agents import VisitingAgentsUnsupportedError
from imbue.minds.desktop_client.visiting_agents import cancel_visiting_agent_invite
from imbue.minds.desktop_client.visiting_agents import edit_visiting_agent_apps
from imbue.minds.desktop_client.visiting_agents import is_visiting_agent_id
from imbue.minds.desktop_client.visiting_agents import is_visiting_agent_invite_id
from imbue.minds.desktop_client.visiting_agents import list_visiting_agent_invites
from imbue.minds.desktop_client.visiting_agents import list_visiting_agents
from imbue.minds.desktop_client.visiting_agents import mint_visiting_agent_invite
from imbue.minds.desktop_client.visiting_agents import revoke_visiting_agent
from imbue.minds.desktop_client.workspace_create import CONNECTION_ONLY_LAUNCH_MODES
from imbue.minds.desktop_client.workspace_create import CREATE_ERROR_CODE_MASTER_PASSWORD_REQUIRED
from imbue.minds.desktop_client.workspace_create import MASTER_PASSWORD_REQUIRED_FOR_CREATE_MESSAGE
from imbue.minds.desktop_client.workspace_create import OWN_STORAGE_NEEDS_MASTER_PASSWORD_FOR_CREATE_MESSAGE
from imbue.minds.desktop_client.workspace_create import ResolvedRegion
from imbue.minds.desktop_client.workspace_create import account_key_state_for_backups_question
from imbue.minds.desktop_client.workspace_create import available_cloud_account_options
from imbue.minds.desktop_client.workspace_create import available_connection_views
from imbue.minds.desktop_client.workspace_create import build_backup_request_or_error
from imbue.minds.desktop_client.workspace_create import build_create_on_created_callback
from imbue.minds.desktop_client.workspace_create import default_backup_provider_for_account
from imbue.minds.desktop_client.workspace_create import is_cloud_account_owned_by
from imbue.minds.desktop_client.workspace_create import is_create_awaiting_master_password_answer
from imbue.minds.desktop_client.workspace_create import is_master_password_answer_awaited_for_backups
from imbue.minds.desktop_client.workspace_create import is_own_storage_refused_by_create
from imbue.minds.desktop_client.workspace_create import resolve_effective_region
from imbue.minds.desktop_client.workspace_defaults import FALLBACK_BRANCH
from imbue.minds.desktop_client.workspace_defaults import default_workspace_template_ref
from imbue.minds.desktop_client.workspace_facts_cache import WorkspaceFactsCache
from imbue.minds.desktop_client.workspace_lifecycle import MindHostAction
from imbue.minds.desktop_client.workspace_lifecycle import perform_mind_host_action
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationKind
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationRecord
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationRegistryInterface
from imbue.minds.desktop_client.workspace_operations import WorkspaceOperationStatus
from imbue.minds.desktop_client.workspace_record_changes import AccountKeyState
from imbue.minds.desktop_client.workspace_record_changes import RECORD_TOO_NEW_MESSAGE
from imbue.minds.desktop_client.workspace_record_changes import is_imbue_cloud_provider_kind
from imbue.minds.desktop_client.workspace_record_changes import is_record_part_sealable
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_ACTIVE
from imbue.minds.desktop_client.workspace_record_store import is_record_too_new
from imbue.minds.desktop_client.workspace_recovery import HostRecoveryTrigger
from imbue.minds.desktop_client.workspace_recovery import RecoveryDispatchOutcome
from imbue.minds.desktop_client.workspace_recovery import dispatch_host_recovery
from imbue.minds.desktop_client.workspace_routes import is_workspace_setting_up_its_own_backups
from imbue.minds.desktop_client.workspace_routes import is_workspace_too_new
from imbue.minds.desktop_client.workspace_timezone import WorkspaceTimezoneError
from imbue.minds.desktop_client.workspace_timezone import WorkspaceTimezoneFacts
from imbue.minds.desktop_client.workspace_timezone import WorkspaceTimezoneUnknownZoneError
from imbue.minds.desktop_client.workspace_timezone import WorkspaceTimezoneUnreachableError
from imbue.minds.desktop_client.workspace_timezone import set_workspace_timezone
from imbue.minds.desktop_client.workspace_update_state import ORIGINAL_MINDS_VERSION_LABEL
from imbue.minds.desktop_client.workspace_update_state import is_below_in_place_update_floor
from imbue.minds.envs.docker_cleanup import DockerCleanupError
from imbue.minds.errors import BackupProvisioningError
from imbue.minds.errors import ConnectionNotFoundError
from imbue.minds.errors import ConnectionOperationInProgressError
from imbue.minds.errors import ConnectionRemovedElsewhereError
from imbue.minds.errors import ConnectionRequiresMasterPasswordError
from imbue.minds.errors import ConnectionTooNewError
from imbue.minds.errors import ConnectionUpdateInProgressError
from imbue.minds.errors import InvalidAppSourceError
from imbue.minds.errors import MngrCommandError
from imbue.minds.errors import RemoteCommandRequestError
from imbue.minds.errors import SavedShareLinkStoreError
from imbue.minds.errors import SettingValueError
from imbue.minds.errors import SettingsRecordTooNewError
from imbue.minds.errors import WorkspaceNameInUseError
from imbue.minds.errors import WorkspaceRecordTooNewError
from imbue.minds.errors import WorkspaceSyncError
from imbue.minds.primitives import BackupProvider
from imbue.minds.primitives import CONFIGURED_AWS_INSTANCE_TYPES
from imbue.minds.primitives import CONFIGURED_AZURE_VM_SIZES
from imbue.minds.primitives import CONFIGURED_GCP_MACHINE_TYPES
from imbue.minds.primitives import CreateAttemptId
from imbue.minds.primitives import DEFAULT_AWS_INSTANCE_TYPE
from imbue.minds.primitives import DEFAULT_AZURE_VM_SIZE
from imbue.minds.primitives import DEFAULT_GCP_MACHINE_TYPE
from imbue.minds.primitives import DeviceId
from imbue.minds.primitives import DockerRuntime
from imbue.minds.primitives import LaunchMode
from imbue.minds.primitives import default_docker_runtime
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.utils.mngr_caller import get_default_mngr_caller
from imbue.mngr.primitives import AgentId
from imbue.mngr.primitives import HostId
from imbue.mngr.primitives import HostName
from imbue.mngr.primitives import HostState
from imbue.mngr.primitives import InvalidName
from imbue.mngr.utils.progress import ProgressStep
from imbue.mngr.utils.thread_cleanup import start_mngr_thread
from imbue.mngr_latchkey.remote_execution import REMOTE_EXECUTION_PROGRAM_QUERY_PARAMETER

# Cap for a short blocking ``mngr`` command run via ``_run_mngr_blocking``
# (restart-services, git label read/write) -- quick operations, unlike the host
# stop/start transition (that path uses ``perform_mind_host_action``'s much
# larger ``HOST_STOP_TIMEOUT_SECONDS``, sized for the slow first cloud stop).
_MNGR_BLOCKING_COMMAND_TIMEOUT_SECONDS: float = 300.0

# SSE event-stream headers (disable proxy/browser buffering so events flush live).
_SSE_HEADERS: dict[str, str] = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
# Poll cadence for tailing a destroy operation's on-disk log.
_DESTROY_LOG_POLL_SECONDS: float = 1.0

# ``mngr list --hosts`` runs a live provider discovery to find a dead
# create attempt's leftover labeled host before a discard; generous like the
# startup reconcile's equivalent ceiling.
_CREATE_ATTEMPT_DISCARD_HOST_LIST_TIMEOUT_SECONDS: Final[float] = 120.0


# Notification route


@require_api_or_cookie_auth
@API_SPEC.validate(json=AgentNotificationRequest, resp=json_response_model(OkResponse))
def _handle_notification(agent_id: str) -> OkResponse | Response:
    """Land a workspace agent's message in the notification feed (bell, badge, toast, OS banner)."""
    feed = get_state().notification_feed
    if feed is None:
        return _json_error("Notification feed not configured", 501)

    # Structure is enforced by the spectree model; the remaining check here is value-semantic.
    body = AgentNotificationRequest.model_validate(request.get_json(silent=True, force=True) or {})
    if not body.message:
        return _json_error("'message' field is required and must be a string", 400)

    feed.append_agent_message(
        build_agent_message_card(
            AgentId(agent_id),
            title=body.title,
            message=body.message,
            backend_resolver=get_state().backend_resolver,
            destination=body.destination,
        ),
        watched_by=body.watched_by,
    )
    return OkResponse(ok=True)


@require_api_or_cookie_auth
@API_SPEC.validate(json=AgentNotificationReadRequest, resp=json_response_model(OkResponse))
def _handle_notification_read(agent_id: str) -> OkResponse | Response:
    """Mark the agent's chat's messages read: the workspace saw the chat become watched."""
    feed = get_state().notification_feed
    if feed is None:
        return _json_error("Notification feed not configured", 501)
    feed.mark_chat_read(resolve_chat_agent_id(AgentId(agent_id), get_state().backend_resolver))
    return OkResponse(ok=True)


# Screen routes (specs/screen-studio-integration/spec.md section 4, specs/turn-relay/spec.md section 6):
# the workspace Screen's service asks where its viewer may connect. Per-agent like the notification
# routes, so the gateway's per-host permission file confines each caller to its own agent ids; no
# X-Imbue-Identity is involved (the proxy's injected key is the authentication).


def _is_known_agent(agent_id: AgentId, backend_resolver: BackendResolverInterface) -> bool:
    """Whether discovery knows the agent (by id or alias); an unknown one is a caller error, not an empty answer."""
    return backend_resolver.resolve_agent_id(agent_id) in backend_resolver.list_known_agent_ids()


def _workspace_agent_id_for_agent(agent_id: AgentId, backend_resolver: BackendResolverInterface) -> AgentId:
    """The primary agent of the workspace ``agent_id`` belongs to, which is what the desktop keys accounts by."""
    workspace_name = backend_resolver.get_workspace_name(agent_id)
    primary = (
        None if workspace_name is None else primary_agent_ids_by_workspace_name(backend_resolver).get(workspace_name)
    )
    return agent_id if primary is None else AgentId(primary)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(MediaEndpointsResponse))
def _handle_agent_media_endpoints(agent_id: str) -> MediaEndpointsResponse | Response:
    """Where the workspace's published ports are reachable from this desktop, for the Screen's viewer.

    Read from the host record discovery keeps current (on Imbue Cloud, the connector's ports after the
    re-resolution a reconnect does), so a port re-picked on a restore is reported on the next read. An
    empty list is a host with nothing published, not an error.
    """
    backend_resolver = get_state().backend_resolver
    parsed_id = AgentId(agent_id)
    if not _is_known_agent(parsed_id, backend_resolver):
        return _json_error(f"Unknown agent {agent_id}", 404)
    return MediaEndpointsResponse(
        candidates=[
            MediaEndpointCandidate(
                host=endpoint.host,
                port=endpoint.host_port,
                protocol=endpoint.protocol,
                guest_port=endpoint.guest_port,
            )
            for endpoint in backend_resolver.get_published_endpoints(parsed_id)
        ]
    )


def _is_workspace_network_restricted(workspace_agent_id: AgentId, backend_resolver: BackendResolverInterface) -> bool:
    """Whether the workspace's create restricted its host's outbound network (the ``network_restricted`` label)."""
    return backend_resolver.get_agent_label(workspace_agent_id, NETWORK_RESTRICTED_LABEL) == "true"


def _attributable_host_id(workspace_agent_id: AgentId, backend_resolver: BackendResolverInterface) -> str | None:
    """The workspace host's real ``host-<hex>`` id for the connector's ledger; None for a placeholder or unknown host."""
    info = backend_resolver.get_agent_display_info(workspace_agent_id)
    if info is None:
        return None
    try:
        return str(HostId(info.host_id))
    except ValueError:
        return None


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(IceServersResponse))
def _handle_agent_ice_servers(agent_id: str) -> IceServersResponse | Response:
    """Relay (TURN) servers for the Screen's viewer, minted for the signed-in account that owns the workspace.

    An empty list with status 200 when the workspace's host was created with a restricted outbound
    network (a relay credential would be an egress tunnel around that restriction; spec section 3),
    when no account is signed in for the workspace, when the connector refuses (plan, quota, rate
    limit) or cannot answer, or in an app built without the broker; the viewer then proceeds with
    host candidates alone. A mint names the workspace's host so the connector's ledger attributes it.
    """
    state = get_state()
    parsed_id = AgentId(agent_id)
    if not _is_known_agent(parsed_id, state.backend_resolver):
        return _json_error(f"Unknown agent {agent_id}", 404)
    empty = IceServersResponse(ice_servers=[], expires_at=None)
    if state.turn_credential_broker is None or state.session_store is None:
        logger.debug("Answering no relay servers for {}: this app has no relay broker", agent_id)
        return empty
    workspace_agent_id = _workspace_agent_id_for_agent(parsed_id, state.backend_resolver)
    if _is_workspace_network_restricted(workspace_agent_id, state.backend_resolver):
        logger.debug("Answering no relay servers for {}: the workspace's network is restricted", agent_id)
        return empty
    account = state.session_store.get_account_for_workspace(str(workspace_agent_id))
    if account is None:
        logger.debug("Answering no relay servers for {}: no signed-in account owns the workspace", agent_id)
        return empty
    credential = state.turn_credential_broker.credential_for_account(
        str(account.user_id), _attributable_host_id(workspace_agent_id, state.backend_resolver)
    )
    if credential is None:
        logger.debug("Answering no relay servers for {}: the broker has no credential for the account", agent_id)
        return empty
    return IceServersResponse(ice_servers=list(credential.ice_servers), expires_at=credential.expires_at.isoformat())


# Machine-size allowlists per compute mode (the create form's picker values).
# Modes absent here have no size knob; a submitted instance_type is dropped.
_INSTANCE_TYPES_BY_LAUNCH_MODE = {
    LaunchMode.AWS: {value for value, _ in CONFIGURED_AWS_INSTANCE_TYPES},
    LaunchMode.GCP: {value for value, _ in CONFIGURED_GCP_MACHINE_TYPES},
    LaunchMode.AZURE: {value for value, _ in CONFIGURED_AZURE_VM_SIZES},
}


# App version route
#
# Neither agent-scoped nor gated by a workspace verb: the latchkey baseline grants
# ``minds-app-version-read`` to every agent, so a workspace can read its update
# ceiling unattended. Keep the payload to version identity alone -- the grant is
# pinned to this exact path, so anything added here becomes readable by every
# agent with no grant and no dialog.


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(AppVersionResponse))
def _handle_app_version() -> AppVersionResponse:
    """Return the newest workspace-template ref this app supports.

    A workspace's ``update-self`` flow reads this as the ceiling on how far it may
    upgrade, so it never runs a template newer than the app driving it.
    """
    return AppVersionResponse(workspace_template_ref=default_workspace_template_ref())


# Cross-workspace management routes
#
# These let an agent in one workspace act on *other* workspaces (and their
# backups) through the hub. Every route is gated at the gateway by the
# ``minds-workspaces`` detent scope (see ``mngr_latchkey.agent_setup``); the
# scope's per-verb permissions decide which of these a given caller may reach.
# A workspace is addressed by its primary (``is_primary``) agent id, matching
# Imbue Studio discovery.


def _serialize_workspace(agent_id: AgentId) -> WorkspaceSummary:
    """Build the summary for one workspace from discovery + its labels."""
    state = get_state()
    backend_resolver = state.backend_resolver
    # The owning signed-in account (None when private or no session store), so the
    # detail readout can confirm an association rather than leaving it invisible.
    account = state.session_store.get_account_for_workspace(str(agent_id)) if state.session_store is not None else None
    info = backend_resolver.get_agent_display_info(agent_id)
    host_id = info.host_id if info is not None else None
    # ``host_id`` is the real ``host-<hex>`` id from discovery; static / in-memory
    # resolvers (and tests) report the placeholder ``"localhost"`` which is not a
    # valid HostId, so guard the lookup and treat the state as unknown there.
    host_state = None
    host_size = None
    if host_id is not None:
        try:
            typed_host_id = HostId(host_id)
        except ValueError:
            typed_host_id = None
        if typed_host_id is not None:
            host_state = backend_resolver.get_host_state(typed_host_id)
            host_size = backend_resolver.get_host_size(typed_host_id)
    return WorkspaceSummary(
        agent_id=str(agent_id),
        # The human-readable display name (``workspace_display_name`` label,
        # falling back to the host name for legacy workspaces). Never the agent
        # name, which is the constant ``system-services``.
        name=backend_resolver.get_workspace_name(agent_id),
        host_id=host_id,
        host_state=str(host_state) if host_state is not None else None,
        git_url=backend_resolver.get_agent_label(agent_id, "remote"),
        branch=backend_resolver.get_agent_label(agent_id, "original_branch"),
        account_id=account.user_id if account is not None else None,
        account_email=account.email if account is not None else None,
        provider_name=info.provider_name if info is not None else None,
        launch_mode=_workspace_launch_mode(backend_resolver, agent_id, info),
        instance_type=backend_resolver.get_agent_label(agent_id, INSTANCE_TYPE_LABEL),
        cpu_count=host_size.cpu_count if host_size is not None else None,
        memory_gb=host_size.memory_gb if host_size is not None else None,
        disk_gb=host_size.disk_gb if host_size is not None else None,
        create_time=info.create_time.isoformat() if info is not None and info.create_time is not None else None,
        original_minds_version=backend_resolver.get_agent_label(agent_id, ORIGINAL_MINDS_VERSION_LABEL),
        color=backend_resolver.get_workspace_color(agent_id),
        # Discovery lists only workspaces this device hosts or holds a record of;
        # the rows shared with an account here come from _shared_workspace_summaries.
        is_owned=True,
    )


def _serialize_shared_workspace(row: SharedWorkspaceRow, account_id: str, account_email: str) -> WorkspaceSummary:
    """The summary of a workspace someone shared with a signed-in account: not owned, reachable by its link alone."""
    return WorkspaceSummary(
        agent_id=row.share_key,
        name=row.workspace_name or row.workspace_domain,
        host_id=row.host_id or None,
        host_state=None,
        git_url=None,
        branch=None,
        account_id=account_id,
        account_email=account_email,
        provider_name=None,
        create_time=None,
        original_minds_version=None,
        color=None,
        is_owned=False,
        share_link=row.shell_link,
    )


def _shared_workspace_summaries() -> list[WorkspaceSummary]:
    """One summary per workspace the connector lists as shared with each signed-in account (specs/shared-with-me, 4.7).

    A pasted link is not listed: it names no owner, host, or status an agent
    could act on, only an origin the user typed.
    """
    state = get_state()
    if state.shared_with_me_store is None or state.session_store is None:
        return []
    summaries: list[WorkspaceSummary] = []
    for account in state.session_store.list_accounts():
        for row in state.shared_with_me_store.list_rows(str(account.user_id)):
            if row.is_manual:
                continue
            summaries.append(_serialize_shared_workspace(row, str(account.user_id), account.email))
    return summaries


def _workspace_launch_mode(
    backend_resolver: BackendResolverInterface, agent_id: AgentId, info: AgentDisplayInfo | None
) -> LaunchMode | None:
    """The mode the workspace was created with: its stamped label, else the one its provider instance implies.

    Workspaces created before the label was stamped carry none, and the provider
    instance determines the mode, so they are not reported as unplaced.
    """
    stamped = backend_resolver.get_agent_label(agent_id, LAUNCH_MODE_LABEL)
    if stamped is not None:
        try:
            return LaunchMode(stamped)
        except ValueError:
            logger.warning(
                "Agent {} carries a {} label that is not a launch mode: {!r}", agent_id, LAUNCH_MODE_LABEL, stamped
            )
    if info is None or not info.provider_name:
        return None
    return launch_mode_for_provider_name(info.provider_name)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(WorkspaceListResponse))
def _handle_list_workspaces() -> WorkspaceListResponse:
    """List all workspaces, including destroyed-but-still-backed-up ones and the ones shared with an account here."""
    backend_resolver = get_state().backend_resolver
    workspaces = tuple(_serialize_workspace(agent_id) for agent_id in backend_resolver.list_known_workspace_ids())
    return WorkspaceListResponse(workspaces=workspaces + tuple(_shared_workspace_summaries()))


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(CloudAccountsResponse))
def _handle_list_cloud_accounts() -> CloudAccountsResponse:
    """List the cloud connections a workspace can be created on from this device.

    A connection's ``name`` is what a create request takes as ``cloud_account``.
    The listing is the create form's connection picker (alias, backend, pinned
    region, a masked key hint), never a credential, so it rides the
    ``minds-workspaces-read`` grant like the rest of the workspace metadata.
    """
    usable_views = available_connection_views(get_state().connection_store)
    return CloudAccountsResponse(cloud_accounts=tuple(_cloud_account_summary(view) for view in usable_views))


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(AccountsResponse))
def _handle_list_accounts() -> AccountsResponse:
    """List the accounts signed in on this device (id + email + display name).

    Lets a caller turn a known email into the account id the
    workspace-association API (``PATCH /api/v1/workspaces/<id>``) accepts. Empty
    when no session store is configured. This route is gated by the
    ``minds-accounts-read`` permission, which is NOT in the agent baseline -- an
    agent must be granted it explicitly before it can enumerate accounts.
    """
    session_store = get_state().session_store
    accounts = (
        tuple(
            AccountSummary(account_id=account.user_id, email=account.email, display_name=account.display_name)
            for account in session_store.list_accounts()
        )
        if session_store is not None
        else ()
    )
    return AccountsResponse(accounts=accounts)


def _signed_in_account_or_none(account_id: str) -> AccountSession | None:
    session_store = get_state().session_store
    return session_store.get_session(account_id) if session_store is not None else None


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(AccountHostedWorkspacesResponse))
def _handle_list_account_hosted_workspaces(account_id: str) -> AccountHostedWorkspacesResponse | Response:
    """Name the workspaces this device runs for one signed-in account.

    The shared-workspaces page lists an account's shares from the connector
    itself; this is the one thing about them only this device knows. The share
    of a workspace named here is stopped through the DELETE route below, since
    that writes into the workspace. Lives in its own ``account-shares``
    namespace rather than under ``/accounts`` because the gateway's
    ``minds-accounts-read`` permission covers the whole ``/api/v1/accounts``
    subtree, and what an account shares is more than that permission (listing
    the signed-in accounts) lets an agent see.
    """
    state = get_state()
    account = _signed_in_account_or_none(account_id)
    if account is None or state.session_store is None:
        return _sharing_refusal_response("This account is not signed in.", SharingFailureReason.NOT_SIGNED_IN, 404)
    workspace_ids = hosted_workspace_ids_of_account(str(account.email), state.session_store, state.backend_resolver)
    return AccountHostedWorkspacesResponse(
        account_id=str(account.user_id), email=str(account.email), workspace_ids=tuple(workspace_ids)
    )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(AccountShareRemovedResponse))
def _handle_remove_account_share(account_id: str, host_id: str) -> AccountShareRemovedResponse | Response:
    """Stop sharing a workspace this device runs for the account: clear its share materials, then delete the share.

    Idempotent (a workspace already unpublished answers ``stopped_sharing``).
    The workspace's grants document stays where it is, as an unpublish leaves
    it. A share of anything else is refused with 404 ``NOT_HOSTED_HERE``: this
    device has nothing to clear for it, and the page removes it at the
    connector itself.
    """
    state = get_state()
    account = _signed_in_account_or_none(account_id)
    if account is None or state.session_store is None:
        return _sharing_refusal_response("This account is not signed in.", SharingFailureReason.NOT_SIGNED_IN, 404)
    if state.imbue_cloud_cli is None:
        return _sharing_refusal_response(
            "Imbue Cloud is not configured on this app.", SharingFailureReason.UNAVAILABLE, 503
        )
    try:
        with state.machine_sharing_locks.get_lock(host_id):
            try:
                is_stopped = stop_sharing_hosted_workspace(
                    str(account.email),
                    host_id,
                    state.imbue_cloud_cli,
                    state.session_store,
                    state.backend_resolver,
                    state.forward_identity,
                    state.machine_operator,
                    state.workspace_routes_client,
                    state.share_state_reader,
                )
            finally:
                state.invalidate_sharing_caches(host_id)
    except SharingError as exc:
        return _sharing_error_response(exc)
    if not is_stopped:
        return _sharing_refusal_response(
            "This device runs no workspace on that host for this account.",
            SharingFailureReason.NOT_HOSTED_HERE,
            404,
        )
    return AccountShareRemovedResponse(host_id=host_id, outcome=ShareRemovalOutcome.STOPPED_SHARING)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(TimezoneResponse))
def _handle_timezone() -> TimezoneResponse:
    """Return the host machine's IANA timezone (empty when undeterminable).

    Lets a workspace agent resolve "the user's local time" (e.g. the scheduler's
    "3 AM" runs) by pulling the timezone from the desktop client on demand.
    Baseline-granted at the latchkey gateway (like the API schema document), so
    every agent can read it without a per-agent grant.

    CLEANUP: the creating client now writes ``data/.state/user_timezone`` into each
    workspace once at create (spec section 8.4), and new templates no longer fetch this
    route at boot; remove it (and its baseline latchkey grant) once no supported template
    fetches it.
    """
    return TimezoneResponse(timezone=read_host_timezone())


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(WorkspaceSummary))
def _handle_get_workspace(agent_id: str) -> WorkspaceSummary | Response:
    """Return the detail summary for one workspace."""
    parsed_id = AgentId(agent_id)
    backend_resolver = get_state().backend_resolver
    if parsed_id not in backend_resolver.list_known_workspace_ids():
        return _json_error(f"Unknown workspace {agent_id}", 404)
    return _serialize_workspace(parsed_id)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(WorkspaceVersionResponse))
def _handle_workspace_version(agent_id: str) -> WorkspaceVersionResponse | Response:
    """Return version info: the immutable created-at version plus, when online, git-derived current + history.

    ``original_minds_version`` (the create-time label) is always returned.
    ``current_minds_version`` and ``upgrade_merges`` are read from the
    workspace's own git via ``mngr exec`` and are best-effort: an offline
    workspace (or one whose git has no version to report) reports ``null`` /
    ``[]`` for them.
    """
    parsed_id = AgentId(agent_id)
    backend_resolver = get_state().backend_resolver
    if parsed_id not in backend_resolver.list_known_workspace_ids():
        return _json_error(f"Unknown workspace {agent_id}", 404)
    if is_workspace_too_new(get_state().workspace_routes_client, parsed_id):
        return make_newer_workspace_response()

    original = backend_resolver.get_agent_label(parsed_id, ORIGINAL_MINDS_VERSION_LABEL)
    # The (best-effort) in-workspace git read runs through the shared
    # warm-process MngrCaller (initialized at startup); any failure yields the
    # empty/None defaults rather than raising.
    git_version = workspace_version.read_workspace_git_version(
        agent_address=build_agent_address(parsed_id, backend_resolver),
        mngr_caller=get_state().mngr_caller or get_default_mngr_caller(),
    )
    return WorkspaceVersionResponse(
        agent_id=str(parsed_id),
        original_minds_version=original,
        current_minds_version=git_version.current_minds_version,
        upgrade_merges=tuple(
            UpgradeMergeSummary(
                commit_sha=merge.commit_sha,
                committed_at=merge.committed_at.isoformat() if merge.committed_at is not None else None,
                summary=merge.summary,
            )
            for merge in git_version.upgrade_merges
        ),
    )


# Exit budget for the per-request concurrency group in the backups route. The
# check thread is bounded by the check's own exec timeout, so this margin
# guarantees the group exit waits the check out (a slow check delays the
# response) instead of timing out the strand and turning the route into a 500.
_BACKUP_DETAIL_EXIT_TIMEOUT_SECONDS: Final[float] = backup_verification.CHECK_EXEC_TIMEOUT_SECONDS + 30.0


class _WorkspaceSnapshotListing(FrozenModel):
    """The snapshot half of the per-workspace backups response."""

    snapshots: tuple[BackupSnapshotSummary, ...] = Field(description="The requested window, newest-first")
    total: int = Field(description="Total snapshots available, ignoring limit/offset")
    is_backing_up: bool = Field(description="Whether a (non-stale) restic backup is currently running")
    error: str | None = Field(default=None, description="Why the listing failed, when it did")


def _list_workspace_snapshots_safely(
    paths: InstallationPaths,
    parsed_id: AgentId,
    *,
    limit: int | None,
    offset: int,
    # How long the snapshot listing itself may take. The in-progress probe that
    # follows keeps the status budget either way: it reads only the repository
    # lock, so its cost does not grow with the repository.
    listing_timeout_seconds: float,
    # Passed explicitly (not read from ``get_state``) so this can run on a
    # concurrency-group worker thread, where the Flask app-context proxy is
    # unavailable -- e.g. the streaming batch backups endpoint's fan-out.
    parent_cg: ConcurrencyGroup | None,
) -> _WorkspaceSnapshotListing:
    """List a workspace's snapshots + in-progress flag, degrading errors into the payload.

    An unconfigured workspace (no canonical env) is an ordinary empty listing,
    not an error -- NOT_CONFIGURED surfaces through the verification half.

    ``restic snapshots`` always reads the full repository index, so ``limit`` /
    ``offset`` do not save that work; they trim the newest-first window that is
    serialized into the response (``total`` still reports the full count so the
    UI can page). ``limit=None`` returns every snapshot from ``offset`` onward.
    """
    if not has_canonical_env(paths, parsed_id):
        return _WorkspaceSnapshotListing(snapshots=(), total=0, is_backing_up=False)
    try:
        snapshots = backup_status.list_workspace_snapshots(
            paths, parsed_id, parent_cg=parent_cg, timeout_seconds=listing_timeout_seconds
        )
    except BackupProvisioningError as e:
        logger.warning("Backup snapshot listing failed for {}: {}", parsed_id, e)
        return _WorkspaceSnapshotListing(snapshots=(), total=0, is_backing_up=False, error=str(e))
    # Whether a backup is running *right now* (non-stale restic lock). The
    # snapshot list alone can't express this, so the landing page reads this
    # flag to show the live "Backing up..." badge.
    is_backing_up = backup_status.is_workspace_backing_up(
        paths, parsed_id, now=datetime.now(timezone.utc), parent_cg=parent_cg
    )
    # restic returns oldest-first; the API documents newest-first so callers
    # (settings recent table, full-history page) do not re-sort.
    ordered = _snapshots_newest_first(snapshots)
    end = None if limit is None else offset + limit
    return _WorkspaceSnapshotListing(
        snapshots=ordered[offset:end],
        total=len(ordered),
        is_backing_up=is_backing_up,
    )


def _snapshots_newest_first(snapshots: Sequence[restic_cli.ResticSnapshot]) -> tuple[BackupSnapshotSummary, ...]:
    """Serialize restic's oldest-first listing as the API's newest-first summaries."""
    ordered = sorted(snapshots, key=lambda snapshot: snapshot.time, reverse=True)
    return tuple(
        BackupSnapshotSummary(
            snapshot_id=snapshot.snapshot_id,
            short_id=snapshot.short_id,
            time=snapshot.time.isoformat(),
            paths=tuple(snapshot.paths),
            hostname=snapshot.hostname,
            tags=tuple(snapshot.tags),
            total_size_bytes=snapshot.total_size_bytes,
        )
        for snapshot in ordered
    )


def _is_previous_destination_reaped(
    archive: ArchivedBackupEnv, cli: ImbueCloudCli | None, account_email: str | None
) -> bool:
    """Whether the connector says the archived env's backup is gone (a reaped legacy bucket or store repository).

    Only the connector's answer counts: a restic failure alone (the listing
    that led here) may be a network blip, and a BYO backend or an account
    this device cannot ask for is never judged gone.
    """
    if cli is None or account_email is None:
        return False
    try:
        target = backup_target_from_env(archive.path.read_text())
    except OSError as e:
        logger.debug("Could not read archived env {} to ask the connector about its storage: {}", archive.path, e)
        return False
    if target is None:
        return False
    try:
        return not is_backup_target_present(cli, account_email, target)
    except ImbueCloudCliError as e:
        logger.debug("Could not ask the connector whether {} still exists: {}", target, e)
        return False


def _list_previous_repositories_safely(
    paths: InstallationPaths,
    parsed_id: AgentId,
    *,
    listing_timeout_seconds: float,
    parent_cg: ConcurrencyGroup | None,
    cli: ImbueCloudCli | None,
    account_email: str | None,
) -> tuple[PreviousBackupRepository, ...]:
    """List the snapshots at each of the workspace's previous backup destinations, newest archive first.

    A destination whose listing fails is reported with its error rather than
    hiding the others, unless the connector confirms its storage is gone (the
    legacy reap or the retention reaper got to it): then the archived env is
    just a dead credential, so it is removed and the destination omitted.
    """
    previous: list[PreviousBackupRepository] = []
    for archive in list_previous_destination_envs(paths, parsed_id):
        try:
            snapshots = backup_status.list_workspace_snapshots(
                paths,
                parsed_id,
                parent_cg=parent_cg,
                timeout_seconds=listing_timeout_seconds,
                archive_id=archive.archive_id,
            )
        except BackupProvisioningError as e:
            logger.debug("Previous backup storage {} of {} could not be listed: {}", archive.archive_id, parsed_id, e)
            if _is_previous_destination_reaped(archive, cli, account_email):
                logger.info(
                    "Previous backup storage {} of {} is gone; dropping its archived env",
                    archive.archive_id,
                    parsed_id,
                )
                archive.path.unlink(missing_ok=True)
                continue
            previous.append(
                PreviousBackupRepository(
                    archive_id=archive.archive_id, archived_at=archive.archived_at.isoformat(), snapshots_error=str(e)
                )
            )
            continue
        previous.append(
            PreviousBackupRepository(
                archive_id=archive.archive_id,
                archived_at=archive.archived_at.isoformat(),
                snapshots=_snapshots_newest_first(snapshots),
            )
        )
    return tuple(previous)


def _require_workspace_facts_cache(state: DesktopClientState) -> WorkspaceFactsCache | Response:
    """The per-workspace facts cache, or a 501 for a build without one (no data dir)."""
    if state.workspace_facts_cache is None:
        return _json_error("Backups are not configured", 501)
    return state.workspace_facts_cache


def _check_backup_service_safely(
    paths: InstallationPaths,
    parsed_id: AgentId,
    # Resolved on the request thread and passed explicitly: this runs on a
    # concurrency-group thread, where the Flask app-context state proxy
    # (get_state) is unavailable.
    resolver: BackendResolverInterface,
    facts_cache: WorkspaceFactsCache,
    parent_cg: ConcurrencyGroup | None,
    session_store: MultiAccountSessionStore | None,
    is_workspace_env_its_own: bool | None,
) -> "backup_verification.BackupServiceCheck":
    """Run the backup-service check, degrading a crash to UNKNOWN (no badge)."""
    try:
        return backup_verification.check_backup_service_for_workspace(
            paths,
            parsed_id,
            resolver=resolver,
            facts_cache=facts_cache,
            note_credentials_set=_backup_credentials_set_note(session_store, parsed_id),
            is_workspace_env_its_own=is_workspace_env_its_own,
            parent_cg=parent_cg,
        )
    except BackupProvisioningError as e:
        # A real error (e.g. the adoption write to the canonical env store
        # failed); the response still degrades to UNKNOWN rather than failing.
        logger.warning("Backup service check for {} failed: {}", parsed_id, e)
        return backup_verification.BackupServiceCheck(state=backup_verification.BackupServiceCheckState.UNKNOWN)


def _backup_account_email_for(parsed_id: AgentId) -> str | None:
    """The email of the account whose synced record names the workspace, or None when no record synced here."""
    session_store = get_state().session_store
    if session_store is None or session_store.record_store is None:
        return None
    found = session_store.record_store.find_record_any_state(str(parsed_id))
    if found is None:
        return None
    return session_store.record_store.account_email_for(found[0])


def _key_state_and_provider_kind_of_record(parsed_id: AgentId) -> tuple[AccountKeyState, str] | None:
    """The key state of the account whose synced record names the workspace, and the provider the record is judged by.

    That provider is the one the record store seals by: the one this
    device's own discovery places the workspace on, where it knows the
    workspace. None when no record of the workspace synced here.
    """
    session_store = get_state().session_store
    if session_store is None or session_store.record_store is None:
        return None
    record_store = session_store.record_store
    found = record_store.find_record_any_state(str(parsed_id))
    if found is None:
        return None
    user_id, record = found
    return record_store.key_state_of_account(user_id), record_store.provider_kind_a_part_is_judged_by(record)


def _is_record_without_backup_credentials(parsed_id: AgentId) -> bool:
    """Whether the workspace is under an account whose record of it cannot carry its backup credentials.

    That is a workspace that is not on Imbue Cloud, under an account with no
    master password: its credentials stay on the device that holds them.
    """
    found = _key_state_and_provider_kind_of_record(parsed_id)
    if found is None:
        return False
    key_state, provider_kind = found
    return not is_record_part_sealable(key_state, provider_kind)


def _is_master_password_needed_for_own_storage(parsed_id: AgentId) -> bool:
    """Whether the workspace is on Imbue Cloud under an account with no master password.

    Its record's encrypted part is then sealed under a key the connector can
    derive, and would carry the keys of storage of the user's own.
    """
    found = _key_state_and_provider_kind_of_record(parsed_id)
    if found is None:
        return False
    key_state, provider_kind = found
    return key_state is AccountKeyState.DEFAULT and is_imbue_cloud_provider_kind(provider_kind)


def _is_master_password_question_raised_by_enabling_backups(parsed_id: AgentId) -> bool:
    """Whether turning backups on for the workspace would raise the question of setting a master password.

    It would for a workspace that is not on Imbue Cloud, under an account
    that has no master password and whose owner has not answered "Not now" on
    this device: the question a create with backups raises, for backups that
    are turned on later.
    """
    state = get_state()
    session_store = state.session_store
    if session_store is None or session_store.record_store is None:
        return False
    record_store = session_store.record_store
    found = record_store.find_record_any_state(str(parsed_id))
    if found is None:
        return False
    user_id, record = found
    return is_master_password_answer_awaited_for_backups(
        session_store,
        state.minds_config,
        user_id,
        is_on_imbue_cloud=is_imbue_cloud_provider_kind(record_store.provider_kind_a_part_is_judged_by(record)),
    )


def _materialize_env_from_record_if_missing(paths: InstallationPaths, parsed_id: AgentId) -> None:
    """Best-effort: write the backup env from the workspace's synced record.

    Lets backup status / export work for workspaces this device never
    provisioned (hosted on another device, or destroyed elsewhere), provided
    the account is unlocked here. A miss is fine -- the caller degrades to
    the ordinary not-configured behavior.
    """
    session_store = get_state().session_store
    if session_store is None or session_store.record_store is None:
        return
    if has_canonical_env(paths, parsed_id):
        return
    session_store.record_store.materialize_env_from_record(str(parsed_id))


def _parse_snapshot_limit_offset() -> "tuple[int | None, int] | Response":
    """Parse the optional non-negative ``limit``/``offset`` snapshot-window params.

    ``limit`` absent means "all snapshots" (backward compatible); ``limit=0``
    means "none". Parsed from the raw strings (not Flask's ``type=int``, which
    silently swallows garbage as the default) so a malformed value is a loud
    400 rather than silently meaning "all"/"0".
    """
    raw_limit = request.args.get("limit", default=None)
    raw_offset = request.args.get("offset", default=None)
    try:
        limit = int(raw_limit) if raw_limit is not None else None
        offset = int(raw_offset) if raw_offset is not None else 0
    except ValueError:
        return _json_error("'limit' and 'offset' must be non-negative integers", 400)
    if (limit is not None and limit < 0) or offset < 0:
        return _json_error("'limit' and 'offset' must be non-negative integers", 400)
    return limit, offset


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(WorkspaceBackupsResponse))
def _handle_workspace_backups(agent_id: str) -> WorkspaceBackupsResponse | Response:
    """One workspace's snapshot listing + live backing-up flag (fast; no exec).

    ``?include_previous=1`` adds the snapshots of the workspace's previous
    backup destinations (its archived envs), each listed as its own
    repository. Runs restic from this machine, so it works even when the
    workspace is offline or destroyed -- and never waits on the (slow,
    exec-based) service verification, which lives on the separate
    ``backup-check`` route.
    Cross-workspace parallelism is the frontend's job: it fans out one
    request per workspace.
    """
    parsed_id = AgentId(agent_id)
    limit_offset = _parse_snapshot_limit_offset()
    if isinstance(limit_offset, Response):
        return limit_offset
    limit, offset = limit_offset
    state = get_state()
    paths: InstallationPaths | None = state.api_v1_paths
    if paths is None:
        return _json_error("Backups are not configured", 501)
    _materialize_env_from_record_if_missing(paths, parsed_id)
    listing = _list_workspace_snapshots_safely(
        paths,
        parsed_id,
        limit=limit,
        offset=offset,
        listing_timeout_seconds=backup_status.HISTORY_RESTIC_TIMEOUT_SECONDS,
        parent_cg=state.root_concurrency_group,
    )
    # Previous destinations cost one restic listing each, so only the full
    # history page asks for them; the landing badges and settings never do.
    previous = (
        _list_previous_repositories_safely(
            paths,
            parsed_id,
            listing_timeout_seconds=backup_status.HISTORY_RESTIC_TIMEOUT_SECONDS,
            parent_cg=state.root_concurrency_group,
            cli=state.imbue_cloud_cli,
            account_email=_backup_account_email_for(parsed_id),
        )
        if request.args.get("include_previous") == "1"
        else ()
    )
    is_configured = has_canonical_env(paths, parsed_id)
    return WorkspaceBackupsResponse(
        agent_id=str(parsed_id),
        is_configured=is_configured,
        is_restorable_from_this_device_only=is_configured and _is_record_without_backup_credentials(parsed_id),
        is_master_password_question_raised_by_enabling=_is_master_password_question_raised_by_enabling_backups(
            parsed_id
        ),
        is_master_password_needed_for_own_storage=_is_master_password_needed_for_own_storage(parsed_id),
        is_backing_up=listing.is_backing_up,
        snapshots=listing.snapshots,
        snapshots_total=listing.total,
        snapshots_error=listing.error,
        previous_repositories=previous,
    )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(WorkspaceBackupCheckResponse))
def _handle_workspace_backup_check(agent_id: str) -> WorkspaceBackupCheckResponse | Response:
    """One workspace's backup-service verification verdict (slow: execs into it).

    The exec-based check runs on a concurrency-group thread while the request
    thread probes the newest snapshot, whose age (against the workspace uptime
    the check reports) yields the BACKUPS_STALE verdict -- the catch-all for a
    configured-but-silently-dead backup pipeline.
    """
    parsed_id = AgentId(agent_id)
    state = get_state()
    paths: InstallationPaths | None = state.api_v1_paths
    if paths is None:
        return _json_error("Backups are not configured", 501)
    if is_workspace_too_new(state.workspace_routes_client, parsed_id):
        return make_newer_workspace_response()
    _materialize_env_from_record_if_missing(paths, parsed_id)

    facts_cache = _require_workspace_facts_cache(state)
    if isinstance(facts_cache, Response):
        return facts_cache
    check_results: list[backup_verification.BackupServiceCheck] = []
    resolver = state.backend_resolver
    parent_cg = state.root_concurrency_group
    session_store = state.session_store
    is_workspace_env_its_own = is_workspace_setting_up_its_own_backups(state.workspace_routes_client, parsed_id)

    def _run_check_into_results() -> None:
        check_results.append(
            _check_backup_service_safely(
                paths, parsed_id, resolver, facts_cache, parent_cg, session_store, is_workspace_env_its_own
            )
        )

    cg_name = f"backup-detail-{parsed_id}"
    cg = (
        parent_cg.make_concurrency_group(name=cg_name, exit_timeout_seconds=_BACKUP_DETAIL_EXIT_TIMEOUT_SECONDS)
        if parent_cg is not None
        else ConcurrencyGroup(name=cg_name, exit_timeout_seconds=_BACKUP_DETAIL_EXIT_TIMEOUT_SECONDS)
    )
    with cg:
        cg.start_new_thread(target=_run_check_into_results, name=f"backup-check-{parsed_id}")
        # Only the newest snapshot's age matters for staleness; errors degrade
        # into the listing so a broken repo never fails the whole check.
        listing = _list_workspace_snapshots_safely(
            paths,
            parsed_id,
            limit=1,
            offset=0,
            listing_timeout_seconds=backup_status.STATUS_RESTIC_TIMEOUT_SECONDS,
            parent_cg=parent_cg,
        )
    check = (
        check_results[0]
        if check_results
        else backup_verification.BackupServiceCheck(state=backup_verification.BackupServiceCheckState.UNKNOWN)
    )

    # Fold staleness into the verdict: only when configured and the snapshot
    # probe itself worked (a failed probe is "unknown", not "stale").
    newest_time = datetime.fromisoformat(listing.snapshots[0].time) if listing.snapshots else None
    is_stale_check_applicable = (
        has_canonical_env(paths, parsed_id)
        and listing.error is None
        and check.state
        in (backup_verification.BackupServiceCheckState.OK, backup_verification.BackupServiceCheckState.PROBLEMS)
    )
    if is_stale_check_applicable and backup_verification.is_backup_history_stale(
        newest_snapshot_time=newest_time,
        uptime_seconds=check.uptime_seconds,
        is_backing_up=listing.is_backing_up,
        now=datetime.now(timezone.utc),
    ):
        checked = check.with_added_problem(backup_verification.BackupServiceProblem.BACKUPS_STALE)
    else:
        checked = check

    return WorkspaceBackupCheckResponse(
        agent_id=str(parsed_id),
        check_state=checked.state.value,
        problems=tuple(problem.value for problem in checked.problems),
        installed_version=checked.installed_version,
        minimum_version=checked.minimum_version,
        update_target_version=backup_verification.update_target_backup_tag(),
        check_detail=checked.detail,
        is_verification_enabled=is_backup_verification_enabled(facts_cache, parsed_id),
    )


# Max concurrent restic listings for the streaming batch endpoint, so a large
# workspace list doesn't flood the server thread pool (or the R2 backend) at
# once. Bounds the fan-out the way the browser's six-connection cap used to.
_BACKUPS_STREAM_CONCURRENCY: Final[int] = 4

# Give up waiting on any single workspace's summary after this long, so one
# wedged restic call can't keep the streamed response (and its connection) open
# forever; every row still pending at that point is degraded to an ``error``
# line (see ``_drain_backup_summary_rows``) so no badge is left unresolved.
_BACKUPS_STREAM_ROW_TIMEOUT_SECONDS: Final[float] = 30.0


def _build_backup_summary(
    paths: InstallationPaths, parsed_id: AgentId, created_at: str | None, parent_cg: ConcurrencyGroup | None
) -> dict[str, object]:
    """One workspace's landing-badge backup summary (snapshots + live flag + create time).

    Only the newest snapshot's time is needed for the badge, so this lists with
    ``limit=1``; ``_list_workspace_snapshots_safely`` degrades any restic error
    into an empty listing (with ``error`` set, so the badge can say "unknown"
    instead of a false "No backups").
    """
    listing = _list_workspace_snapshots_safely(
        paths,
        parsed_id,
        limit=1,
        offset=0,
        listing_timeout_seconds=backup_status.STATUS_RESTIC_TIMEOUT_SECONDS,
        parent_cg=parent_cg,
    )
    return {
        "agent_id": str(parsed_id),
        "snapshots": [{"time": snapshot.time} for snapshot in listing.snapshots],
        "is_backing_up": listing.is_backing_up,
        "created_at": created_at,
        "error": listing.error,
    }


def _degraded_backup_summary(agent_id: str, created_at: str | None, error: str) -> dict[str, object]:
    """A placeholder summary for a workspace whose probe never delivered a row.

    Carries ``error`` so the badge resolves to "Backup status unknown" rather
    than a false "No backups" -- and so no requested row is ever left without a
    line (an unresolved row would otherwise sit on "Checking..." forever).
    """
    return {
        "agent_id": agent_id,
        "snapshots": [],
        "is_backing_up": False,
        "created_at": created_at,
        "error": error,
    }


def _build_backup_summary_safely(
    paths: InstallationPaths, agent_id: str, created_at: str | None, parent_cg: ConcurrencyGroup | None
) -> dict[str, object]:
    """Build one workspace's backup summary, degrading a crashed probe to an ``error`` row.

    Always returns exactly one row: a probe that crashes (e.g. the concurrency
    group refuses a restic subprocess mid-shutdown) degrades to an ``error``
    summary so the stream's per-agent accounting never comes up short.
    """
    try:
        return _build_backup_summary(paths, AgentId(agent_id), created_at, parent_cg)
    except (OSError, RuntimeError, ConcurrencyGroupError) as e:
        logger.warning("Backup summary probe failed for {}: {}", agent_id, e)
        return _degraded_backup_summary(agent_id, created_at, f"backup status probe failed: {e}")


def _put_backup_summary_into_queue(
    *,
    result_queue: "queue.Queue[dict[str, object]]",
    semaphore: threading.Semaphore,
    paths: InstallationPaths,
    agent_id: str,
    created_at: str | None,
    parent_cg: ConcurrencyGroup | None,
) -> None:
    """Compute one workspace's backup summary (bounded by ``semaphore``) and enqueue it."""
    with semaphore:
        result_queue.put(_build_backup_summary_safely(paths, agent_id, created_at, parent_cg))


def _stream_workspace_backup_summaries(
    paths: InstallationPaths,
    agent_ids: tuple[str, ...],
    created_at_by_agent_id: Mapping[str, str | None],
    parent_cg: ConcurrencyGroup | None,
) -> Iterator[str]:
    """Yield one NDJSON backup-summary line per workspace, newest-resolved first.

    Each workspace is listed on its own worker thread (bounded concurrency), and
    its summary is streamed the moment it resolves -- so fast workspaces paint
    immediately and a single slow ``restic`` probe never delays the rest. Every
    requested workspace gets exactly one line: a worker that cannot be spawned
    or that misses the row timeout is degraded to an ``error`` summary rather
    than silently dropped, so the client never leaves a row unresolved.
    """
    if parent_cg is None:
        # No concurrency group (minimal setups): compute sequentially, still
        # streaming each line as it resolves -- with the same crash-to-error
        # degradation as the threaded path, so every row gets its line.
        for agent_id in agent_ids:
            summary = _build_backup_summary_safely(paths, agent_id, created_at_by_agent_id.get(agent_id), None)
            yield json.dumps(summary) + "\n"
        return
    result_queue: queue.Queue[dict[str, object]] = queue.Queue()
    semaphore = threading.Semaphore(_BACKUPS_STREAM_CONCURRENCY)
    for agent_id in agent_ids:
        try:
            parent_cg.start_new_thread(
                target=_put_backup_summary_into_queue,
                kwargs={
                    "result_queue": result_queue,
                    "semaphore": semaphore,
                    "paths": paths,
                    "agent_id": agent_id,
                    "created_at": created_at_by_agent_id.get(agent_id),
                    "parent_cg": parent_cg,
                },
                name=f"backup-summary-{agent_id}",
                daemon=True,
                is_checked=False,
            )
        except (OSError, RuntimeError, ConcurrencyGroupError) as e:
            # The worker never started (resource exhaustion / group shutdown);
            # its row must still resolve, so enqueue the degraded summary here.
            logger.warning("Could not spawn a backup-summary worker for {}: {}", agent_id, e)
            result_queue.put(
                _degraded_backup_summary(
                    agent_id, created_at_by_agent_id.get(agent_id), f"backup status probe failed: {e}"
                )
            )
    yield from _drain_backup_summary_rows(
        result_queue, agent_ids, created_at_by_agent_id, _BACKUPS_STREAM_ROW_TIMEOUT_SECONDS
    )


def _drain_backup_summary_rows(
    result_queue: "queue.Queue[dict[str, object]]",
    agent_ids: tuple[str, ...],
    created_at_by_agent_id: Mapping[str, str | None],
    row_timeout_seconds: float,
) -> Iterator[str]:
    """Yield one NDJSON line per requested agent as summaries arrive on the queue.

    When no summary arrives within ``row_timeout_seconds`` (a wedged worker),
    every still-pending agent gets a degraded ``error`` line -- the stream must
    resolve every requested row, never silently drop one.
    """
    # Track which requested rows are still owed a line (as a list, not a set:
    # the same id requested twice legitimately gets two lines).
    pending_agent_ids = list(agent_ids)
    for _ in agent_ids:
        try:
            summary = result_queue.get(timeout=row_timeout_seconds)
        except queue.Empty:
            logger.warning(
                "Timed out waiting for backup summaries; degrading {} unresolved row(s)", len(pending_agent_ids)
            )
            for pending_id in pending_agent_ids:
                degraded = _degraded_backup_summary(
                    pending_id, created_at_by_agent_id.get(pending_id), "backup status probe timed out"
                )
                yield json.dumps(degraded) + "\n"
            return
        summary_agent_id = str(summary.get("agent_id", ""))
        if summary_agent_id in pending_agent_ids:
            pending_agent_ids.remove(summary_agent_id)
        yield json.dumps(summary) + "\n"


def _start_backup_store_migration_scan(
    state: DesktopClientState, paths: InstallationPaths, agent_ids: list[AgentId]
) -> None:
    """Offer the batch's workspaces to the migration manager on a thread of the root group.

    The scan lists the store's repositories through the CLI (a subprocess) for
    any legacy workspace it finds, so it runs off the request thread: the
    stream's first row never waits on it. The manager claims each workspace
    itself, so scans from consecutive batches may overlap.
    """
    root_cg = state.root_concurrency_group
    if root_cg is None or not agent_ids:
        return
    try:
        start_mngr_thread(
            root_cg,
            target=state.backup_store_migration_manager.maybe_start_migrations,
            args=(agent_ids,),
            kwargs={
                "paths": paths,
                "imbue_cloud_cli": state.imbue_cloud_cli,
                "resolver": state.backend_resolver,
                "registry": state.workspace_operation_registry,
                "session_store": state.session_store,
                "record_store": state.session_store.record_store if state.session_store is not None else None,
                "parent_cg": root_cg,
                "workspace_routes": state.workspace_routes_client,
            },
            name="backup-store-migration-scan",
            daemon=True,
            # A scan that fails is logged, not raised into the app's root group.
            is_checked=False,
            on_failure=_log_backup_store_migration_scan_failure,
        )
    except (OSError, RuntimeError, ConcurrencyGroupError) as exc:
        logger.warning("Could not start the backup-store migration scan: {}", exc)


def _log_backup_store_migration_scan_failure(exc: BaseException) -> None:
    logger.opt(exception=exc).warning("The backup-store migration scan failed")


@require_api_or_cookie_auth
def _handle_workspaces_backups_stream() -> Response:
    """Stream every requested workspace's landing backup badge as NDJSON.

    Replaces the landing page's per-workspace fetch fan-out (which saturated the
    browser's six-connections-per-origin pool and blocked navigation): the page
    now makes ONE request and applies each ``{agent_id, snapshots, is_backing_up,
    created_at, error}`` line as it streams in. Workspaces are named via repeated
    ``?agent_id=`` params (the ids the page rendered), so every rendered row gets
    a line even if discovery has since drifted.
    """
    state = get_state()
    paths: InstallationPaths | None = state.api_v1_paths
    if paths is None:
        return _json_error("Backups are not configured", 501)
    requested_ids = tuple(request.args.getlist("agent_id"))
    # Partition out params that are not workspace agent ids (the workspace list
    # also renders create-attempt and remote rows, and a client may batch those
    # ids in). Each still gets a degraded line -- no requested row is left
    # unresolved -- and one bad id can no longer fail the entire stream, which
    # would flip every landing badge to "Backup status unknown".
    valid_agent_ids: list[str] = []
    invalid_agent_ids: list[str] = []
    # Resolve create time + materialize any synced-record env on the request
    # thread (get_state is unavailable on the worker threads below).
    created_at_by_agent_id: dict[str, str | None] = {}
    for agent_id in requested_ids:
        try:
            parsed_id = AgentId(agent_id)
        except InvalidRandomIdError:
            invalid_agent_ids.append(agent_id)
            continue
        valid_agent_ids.append(agent_id)
        _materialize_env_from_record_if_missing(paths, parsed_id)
        info = state.backend_resolver.get_agent_display_info(parsed_id)
        created_at_by_agent_id[agent_id] = (
            info.create_time.isoformat() if info is not None and info.create_time is not None else None
        )
    # The status batch is also what drives the legacy-to-store backup
    # migration: a few of the rendered workspaces still on a legacy bucket
    # start moving per pass (tracked operations, online workspaces only).
    _start_backup_store_migration_scan(state, paths, [AgentId(agent_id) for agent_id in valid_agent_ids])
    invalid_rows = (
        json.dumps(_degraded_backup_summary(invalid_id, None, "not a workspace agent id")) + "\n"
        for invalid_id in invalid_agent_ids
    )
    valid_rows = _stream_workspace_backup_summaries(
        paths, tuple(valid_agent_ids), created_at_by_agent_id, state.root_concurrency_group
    )
    return make_streaming_response(
        itertools.chain(invalid_rows, valid_rows),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@require_api_or_cookie_auth
def _handle_workspace_backup_export(agent_id: str, snapshot_id: str) -> Response:
    """Restore the named snapshot (or ``latest``) and stream it back as a zip.

    ``snapshot_id`` is passed to restic verbatim, so restic's own snapshot
    addressing applies -- in particular ``latest`` exports the newest snapshot
    without the caller having to list them first. ``?repository=<archive id>``
    exports from one of the workspace's previous backup destinations instead
    of its current backups.
    """
    parsed_id = AgentId(agent_id)
    paths: InstallationPaths | None = get_state().api_v1_paths
    if paths is None:
        return _json_error("Backups are not configured", 501)
    _materialize_env_from_record_if_missing(paths, parsed_id)
    backend_resolver = get_state().backend_resolver
    info = backend_resolver.get_agent_display_info(parsed_id)
    host_id = info.host_id if info is not None else str(parsed_id)
    download_label = info.agent_name if info is not None else str(parsed_id)
    archive_id = request.args.get("repository") or None
    try:
        zip_path = export_snapshot_zip(
            paths=paths,
            agent_id=parsed_id,
            host_id=host_id,
            snapshot=snapshot_id,
            parent_cg=get_state().root_concurrency_group,
            archive_id=archive_id,
        )
    except BackupExportError as e:
        return _json_error(str(e), 404)
    except BackupProvisioningError as e:
        logger.warning("Backup export failed for {} snapshot {}: {}", parsed_id, snapshot_id, e)
        return _json_error(str(e), 500)
    return make_file_response(
        path=str(zip_path), media_type="application/zip", filename=f"{download_label}-backup.zip"
    )


# Cross-workspace mutation routes (create / destroy / lifecycle)


@require_api_or_cookie_auth
@API_SPEC.validate(json=CreateWorkspaceRequest, resp=json_response_model(OperationHandleResponse, status_code=202))
def _handle_create_workspace() -> tuple[OperationHandleResponse, int] | Response:
    """Create a new peer workspace; return an operation handle to poll.

    Accepts a JSON body with ``git_url`` (required) and optional ``host_name``,
    ``branch``, ``color``, ``launch_mode`` (default ``DOCKER``), ``account_id``
    (selects the imbue_cloud account for compute/backups -- required when
    ``launch_mode`` is ``IMBUE_CLOUD``), ``region``, and ``app_git_url`` with
    ``app_branch`` (a published app to install into the workspace once it is
    ready; the workspace itself is still created from ``git_url``). No AI-provider or
    Anthropic-key fields exist anymore: workspaces boot unauthenticated and the
    in-workspace sign-in modal is the sole auth surface (a stale ``ai_provider``
    or ``is_onboarding_driven_by_agent`` field from an old client is silently
    ignored). Returns ``202`` with an ``operation_id`` the
    caller polls at ``/api/v1/workspaces/operations/create/<operation_id>``; the
    canonical workspace id appears there once ``mngr create`` returns.

    This is the single create front door for both agents and the browser. To let
    the create page render validation errors inline, a ``400`` carries a
    structured body: ``{"error", "field"}`` names the offending field where
    applicable (agents ignore ``field``), and the no-account imbue_cloud backstop
    returns ``{"error", "redirect_url"}`` pointing at the sign-up flow. An empty
    ``host_name`` is auto-resolved to the next free automatic name, made for the
    ``account_id``'s owner ("Gleb's Workspace", "Gleb's Workspace 2", ...; plain
    "Workspace", "Workspace 2", ... without an account), or from the operator's
    base when ``MINDS_DEFAULT_WORKSPACE_NAME_BASE`` is set.

    Backups and account association match the desktop UI's
    create flow: the optional ``backup_*`` fields (``backup_provider``,
    ``backup_api_key_env``) name where the new workspace's backups go, and --
    when an ``account_id`` is given -- the same hook associates the peer with
    the account. Both reuse the shared helpers in ``workspace_create`` so the
    two front doors stay in lockstep.

    A create under an account that has no master password, of a workspace that
    is not on Imbue Cloud, with backups on, is refused with ``409`` and the
    code ``master_password_required`` until the account's owner has answered
    whether to set one: by setting it, or with "Not now" in the app. The
    refusal's sentence is written for an agent to pass on to the user.

    A create on Imbue Cloud under an account that has no master password,
    with backups sent to storage of the user's own (``backup_provider``
    ``API_KEY``), is refused with a ``400`` that names ``backup_provider``:
    the workspace's record would carry that storage's keys under a key Imbue
    Cloud can derive. Its sentence, too, is written for an agent to pass on.

    The new workspace is handed its initial data by the create (its account's
    settings, this computer's timezone and its backup destination), sets its
    own backups up from it, and the operation is DONE only once the workspace
    says it applied it. That holds with no window open, so a workspace an
    agent creates needs nobody to finish anything.
    """
    agent_creator: AgentCreator | None = get_state().agent_creator
    if agent_creator is None:
        return _json_error("Agent create attempts are not configured", 501)

    # Object shape + ``git_url`` presence/type are enforced by the spectree model;
    # the value-semantic checks below (empty-after-strip, provider rules) stay here.
    body = request.get_json(silent=True, force=True) or {}
    git_url = str(body.get("git_url", "")).strip()
    if not git_url:
        return _json_field_error("Repository URL is required.", "git_url")
    host_name = str(body.get("host_name", "")).strip()
    branch = str(body.get("branch", "")).strip()
    color = color_for_new_workspace(body.get("color"))
    try:
        launch_mode = LaunchMode(str(body.get("launch_mode", LaunchMode.DOCKER.value)))
    except ValueError:
        return _json_error(f"Invalid launch_mode: {body.get('launch_mode')!r}", 400)
    # Docker container runtime (runc vs gVisor's runsc); only consumed for
    # LaunchMode.DOCKER. Defaults to runc; runsc is an explicit opt-in.
    try:
        docker_runtime = DockerRuntime(str(body.get("runtime", default_docker_runtime().value)))
    except ValueError:
        return _json_error(f"Invalid runtime: {body.get('runtime')!r}", 400)
    raw_backup_provider = body.get("backup_provider")
    try:
        submitted_backup_provider = None if raw_backup_provider is None else BackupProvider(str(raw_backup_provider))
    except ValueError:
        return _json_error(f"Invalid backup_provider: {raw_backup_provider!r}", 400)
    backup_api_key_env = str(body.get("backup_api_key_env", ""))
    account_id = str(body.get("account_id", "")).strip()
    is_web_access_enabled = bool(body.get("enable_web_access", False))
    app_git_url = str(body.get("app_git_url") or "").strip()
    app_branch = str(body.get("app_branch") or "").strip()
    if app_branch and not app_git_url:
        return _json_field_error("An app's version needs the app's repository address.", "app_branch")
    app_source: AppSource | None = None
    if app_git_url:
        try:
            app_source = parse_app_source(app_git_url, app_branch)
        except InvalidAppSourceError as exc:
            return _json_field_error(str(exc), "app_git_url")
    if is_web_access_enabled and not account_id:
        # A share is registered under the owning account, so without one there
        # is nothing to publish.
        return _json_field_error(
            "Sharing needs a signed-in account, so turn it off to create this workspace.", "enable_web_access"
        )
    # The request model admits a JSON boolean or null and nothing else.
    use_doorway = body.get("use_doorway")
    if use_doorway is True:
        client_env_config = get_state().client_env_config
        if client_env_config is None or not client_env_config.is_doorway_offered:
            return _json_field_error("The doorway is not offered on this environment.", "use_doorway")
        if not get_state().has_doorway_machine_package():
            return _json_field_error(
                "This app has no doorway installer for the workspace's machine. Build it "
                "(`just doorway-package` in a checkout) and restart the app.",
                "use_doorway",
            )
        if not is_doorway_available_for_launch(launch_mode):
            return _json_field_error(
                f"A {launch_mode.value} workspace has no machine of its own, so it cannot run the doorway.",
                "use_doorway",
            )
        is_machine_on_doorway = True
    elif use_doorway is None:
        # A create that does not say follows the env's default, which never fails it.
        is_machine_on_doorway = (
            is_doorway_available_for_launch(launch_mode) and get_state().is_doorway_on_by_default_here()
        )
    else:
        is_machine_on_doorway = False
    submitted_region = str(body.get("region", "")).strip()
    instance_type = str(body.get("instance_type", "")).strip()
    if instance_type:
        allowed_instance_types = _INSTANCE_TYPES_BY_LAUNCH_MODE.get(launch_mode)
        if allowed_instance_types is None:
            # This mode has no machine-size knob; drop a stray submitted value.
            instance_type = ""
        elif instance_type not in allowed_instance_types:
            return _json_field_error(f"Unsupported instance type {instance_type!r}.", "instance_type")
        else:
            # A known size for a sized mode: passes through to the create command.
            pass
    # The machine's size in the dimensions that mode takes (CPUs and RAM for
    # DOCKER / LIMA / MODAL, the disk for LIMA and the clouds; a stray dimension
    # for another mode is dropped, like instance_type).
    machine_size = narrow_machine_size_to_launch_mode(
        MachineSizeSelection(
            cpu_count=body.get("cpu_count"), memory_gb=body.get("memory_gb"), disk_gb=body.get("disk_gb")
        ),
        launch_mode,
    )
    # A sandbox lifetime applies to a Modal create only; a stray value for another mode is dropped.
    raw_modal_sandbox_timeout = body.get("modal_sandbox_timeout_seconds")
    modal_sandbox_timeout_seconds = (
        int(raw_modal_sandbox_timeout)
        if launch_mode is LaunchMode.MODAL and raw_modal_sandbox_timeout is not None
        else None
    )
    cloud_account = str(body.get("cloud_account", "")).strip()
    if launch_mode in CONNECTION_ONLY_LAUNCH_MODES and not cloud_account:
        # The remote clouds are reachable only through a connection: without
        # one the create would fail minutes later in the background thread
        # with an opaque provider error.
        return _json_field_error(f"{launch_mode.value} requires a configured cloud account.", "cloud_account")
    matching = None
    if cloud_account:
        # The connection must exist with usable credentials and match the
        # submitted launch mode's backend, else the create would target a
        # nonexistent provider.
        matching = next(
            (a for a in available_cloud_account_options(get_state().connection_store) if a.name == cloud_account),
            None,
        )
        if matching is None:
            return _json_field_error(f"Unknown cloud account {cloud_account!r}.", "cloud_account")
        if matching.backend != launch_mode.value.lower():
            return _json_field_error(
                f"Cloud account {matching.alias!r} is a {matching.backend} account; "
                f"it cannot be used with launch_mode {launch_mode.value}.",
                "cloud_account",
            )
        # The selected account picks the providers on offer: its own connections
        # plus the local profile's, which are device providers like docker and
        # lima; the selected account is then the workspace's association.
        if not is_cloud_account_owned_by(matching, account_id):
            return _json_field_error(
                f"Cloud account {matching.alias!r} belongs to a different account than the one selected.",
                "cloud_account",
            )

    # The workspace name is chosen automatically unless one was submitted (the
    # advanced view's optional "Name" field): a submitted value, else the next
    # free automatic name, made for the create's account owner (computed from
    # the names already in use across every provider). Resolve it eagerly so an
    # invalid name surfaces as a 400 here rather than as a deferred FAILED
    # status on the creating page.
    backend_resolver = get_state().backend_resolver
    session_store: MultiAccountSessionStore | None = get_state().session_store
    owner_info = session_store.get_user_info(account_id) if account_id and session_store is not None else None
    owner_first_name = (
        None if owner_info is None else owner_first_name_for_workspace_names(owner_info.display_name, owner_info.email)
    )
    try:
        # The automatic name avoids names held by known workspaces AND by live
        # in-flight create attempts (across all providers) -- a cold Lima create is
        # invisible to discovery for many minutes, and without the in-flight
        # set two quick back-to-back creates would both pick the same name.
        resolved_name = resolve_create_workspace_name(
            submitted_name=host_name,
            owner_first_name=owner_first_name,
            existing_host_names=existing_workspace_host_names(backend_resolver)
            | agent_creator.live_in_flight_host_names(),
            existing_display_names=existing_workspace_display_names(backend_resolver),
            configured_host_name_base=get_state().configured_host_name_base,
        )
    except InvalidName as exc:
        return _json_field_error(str(exc), "host_name")
    resolved_host_name = resolved_name.host_name

    # Mirror the UI's create-form validation so misconfiguration fails fast here
    # rather than deep in the background create attempt thread.
    is_imbue_cloud = launch_mode is LaunchMode.IMBUE_CLOUD
    if is_imbue_cloud and not account_id:
        # The remote (Imbue Cloud) preset requires an account. With no account at
        # all the compute path is unusable, so carry the sign-up redirect target
        # back to the create page (its no-JS backstop is the same destination).
        # When accounts exist but none is selected, ask the user to pick one.
        has_any_account = bool(session_store.list_accounts()) if session_store is not None else False
        if not has_any_account:
            return _json_response(
                {
                    "error": "Sign in to an Imbue account to run this workspace on Imbue Cloud.",
                    "redirect_url": REMOTE_SIGNIN_REDIRECT_URL,
                },
                status_code=400,
            )
        return _json_field_error(
            "Imbue Cloud needs a signed-in account. Sign in, or choose to run this workspace on this computer instead.",
            "account_id",
        )

    # Resolve the imbue_cloud account email (the session store maps account_id
    # -> email) so the background create attempt can lease a pool host / provision
    # backups against the right account.
    account_email = "" if owner_info is None else owner_info.email
    if (
        account_id
        and not account_email
        and (is_imbue_cloud or submitted_backup_provider is BackupProvider.IMBUE_CLOUD)
    ):
        # The window's account was signed out since the form loaded, so nothing can run or back up under it.
        return _json_field_error(
            "This account isn't signed in any more. Sign in to it again, then try again.", "account_id"
        )

    # Build the same restic setup request the create form builds, under the
    # form's default when the body names no provider. Fail fast on a bad
    # config. No password is involved: repositories are keyed by each
    # workspace's own random password.
    backup_provider = (
        default_backup_provider_for_account(account_email)
        if submitted_backup_provider is None
        else submitted_backup_provider
    )
    backup_request, backup_error = build_backup_request_or_error(
        backup_provider=backup_provider,
        api_key_env=backup_api_key_env,
        account_email=account_email,
    )
    if backup_error is not None:
        return _json_field_error(backup_error, "backup_api_key_env")
    if is_create_awaiting_master_password_answer(
        session_store, get_state().minds_config, account_id, launch_mode, backup_provider
    ):
        return _json_error(
            MASTER_PASSWORD_REQUIRED_FOR_CREATE_MESSAGE, 409, code=CREATE_ERROR_CODE_MASTER_PASSWORD_REQUIRED
        )
    if is_own_storage_refused_by_create(
        account_key_state_for_backups_question(session_store, account_id), launch_mode, backup_provider
    ):
        return _json_field_error(OWN_STORAGE_NEEDS_MASTER_PASSWORD_FOR_CREATE_MESSAGE, "backup_provider")
    # What the new workspace is handed when it is created: its account's settings, this computer's timezone,
    # and where its backups go. Built here, where the account and its settings are at hand, so a backup
    # choice that cannot be handed over is refused on the form and not minutes into the create.
    try:
        initial_data = build_initial_data_for_create(
            get_state(), account_id, backup_request, datetime.now(timezone.utc)
        )
    except BackupProvisioningError as exc:
        return _json_field_error(str(exc), "backup_api_key_env")

    # For imbue_cloud compute the lease needs the resolved template version
    # (with no branch given: the app's pinned release tag for the default
    # template, else the repo's newest release tag), matching the form path.
    branch_or_tag = branch
    if launch_mode is LaunchMode.IMBUE_CLOUD and not branch_or_tag:
        branch_or_tag = resolve_template_version(git_url, branch, parent_cg=agent_creator.root_concurrency_group)

    # Resolve the effective region (honoring a valid submitted value, else the
    # provider default) and build the create's hooks: the one that associates
    # the account once the workspace has confirmed its initial data, and the
    # one that brings up web access and persists the chosen region once the
    # create is done.
    minds_config = get_state().minds_config
    if matching is not None and matching.is_region_pinned:
        # A pinned backend's placement (region, or GCE zone) is fixed per
        # connection -- AWS/GCP discovery clients are region/zone-bound and
        # Azure's scaffolding is region-locked, so honoring a different
        # submitted value would orphan the connection's existing workspaces.
        # The pin always rules; the form shows it as a static note. A different
        # placement = another connection. Modal places per create like
        # imbue_cloud and vultr, so its region comes from the form.
        resolved_region = ResolvedRegion(region=matching.region, choice_to_remember="")
    else:
        resolved_region = resolve_effective_region(
            launch_mode, submitted_region, minds_config, get_state().geo_location_cache
        )
    region = resolved_region.region
    on_created = build_create_on_created_callback(
        account_id,
        minds_config,
        launch_mode,
        resolved_region.choice_to_remember,
        display_name=resolved_name.display_name,
        color=color,
        is_web_access_enabled=is_web_access_enabled,
        is_account_owned_connection=matching is not None and matching.owner_user_id != LOCAL_PROFILE_USER_ID,
        connection_instance_name=matching.name if matching is not None else None,
    )

    try:
        create_attempt_id = agent_creator.start_create_attempt(
            git_url,
            host_name=resolved_host_name,
            # The arbitrary name the user typed, or the automatic one, is the display
            # name; its slug resolved above is the host name.
            display_name=resolved_name.display_name,
            branch=branch,
            launch_mode=launch_mode,
            account_email=account_email,
            branch_or_tag=branch_or_tag,
            region=region,
            cloud_account=cloud_account,
            instance_type=instance_type,
            machine_size=machine_size,
            modal_sandbox_timeout_seconds=modal_sandbox_timeout_seconds,
            on_created=on_created,
            backup_request=backup_request,
            color=color,
            docker_runtime=docker_runtime,
            original_minds_version=(branch_or_tag or branch or FALLBACK_BRANCH),
            account_id=account_id,
            is_machine_on_doorway=is_machine_on_doorway,
            initial_data=initial_data,
            write_record=on_created.write_record,
            app_source=app_source,
        )
    except WorkspaceNameInUseError as exc:
        # A live in-flight create attempt already holds this name on the same
        # provider instance. 409 (not 400): the request is well-formed, the
        # name is just contended right now.
        return _json_field_error(str(exc), "host_name", status_code=409)
    # Starting a create is the point past which the first-run start flow stops
    # being useful, whichever surface submitted it.
    if minds_config is not None:
        minds_config.set_is_onboarding_complete(True)
    return OperationHandleResponse(operation_id=str(create_attempt_id), kind="create"), 202


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(OperationHandleResponse, status_code=202))
def _handle_destroy_workspace(agent_id: str) -> tuple[OperationHandleResponse, int] | Response:
    """Destroy a workspace's host; return an operation handle to poll.

    The workspace's backups and ``restic.env`` are retained, so its backups
    stay listable/exportable after destruction.
    """
    parsed_id = AgentId(agent_id)
    paths: InstallationPaths | None = get_state().api_v1_paths
    if paths is None:
        return _json_error("Workspace management not configured", 501, code="WORKSPACE_MANAGEMENT_UNCONFIGURED")
    backend_resolver = get_state().backend_resolver
    info = backend_resolver.get_agent_display_info(parsed_id)
    if info is None:
        return _json_error(f"Unknown workspace {agent_id}", 404, code="WORKSPACE_UNKNOWN")
    try:
        host_id = HostId(info.host_id)
    except ValueError:
        return _json_error(
            f"Cannot resolve a host to destroy for {agent_id}", 409, code="WORKSPACE_MACHINE_UNRESOLVED"
        )

    refusal = _refusal_to_destroy_a_record_too_new(parsed_id)
    if refusal is not None:
        return refusal

    _start_destroy_of_workspace(parsed_id, host_id, info.provider_name, paths)
    _forget_failed_create_attempts_of(parsed_id, paths)
    return OperationHandleResponse(operation_id=str(parsed_id), kind="destroy"), 202


def _refusal_to_destroy_a_record_too_new(agent_id: AgentId) -> Response | None:
    """The refusal of a destroy of a workspace whose record a newer app version wrote, or None.

    Such a record is read-only here: destroying the workspace would require tombstoning semantics
    this version cannot interpret, so the destroy is refused with the remedy before the host is touched.
    """
    session_store = get_state().session_store
    if session_store is None or session_store.record_store is None:
        return None
    found = session_store.record_store.find_active_record(str(agent_id))
    if found is None or not is_record_too_new(found[1]):
        return None
    return _json_error(RECORD_TOO_NEW_MESSAGE, 409, code="RECORD_TOO_NEW")


def _start_destroy_of_workspace(
    agent_id: AgentId, host_id: HostId, provider_name: str | None, paths: InstallationPaths
) -> None:
    """Start the detached destroy of a workspace's host, which the home page follows to its end.

    The workspace's record is marked destroyed once the host is confirmed gone
    (``_finalize_destroyed_workspace``), not here.
    """
    # A destroy makes the machine unreachable on purpose, exactly as a stop
    # does: its interface dies within seconds and the probe loop reads that as a
    # wedge, so without the mark the unattended dispatch runs ``mngr start``
    # against a host that is being torn down. Marked as in flight, since the
    # interface answers for the first seconds of a teardown and a 200 taken
    # there must not clear it. Nothing reconciles it afterwards -- the destroy
    # is still running when this returns -- which is the intent: a destroyed
    # machine never answers again, and one whose destroy failed is the user's to
    # deal with rather than something to cold-boot.
    tracker = get_state().system_interface_health_tracker
    if tracker is not None:
        tracker.suppress_unattended_recovery(agent_id, is_stop_in_flight=True)
    destroying.start_destroy(
        agent_id,
        paths,
        host_id,
        provider_name=provider_name,
        mngr_binary=get_state().mngr_binary,
    )


def _forget_failed_create_attempts_of(agent_id: AgentId, paths: InstallationPaths) -> None:
    """Drop the record of a create that failed after it made this workspace.

    Left behind, the record would outlast the workspace it names, and its
    creating page would still offer to keep or remove that workspace.
    """
    agent_creator: AgentCreator | None = get_state().agent_creator
    if agent_creator is None or agent_creator.pending_create_attempt_store is None:
        return
    for record in agent_creator.pending_create_attempt_store.list_records():
        if record.state is PendingCreateAttemptState.FAILED and record.agent_id == str(agent_id):
            _cleanup_discarded_create_attempt(record.create_attempt_id, paths)


# mngr's stderr is appended to a failure message as context. Discovery can warn
# about every host it could not reach, so cap it; the whole of it is logged
# unconditionally either way. Matches the truncation the rename/update routes
# above already apply to mngr stderr.
_MNGR_CONTEXT_CHAR_LIMIT: Final[int] = 2000


def _describe_mngr_exec_failure(stdout: str, stderr: str) -> str:
    """Explain why an ``mngr exec`` run failed, leading with its structured report.

    ``mngr exec --format json`` puts the per-agent failure in the ``failed_agents``
    array on *stdout*, leaving stderr to carry only provider-level discovery
    warnings -- which are routinely about hosts other than the one asked for. So
    reporting stderr alone hands the caller a reason that is both wrong and
    alarming ("outer SSH unreachable for host <unrelated id>") while omitting the
    actual one.

    Those warnings are still real diagnostics, and the caller is an agent on
    another host that cannot read this one's logs, so they are kept as trailing
    context rather than dropped -- the verdict just goes first. Reports stderr
    alone when the envelope is missing or unparseable, which covers a run that
    died before producing one.
    """
    try:
        failures = json.loads(stdout)["failed_agents"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        # Worth surfacing: we asked for --format json, so anything else means
        # the run died before reporting or the envelope shape has drifted, and
        # the reason handed to the caller is stderr's warnings rather than the
        # per-agent verdict.
        logger.warning("Could not read mngr exec's JSON failure report ({}); reporting stderr alone", e)
        return stderr.strip()
    if not isinstance(failures, list):
        logger.warning("mngr exec's JSON failure report had a non-list 'failed_agents'; reporting stderr alone")
        return stderr.strip()
    reasons = [
        f"{failure.get('agent') or 'agent'}: {failure['error']}"
        for failure in failures
        if isinstance(failure, dict) and failure.get("error")
    ]
    if not reasons:
        return stderr.strip()
    return _with_mngr_context("; ".join(reasons), stderr)


def _with_mngr_context(reason: str, stderr: str) -> str:
    """Append mngr's stderr to a failure reason, labelled and capped."""
    context = stderr.strip()
    if not context:
        return reason
    if len(context) > _MNGR_CONTEXT_CHAR_LIMIT:
        context = f"{context[:_MNGR_CONTEXT_CHAR_LIMIT]}... (truncated; see the desktop client log for the rest)"
    return f"{reason}\nmngr also reported:\n{context}"


def _run_mngr_blocking(argv: list[str], parent_cg: ConcurrencyGroup) -> tuple[int, str, str]:
    """Run an ``mngr`` command to completion; return ``(returncode, stdout, stderr)``."""
    cg = parent_cg.make_concurrency_group(name="workspace-lifecycle")
    with cg:
        finished = cg.run_process_to_completion(
            argv, timeout=_MNGR_BLOCKING_COMMAND_TIMEOUT_SECONDS, is_checked_after=False
        )
    returncode = finished.returncode if finished.returncode is not None else 1
    return returncode, finished.stdout, finished.stderr


def _perform_workspace_lifecycle(agent_id: str, action: str) -> WorkspaceLifecycleResponse | Response:
    """Shared start/stop implementation; the two routes are thin named wrappers (so each is documented)."""
    parsed_id = AgentId(agent_id)
    parent_cg = get_state().root_concurrency_group
    if parent_cg is None:
        return _json_error("Workspace lifecycle not configured", 501)
    backend_resolver = get_state().backend_resolver
    if parsed_id not in backend_resolver.list_known_workspace_ids():
        return _json_error(f"Unknown workspace {agent_id}", 404)

    # Shared with the browser landing controls: resolves the workspace to its
    # system-services agent, runs mngr stop --stop-host / start, and sets the
    # optimistic host-state override on success.
    host_action = MindHostAction.START if action == "start" else MindHostAction.STOP
    outcome = perform_mind_host_action(
        parsed_id,
        host_action,
        backend_resolver,
        get_state().mngr_binary,
        get_state().mngr_host_dir,
        parent_cg,
        ui_publisher=get_state().ui_publisher,
        health_tracker=get_state().system_interface_health_tracker,
    )
    if not outcome.is_successful:
        reason = f": {outcome.failure_reason}" if outcome.failure_reason else ""
        body: dict[str, object] = {"error": f"Could not {action} the workspace host{reason}"}
        if outcome.provider_reason is not None:
            body["provider_reason"] = outcome.provider_reason
        return _json_response(body, status_code=502)

    info = backend_resolver.get_agent_display_info(parsed_id)
    host_state = None
    if info is not None:
        try:
            host_state = backend_resolver.get_host_state(HostId(info.host_id))
        except ValueError:
            host_state = None
    return WorkspaceLifecycleResponse(
        agent_id=str(parsed_id),
        action=action,
        host_state=str(host_state) if host_state is not None else None,
    )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(WorkspaceLifecycleResponse))
def _handle_workspace_start(agent_id: str) -> WorkspaceLifecycleResponse | Response:
    """Start a workspace's host, blocking until the transition resolves."""
    return _perform_workspace_lifecycle(agent_id, "start")


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(WorkspaceLifecycleResponse))
def _handle_workspace_stop(agent_id: str) -> WorkspaceLifecycleResponse | Response:
    """Stop a workspace's host, blocking until the transition resolves."""
    return _perform_workspace_lifecycle(agent_id, "stop")


def _apply_workspace_display_label(
    agent_id: AgentId, display_name: str, host_name_slug: str | None, parent_cg: ConcurrencyGroup
) -> Response:
    """Write the workspace's human-readable display label, returning the API response.

    ``host_name_slug`` is the workspace's new normalized host name when the rename
    also renamed the host (a slug change), or None for a display-only rename.
    """
    returncode, _stdout, stderr = _run_mngr_blocking(
        [
            get_state().mngr_binary,
            "label",
            build_agent_address(agent_id, get_state().backend_resolver),
            "--label",
            f"{WORKSPACE_DISPLAY_NAME_LABEL}={display_name}",
        ],
        parent_cg,
    )
    if returncode != 0:
        return _json_error(f"Failed to update workspace name: {stderr.strip()[:200]}", 502)
    # The record is the truth for the name, and the label just written follows it.
    session_store = get_state().session_store
    if session_store is not None:
        try:
            session_store.set_display_name_in_record(str(agent_id), display_name)
        except WorkspaceRecordTooNewError as exc:
            return _json_error(str(exc), 409, code="RECORD_TOO_NEW")
    # Optimistically reflect the just-persisted name in the discovery-fed resolver
    # cache so an immediate settings reload renders the new name instead of the stale
    # one; discovery re-reads the label on its next snapshot and reconciles (or
    # expires) the override.
    get_state().backend_resolver.set_workspace_name_override(agent_id, display_name, host_name_slug)
    return _json_response({"agent_id": str(agent_id), "name": display_name})


@require_api_or_cookie_auth
def _handle_workspace_rename(agent_id: str) -> Response:
    """Rename a workspace (``POST .../workspaces/<agent_id>/rename``).

    Updates the workspace's normalized host name (the slug) and its
    human-readable display label together so the two never drift. When the new
    name normalizes to the same slug as the current host name, only the display
    label is rewritten -- no host rename, so it works on every provider and
    while offline. ``agent_id`` is the workspace's ``system-services`` agent id.

    The display name is written to the workspace's record as well, which is
    the truth for it when the workspace has one: every other client shows the
    record's name, and this device's labels follow it. A record a newer app
    wrote cannot be written, so the rename is refused for it.
    """
    parsed_id = AgentId(agent_id)
    state = get_state()
    backend_resolver = state.backend_resolver
    if parsed_id not in backend_resolver.list_known_workspace_ids():
        return _json_error(f"Unknown workspace {agent_id}", 404)
    # The name is a host name and a label, both of which ``mngr`` writes inside the workspace's machine.
    if is_workspace_too_new(state.workspace_routes_client, parsed_id):
        return make_newer_workspace_response()
    if state.session_store is not None and state.session_store.is_record_written_by_a_newer_app(str(parsed_id)):
        return _json_error(RECORD_TOO_NEW_MESSAGE, 409, code="RECORD_TOO_NEW")
    parent_cg = state.root_concurrency_group
    if parent_cg is None:
        return _json_error("Workspace rename is unavailable in this configuration", 503)

    raw_name = str((request.get_json(silent=True) or {}).get("name", "")).strip()
    if not raw_name:
        return _json_field_error("A workspace name is required.", "name")
    try:
        new_slug = normalize_host_name_slug(raw_name)
    except InvalidName as exc:
        return _json_field_error(str(exc), "name")

    current_host_name = backend_resolver.get_host_name(parsed_id)

    # Display-only rename: the slug is unchanged, so just rewrite the label
    # (no host rename needed -- works on every provider, online or offline).
    if current_host_name is not None and new_slug.casefold() == current_host_name.casefold():
        return _apply_workspace_display_label(parsed_id, raw_name, None, parent_cg)

    # Reject a slug that collides with another active workspace on the same provider.
    info = backend_resolver.get_agent_display_info(parsed_id)
    if info is not None and info.provider_name is not None:
        taken = taken_host_names_on_provider(backend_resolver, info.provider_name)
        if current_host_name is not None:
            taken.discard(current_host_name.casefold())
        if new_slug.casefold() in taken:
            return _json_error(f"A workspace named '{new_slug}' already exists. Pick a different name.", 409)

    # Rename the host first, then update the display label. The operation is
    # idempotently re-runnable: re-running completes an interrupted rename.
    returncode, _stdout, stderr = _run_mngr_blocking(
        [state.mngr_binary, "rename", "--host", str(parsed_id), str(new_slug)], parent_cg
    )
    if returncode != 0:
        return _json_error(f"Failed to rename workspace host: {stderr.strip()[:200]}", 502)
    return _apply_workspace_display_label(parsed_id, raw_name, str(new_slug), parent_cg)


# Workspace recovery routes


@require_api_or_cookie_auth
@API_SPEC.validate(json=RestartWorkspaceRequest, resp=json_response_model(OperationHandleResponse, status_code=202))
def _handle_workspace_restart(agent_id: str) -> tuple[OperationHandleResponse, int] | Response:
    """Dispatch a workspace host recovery; return an operation handle to poll.

    Body: ``{"scope": "host", "start_only"?: bool}``. By default this restarts
    the host -- ``mngr stop --stop-host`` and then ``mngr start`` -- which is
    what the recovery card's "Restart workspace" click asks for. ``start_only``
    runs the idempotent ``mngr start`` alone, for callers dispatching with no
    knowledge of the host's state; it never bounces a live container. The former
    ``services`` scope (an in-place system-services restart) was removed and is
    rejected with a 400. Returns ``202`` with ``{operation_id, kind: "restart"}``
    (the op id is the workspace agent id), followed via
    ``/api/v1/workspaces/operations/restart/<id>`` (+``/logs``) exactly like
    create / destroy. A recovery already in flight is deduped: the same handle is
    returned without stacking a second worker. A RUNNING operation of another
    kind (a backup update/configure) is a 409: workspace operations are
    serialized, and a recovery must not act on the host under an in-flight backup
    mutation.

    The route, the handle's ``kind`` and the ``start_only`` field keep saying
    "restart" because agents inside workspaces call them; only the internals were
    renamed to distinguish the two actions.
    """
    parsed_id = AgentId(agent_id)
    # The spectree model enforces ``scope`` is a required string; its value
    # ('host') is a value-semantic check kept here.
    body = request.get_json(silent=True, force=True) or {}
    scope = body.get("scope")
    if scope != "host":
        return _json_error("'scope' must be 'host'", 400)

    state = get_state()
    backend_resolver = state.backend_resolver
    if parsed_id not in backend_resolver.list_known_workspace_ids():
        return _json_error(f"Unknown workspace {agent_id}", 404)
    tracker: SystemInterfaceHealthTracker | None = state.system_interface_health_tracker
    parent_cg = state.root_concurrency_group
    if tracker is None or parent_cg is None:
        return _json_error("Workspace recovery is unavailable in this configuration", 503)

    handle = OperationHandleResponse(operation_id=str(parsed_id), kind="restart")
    # A ``start_only`` caller can race the workspace's own self-recovery, and
    # needs no guard: ``mngr start`` checks ground truth at commit time, targets
    # only STOPPED agents, and degrades to a no-op against a live or
    # self-recovered workspace. Do not add a veto keyed on tracker health -- the
    # tracker reports default-HEALTHY for never-probed workspaces (a host
    # offline since before this process started), so it would silently drop the
    # cold-boot those workspaces need.
    # A manual restart keeps the stop step, since it may target a running but
    # wedged container that only a bounce fixes.
    kind = HostRecoveryKind.START if bool(body.get("start_only", False)) else HostRecoveryKind.RESTART

    refusal = _dispatch_host_recovery_or_refusal(parsed_id, kind, tracker, parent_cg, state)
    if refusal is not None:
        return refusal
    return handle, 202


def _dispatch_host_recovery_or_refusal(
    parsed_id: AgentId,
    kind: HostRecoveryKind,
    tracker: SystemInterfaceHealthTracker,
    parent_cg: ConcurrencyGroup,
    state: DesktopClientState,
) -> Response | None:
    """Dispatch a host recovery for the workspace: None once it is under way, else the response refusing it.

    A recovery already in flight is deduped onto the same handle rather than
    stacking a second worker, so it reads as accepted too.
    """
    registry = state.workspace_operation_registry
    outcome = dispatch_host_recovery(
        workspace_agent_id=parsed_id,
        tracker=tracker,
        backend_resolver=state.backend_resolver,
        registry=registry,
        concurrency_group=parent_cg,
        mngr_binary=state.mngr_binary,
        mngr_host_dir=state.mngr_host_dir,
        mngr_forward_port=state.mngr_forward_port or 0,
        mngr_forward_preauth_cookie=state.mngr_forward_preauth_cookie,
        kind=kind,
        trigger=HostRecoveryTrigger.API,
        connectivity_detector=state.connectivity_detector,
    )
    match outcome:
        # A refused dispatch leaves the record untouched, so it still names the
        # operation that blocked this one.
        case RecoveryDispatchOutcome.OPERATION_CONFLICT:
            return _operation_conflict_error(registry.get(parsed_id))
        # The outcome cannot carry the cause, but the dispatch recorded it on
        # the operation record before failing it -- and no worker ever ran, so
        # there are no logs to look at either.
        case RecoveryDispatchOutcome.SPAWN_FAILED:
            failed_operation = registry.get(parsed_id)
            reason = None if failed_operation is None else failed_operation.error
            return _json_error(reason if reason is not None else "Could not start the recovery worker", 503)
        case RecoveryDispatchOutcome.DISPATCHED | RecoveryDispatchOutcome.ALREADY_RUNNING:
            return None
        case _ as unreachable:
            assert_never(unreachable)


# The ``reason`` a resize refusal carries when the settings page has a sentence of its own for it.
_RESIZE_REFUSAL_OPERATION_IN_PROGRESS: Final[str] = "OPERATION_IN_PROGRESS"
_RESIZE_REFUSAL_SIZE_REFUSED: Final[str] = "SIZE_REFUSED"
_RESIZE_REFUSAL_PLAN_LIMIT: Final[str] = "PLAN_LIMIT"
_RESIZE_REFUSAL_NOT_LINKED: Final[str] = "NOT_LINKED"


def _resize_operation_conflict_response(existing: WorkspaceOperationRecord) -> Response:
    """409 for a resize that lost to an already-running operation on the same workspace."""
    return _json_response(
        {"error": _operation_conflict_message(existing), "reason": _RESIZE_REFUSAL_OPERATION_IN_PROGRESS},
        status_code=409,
    )


# How long the provider's resize command gets: it rewrites a record and, for a
# docker host, applies it with ``docker update``; neither reaches the network.
_MACHINE_RESIZE_TIMEOUT_SECONDS: Final[float] = 60.0


@require_api_or_cookie_auth
@API_SPEC.validate(json=MachineSizeChangeRequest, resp=json_response_model(MachineSizeChangeResponse))
def _handle_workspace_machine_size_change(agent_id: str) -> MachineSizeChangeResponse | Response:
    """Change the size of a workspace's machine: a local one restarts to apply it, an Imbue Cloud one is only recorded.

    Body: ``{cpu_count?, memory_gb?, disk_gb?}``, each a whole number; a
    dimension left out keeps its current value. Only the providers whose
    substrate can change size after creation take this -- local docker
    (CPUs, memory), lima (CPUs, memory, and the data disk, which only
    grows), and Imbue Cloud (memory and the grow-only data disk); every
    other machine is refused with a 409. A local provider's own resize
    command (``mngr docker resize`` / ``mngr lima resize``) records and
    applies the size, and a running machine is then restarted through the
    same host recovery the restart route dispatches (``operation_id`` in
    the answer, to poll like a restart); a stopped machine is left stopped,
    its recorded size applying on its next start. An Imbue Cloud machine's
    size is only recorded on the connector (``mngr imbue_cloud machines
    resize``), never followed by a restart: the restart that applies it
    stops the machine and backs up its disks first, so the user chooses
    when to take it (the restart route). Refused with a 409 while another
    operation runs on the workspace, with a 502 carrying mngr's own words
    when the provider refuses the size, and with a 409 quoting the quota
    when an Imbue Cloud account cannot hold the size right now.
    """
    parsed_id = AgentId(agent_id)
    state = get_state()
    backend_resolver = state.backend_resolver
    if parsed_id not in backend_resolver.list_known_workspace_ids():
        return _json_error(f"Unknown workspace {agent_id}", 404)
    info = backend_resolver.get_agent_display_info(parsed_id)
    provider_name = info.provider_name if info is not None else None
    if info is None or provider_name is None:
        return _json_error("This workspace's machine cannot be resized after it was created.", 409)
    is_imbue_cloud_machine = provider_name.startswith(IMBUE_CLOUD_PROVIDER_NAME_PREFIX)
    if not is_imbue_cloud_machine and not is_machine_resizable_provider(provider_name):
        return _json_error("This workspace's machine cannot be resized after it was created.", 409)
    try:
        host_id = HostId(info.host_id)
    except ValueError:
        return _json_error(f"Cannot resolve a host to resize for {agent_id}", 409)

    body = request.get_json(silent=True, force=True) or {}
    if is_imbue_cloud_machine:
        return _record_imbue_cloud_machine_size(parsed_id, host_id, body, state)
    is_disk_resizable = is_machine_disk_resizable_provider(provider_name)
    selection = MachineSizeSelection(
        cpu_count=body.get("cpu_count"),
        memory_gb=body.get("memory_gb"),
        disk_gb=body.get("disk_gb") if is_disk_resizable else None,
    )
    if selection.is_empty:
        accepted = "cpu_count, memory_gb, or disk_gb" if is_disk_resizable else "cpu_count or memory_gb"
        return _json_error(f"Nothing to resize: pass {accepted}.", 400)

    # Refuse up front rather than resizing under a running operation: the
    # restart below claims the slot itself, but the resize command runs first.
    registry = state.workspace_operation_registry
    existing_operation = registry.get(parsed_id)
    if existing_operation is not None and existing_operation.status == WorkspaceOperationStatus.RUNNING:
        return _resize_operation_conflict_response(existing_operation)

    refusal = _resize_machine_through_provider_or_refusal(agent_id, provider_name, host_id, selection, state)
    if refusal is not None:
        return refusal

    # A stopped machine picks the size up on its next start; a running one is
    # bounced now so what it reports about itself matches the record.
    if backend_resolver.get_host_state(host_id) is not HostState.RUNNING:
        return MachineSizeChangeResponse(is_restart_dispatched=False, operation_id=None)
    tracker = state.system_interface_health_tracker
    parent_cg = state.root_concurrency_group
    if tracker is None or parent_cg is None:
        return _json_error(
            "The new size is recorded, but workspace restarts are unavailable in this configuration", 503
        )
    refusal = _dispatch_host_recovery_or_refusal(parsed_id, HostRecoveryKind.RESTART, tracker, parent_cg, state)
    if refusal is not None:
        return refusal
    return MachineSizeChangeResponse(is_restart_dispatched=True, operation_id=str(parsed_id))


def _record_imbue_cloud_machine_size(
    parsed_id: AgentId, host_id: HostId, body: Mapping[str, Any], state: DesktopClientState
) -> MachineSizeChangeResponse | Response:
    """Record ``body``'s RAM and disk on the connector for the leased machine at ``host_id``; never restarts it.

    One unit of the connector's size is one GB of RAM. The connector holds the
    size to its allowed set, the disk to growing only, and both to the
    account's quotas, and nothing here checks any of them first: its refusal
    is quoted back (a quota refusal as a 409, since the size is fine but the
    account cannot hold it right now).
    """
    selection = MachineSizeSelection(memory_gb=body.get("memory_gb"), disk_gb=body.get("disk_gb"))
    if selection.is_empty:
        return _json_error("Nothing to resize: pass memory_gb or disk_gb.", 400)
    session_store = state.session_store
    account = session_store.get_account_for_workspace(str(parsed_id)) if session_store is not None else None
    imbue_cloud_cli: ImbueCloudCli | None = state.imbue_cloud_cli
    if account is None or imbue_cloud_cli is None:
        return _json_response(
            {
                "error": "This workspace is not linked to a signed-in Imbue Cloud account.",
                "reason": _RESIZE_REFUSAL_NOT_LINKED,
            },
            status_code=409,
        )
    registry = state.workspace_operation_registry
    existing_operation = registry.get(parsed_id)
    if existing_operation is not None and existing_operation.status == WorkspaceOperationStatus.RUNNING:
        return _resize_operation_conflict_response(existing_operation)
    try:
        recorded = imbue_cloud_cli.resize_machine(
            str(account.email),
            str(host_id),
            target_memory_units=selection.memory_gb,
            target_disk_gb=selection.disk_gb,
        )
    except ImbueCloudQuotaExceededCliError as exc:
        logger.info("Resizing the machine of {} was refused by the account's quota: {}", parsed_id, exc)
        return _json_response(
            {
                "error": "Your plan cannot hold this size right now.",
                "reason": _RESIZE_REFUSAL_PLAN_LIMIT,
                "detail": _imbue_cloud_refusal_text(exc),
            },
            status_code=409,
        )
    except ImbueCloudCliError as exc:
        logger.warning("Resizing the machine of {} failed: {}", parsed_id, exc)
        return _json_response(
            {
                "error": "This machine couldn't be resized to that size.",
                "reason": _RESIZE_REFUSAL_SIZE_REFUSED,
                "detail": _imbue_cloud_refusal_text(exc),
            },
            status_code=502,
        )
    logger.info(
        "Recorded a new machine size for {} on Imbue Cloud (units target={}, disk target={})",
        parsed_id,
        recorded.target_memory_units,
        recorded.target_disk_gb,
    )
    return MachineSizeChangeResponse(is_restart_dispatched=False, operation_id=None)


@pure
def _imbue_cloud_refusal_text(exc: ImbueCloudCliError) -> str:
    """The sentence a wrapped ``machines resize`` failure carries (the connector's own for a size it refuses),
    without the prefix the wrapper adds."""
    message = str(exc)
    for prefix in (f"{MACHINES_RESIZE_COMMAND_REPR} failed: ", f"{MACHINES_RESIZE_COMMAND_REPR}: "):
        if message.startswith(prefix):
            return message.removeprefix(prefix)
    return message


def _resize_machine_through_provider_or_refusal(
    agent_id: str,
    provider_name: str,
    host_id: HostId,
    selection: MachineSizeSelection,
    state: DesktopClientState,
) -> Response | None:
    """Record ``selection`` through the provider's own resize command: None once recorded, else the 502 refusing it."""
    mngr_caller = state.mngr_caller or get_default_mngr_caller()
    result = mngr_caller.call(
        machine_size_resize_args(provider_name, str(host_id), selection), timeout=_MACHINE_RESIZE_TIMEOUT_SECONDS
    )
    if result.is_timed_out:
        return _json_error("The machine's provider did not apply the new size in time.", 502)
    if result.returncode != 0:
        if not result.is_mngr_output:
            # The stderr is MngrCaller's account of a call that returned nothing, not the provider's verdict.
            logger.error("Resizing the machine of {} returned no result: {}", agent_id, result.stderr.strip())
            return _json_error("mngr returned no result for the resize, so the new size was not recorded.", 502)
        verdict = mngr_failure_verdict(result.stderr) or f"mngr exited with code {result.returncode}"
        logger.warning("Resizing the machine of {} failed (rc={}): {}", agent_id, result.returncode, verdict)
        return _json_response(
            {
                "error": "This machine couldn't be resized to that size.",
                "reason": _RESIZE_REFUSAL_SIZE_REFUSED,
                "detail": verdict,
            },
            status_code=502,
        )
    logger.info("Recorded a new machine size for {} on {}: {}", agent_id, provider_name, selection.model_dump())
    return None


# Operation polling is segmented by type -- ``/operations/<type>/<id>`` -- so the
# id no longer has to be disambiguated by prefix, and a destroy and a restart of
# the same workspace (both keyed by the agent id) can't shadow each other. The
# caller always knows the type (the creating / destroying / recovery flows each
# poll their own), so each type has its own handler + precise response model.


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(CreateOperationStatusResponse))
def _handle_create_operation_status(operation_id: str) -> CreateOperationStatusResponse | Response:
    """Report the status of a create operation (the id is a ``create-attempt-...`` id)."""
    agent_creator: AgentCreator | None = get_state().agent_creator
    info = agent_creator.get_create_attempt_info(CreateAttemptId(operation_id)) if agent_creator is not None else None
    if info is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    return CreateOperationStatusResponse(
        operation_id=operation_id,
        kind="create",
        status=str(info.status),
        # Human-readable stage caption for the creating page (e.g. "Cloning
        # repository...", "Failed: ..."), mode-aware.
        status_text=status_text_for(str(info.status), error=info.error, launch_mode=info.launch_mode),
        is_done=info.status == AgentCreateAttemptStatus.DONE,
        agent_id=str(info.agent_id) if info.agent_id is not None else None,
        # The absolute ``/goto/<agent>/`` URL the creating page navigates to once
        # the workspace is ready. Built by the creator (it knows the ``mngr
        # forward`` port) and populated atomically with DONE, so the page
        # redirects without reconstructing it client-side.
        redirect_url=info.redirect_url,
        error=info.error,
        # Machine-readable failure classification (e.g. GITHUB_AUTH_REQUIRED for a
        # private/nonexistent GitHub repo); the creating page words the failure
        # for kinds it knows about.
        error_kind=str(info.error_kind) if info.error_kind is not None else None,
        quota_refusal=info.quota_refusal,
        provider_remediation=info.provider_remediation,
        progress=info.progress,
        app_install=(
            AppInstallStatus(
                result=str(info.app_install.result),
                message=app_install_message(info.app_install),
                detail=info.app_install.detail,
            )
            if info.app_install is not None
            else None
        ),
    )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(DestroyOperationStatusResponse))
def _handle_destroy_operation_status(operation_id: str) -> DestroyOperationStatusResponse | Response:
    """Report the status of a destroy operation (the id is the workspace agent id)."""
    parsed_id = AgentId(operation_id)
    paths: InstallationPaths | None = get_state().api_v1_paths
    if paths is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    backend_resolver = get_state().backend_resolver
    # A destroy is only DONE once the workspace's *host* is gone (not merely the
    # workspace agent): a destroy that tore down only the agent while the host's
    # ``system-services`` kept it alive must never read as a false DONE.
    # ``destroying.is_host_still_active`` answers that: the host counts as still
    # up on active-set membership, a known non-DESTROYED state, or -- when its
    # state is unknown -- the lack of positive absence evidence from its owning
    # provider (see its docstring and :func:`destroying.read_destroying`).
    record = destroying.read_destroying(
        parsed_id, paths, destroying.is_host_still_active(backend_resolver, paths, parsed_id)
    )
    if record is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    return DestroyOperationStatusResponse(
        operation_id=operation_id,
        kind="destroy",
        status=str(record.status),
        is_done=record.status == destroying.DestroyingStatus.DONE,
        agent_id=operation_id,
    )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(RestartOperationStatusResponse))
def _handle_restart_operation_status(operation_id: str) -> RestartOperationStatusResponse | Response:
    """Report the status of a host-recovery operation (the id is the workspace agent id)."""
    parsed_id = AgentId(operation_id)
    recovery_record = get_state().workspace_operation_registry.get(parsed_id)
    # Operation polling is type-segmented: a backup update/configure record for
    # the same workspace must not read as a restart through this endpoint (the
    # backup status handler filters in the same way for the other direction).
    if recovery_record is None or recovery_record.kind != WorkspaceOperationKind.RECOVERY:
        return _json_error(f"Unknown operation {operation_id}", 404)
    return RestartOperationStatusResponse(
        operation_id=operation_id,
        kind="restart",
        status=str(recovery_record.status),
        is_done=recovery_record.status == WorkspaceOperationStatus.DONE,
        error=recovery_record.error,
        warning=recovery_record.warning,
    )


# Backup service verification + management routes


# Plain-language names for the running operation in conflict (409) messages.
_OPERATION_CONFLICT_PHRASES: Final[dict[WorkspaceOperationKind, str]] = {
    WorkspaceOperationKind.RECOVERY: "A workspace recovery",
    WorkspaceOperationKind.BACKUP_UPDATE: "A backup software update",
    WorkspaceOperationKind.BACKUP_CONFIGURE: "A backup settings change",
    WorkspaceOperationKind.BACKUP_RESTORE: "A restore",
}


def _operation_conflict_message(existing: WorkspaceOperationRecord | None) -> str:
    """What a dispatch that lost to an already-running operation on the same workspace tells the user."""
    phrase = (
        _OPERATION_CONFLICT_PHRASES.get(existing.kind, "Another operation")
        if existing is not None
        else "Another operation"
    )
    return (
        f"{phrase} is already in progress for this workspace. Wait for it to finish before starting another operation."
    )


def _operation_conflict_error(existing: WorkspaceOperationRecord | None) -> Response:
    """409 for a dispatch that lost to an already-running operation on the same workspace."""
    # ``operation_kind`` lets the desktop word the conflict itself; other
    # callers read ``error`` and ignore the extra key.
    return _json_response(
        {
            "error": _operation_conflict_message(existing),
            "operation_kind": existing.kind.value if existing is not None else None,
        },
        status_code=409,
    )


# The code a configure refusal carries when the chosen destination is the problem.
_BACKUP_CHOICE_INVALID_CODE: Final[str] = "BACKUP_CHOICE_INVALID"


def _backup_configure_refusal_code(backup_provider: BackupProvider, api_key_env: str, account_email: str) -> str:
    """The code for a configure whose inputs ``build_backup_request_or_error`` refused, naming which input it was."""
    if backup_provider is BackupProvider.API_KEY and env_text_defines_restic_password(api_key_env):
        return "RESTIC_PASSWORD_SET"
    if backup_provider is BackupProvider.IMBUE_CLOUD and not account_email:
        return "BACKUP_ACCOUNT_MISSING"
    return _BACKUP_CHOICE_INVALID_CODE


def _resolve_backup_route_context(agent_id: str) -> "tuple[AgentId, InstallationPaths, ConcurrencyGroup] | Response":
    """Shared 404/503/409 gating for the backup-service mutation routes, each of which runs inside the workspace."""
    parsed_id = AgentId(agent_id)
    state = get_state()
    if parsed_id not in state.backend_resolver.list_known_workspace_ids():
        return _json_error(f"Unknown workspace {agent_id}", 404)
    paths = state.api_v1_paths
    parent_cg = state.root_concurrency_group
    if paths is None or parent_cg is None:
        return _json_error("Backup management is unavailable in this configuration", 503)
    if is_workspace_too_new(state.workspace_routes_client, parsed_id):
        return make_newer_workspace_response()
    return parsed_id, paths, parent_cg


# CLEANUP: remove the two codes and the refusal below with the two routes that call it
# (``_handle_backup_service_configure`` says when).
_OWN_BACKUP_SETUP_CODE: Final[str] = "WORKSPACE_SETS_UP_ITS_OWN_BACKUPS"
# The code the window words a change of a workspace's backups by when the workspace could not be reached
# (``BACKUP_WORKSPACE_UNREACHED_CODE`` in ``frontend/src/platform/workspace/backups.ts``).
_BACKUP_WORKSPACE_UNREACHED_CODE: Final[str] = "BACKUP_WORKSPACE_UNREACHED"


def _refusal_for_a_workspace_that_sets_up_its_own_backups(parsed_id: AgentId) -> Response | None:
    """The 409 that keeps this app's own backup setup and turn-off out of a workspace that sets up its own.

    Such a workspace holds the one token of its repository and writes its own ``restic.env``. Setting its
    backups up from here would ask the connector for the repository again, which ends the token in use, and
    write over the workspace's file. The window changes such a workspace's backups through its own route.
    A workspace that could not be asked may be one of these, so it is refused too, with a 502.
    """
    is_setting_up_its_own = is_workspace_setting_up_its_own_backups(get_state().workspace_routes_client, parsed_id)
    if is_setting_up_its_own is None:
        return _json_error(
            "Imbue Studio couldn't reach this workspace, so its backups were left as they are.",
            502,
            code=_BACKUP_WORKSPACE_UNREACHED_CODE,
        )
    if not is_setting_up_its_own:
        return None
    return _json_error(
        "This workspace sets up its own backups, which are changed through the workspace itself.",
        409,
        code=_OWN_BACKUP_SETUP_CODE,
    )


def _resolve_workspace_version_ref(parsed_id: AgentId) -> str | None:
    """The workspace's own template version as the update detector last resolved it.

    ``None`` when the detector has none -- a fresh app that has not swept, or a
    machine whose git has not answered this session and whose create-time label
    does not place it below the floor. The backup-service update treats that as
    "not below the floor": refusing on a version nobody could read would strand
    ordinary machines.
    """
    service = get_state().workspace_update_service
    if service is None:
        return None
    return service.state_store.get(parsed_id).current_version or None


def _dispatch_backup_worker(
    *,
    parsed_id: AgentId,
    parent_cg: ConcurrencyGroup,
    registry: WorkspaceOperationRegistryInterface,
    kind: WorkspaceOperationKind,
    target: Callable[..., None],
    worker_kwargs: Mapping[str, object],
    operation_target: str | None,
) -> tuple[OperationHandleResponse, int] | Response:
    """Claim the workspace's single operation slot and spawn the worker that ends it.

    Shared by the update and restore routes, whose dispatch differs only in the
    worker and its extra kwargs. The claim is atomic (``start_if_idle``, the
    same primitive ``dispatch_host_recovery`` claims with): two concurrent
    requests must not both spawn workers mutating the same workspace, and a
    request that loses to a running operation of any kind is rejected rather
    than stacked.

    The kind's name is the single source of the wire kind, the thread name and
    the operator-facing label, so they cannot drift apart.
    """
    kind_slug = kind.value.lower()
    label = kind_slug.replace("_", " ")
    if not registry.start_if_idle(parsed_id, kind, datetime.now(timezone.utc), operation_target):
        return _operation_conflict_error(registry.get(parsed_id))
    try:
        parent_cg.start_new_thread(
            target=target,
            kwargs={
                "agent_id": parsed_id,
                "registry": registry,
                "parent_cg": parent_cg,
                **worker_kwargs,
            },
            name=f"{kind_slug.replace('_', '-')}-{parsed_id}",
            daemon=True,
            is_checked=False,
            on_failure=backup_update_module.BackupWorkerFailureHandler(
                workspace_agent_id=parsed_id, registry=registry
            ),
        )
    except (OSError, RuntimeError, ConcurrencyGroupError) as exc:
        logger.warning("Failed to spawn {} worker for {}: {}", label, parsed_id, exc)
        message = f"Could not start the {label} worker: {exc}"
        registry.fail(parsed_id, message)
        return _json_error(message, 503)
    return OperationHandleResponse(operation_id=str(parsed_id), kind=kind_slug), 202


def _is_stop_chats_requested() -> bool:
    """Read the update route's ``{"stop_chats"?: bool}`` body (restore parses its richer body inline)."""
    body = request.get_json(silent=True, force=True) or {}
    return bool(body.get("stop_chats", False))


@require_api_or_cookie_auth
@API_SPEC.validate(json=BackupServiceUpdateRequest, resp=json_response_model(OperationHandleResponse, status_code=202))
def _handle_backup_service_update(agent_id: str) -> tuple[OperationHandleResponse, int] | Response:
    """Dispatch the idempotent 'Update backup service' operation; return a handle to poll.

    Body: ``{"stop_chats"?: bool}`` -- the "Stop all chats and retry" flow sets
    it so RUNNING chat agents, UNKNOWN ones (state unreadable), and idle ones
    busy with a pending background task, are stopped (and those tasks ended)
    before the code update (they resume on the user's next message). One
    tracked operation runs per workspace at a time; a second request while one
    (of any kind) is running is rejected rather than stacked.
    """
    context = _resolve_backup_route_context(agent_id)
    if isinstance(context, Response):
        return context
    parsed_id, paths, parent_cg = context
    state = get_state()
    facts_cache = _require_workspace_facts_cache(state)
    if isinstance(facts_cache, Response):
        return facts_cache
    version_ref = _resolve_workspace_version_ref(parsed_id)
    # The worker refuses this too (the restore chains the same update, and that
    # dispatch is legitimate); refusing here as well means a machine that cannot
    # be updated says so immediately instead of after a spinner and a failure.
    if is_below_in_place_update_floor(version_ref):
        return _json_error(backup_update_module.BELOW_UPDATE_FLOOR_MESSAGE, 409, code="BELOW_UPDATE_FLOOR")
    return _dispatch_backup_worker(
        parsed_id=parsed_id,
        parent_cg=parent_cg,
        registry=state.workspace_operation_registry,
        kind=WorkspaceOperationKind.BACKUP_UPDATE,
        target=backup_update_module.run_backup_update_sequence,
        worker_kwargs={
            "paths": paths,
            "resolver": state.backend_resolver,
            "facts_cache": facts_cache,
            "is_stop_chats": _is_stop_chats_requested(),
            "workspace_version_ref": version_ref,
            "workspace_routes": state.workspace_routes_client,
            "note_credentials_set": _backup_credentials_set_note(state.session_store, parsed_id),
        },
        operation_target=None,
    )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(EmptyResponse))
def _handle_backup_service_update_cancel(agent_id: str) -> EmptyResponse | Response:
    """Cancel a waiting backup update or restore (only effective before it starts mutating)."""
    parsed_id = AgentId(agent_id)
    registry = get_state().workspace_operation_registry
    record = registry.get(parsed_id)
    # The registry keeps a finished operation's record, so one that has ended
    # is nothing to cancel, just like one that never ran.
    if (
        record is None
        or record.kind not in (WorkspaceOperationKind.BACKUP_UPDATE, WorkspaceOperationKind.BACKUP_RESTORE)
        or record.status != WorkspaceOperationStatus.RUNNING
    ):
        return _json_error(f"No cancellable backup operation for {agent_id}", 404)
    # A cancel after the point of no return must fail loudly rather than
    # pretend it took effect -- the operation will run to completion.
    if record.is_mutating:
        return _json_error(
            "The operation has started making changes and can no longer be cancelled.",
            409,
        )
    # request_cancel re-checks under the registry lock: a worker that claimed
    # begin_mutation (or an operation that finished) between the read above
    # and this call refuses the cancel, and that refusal must not read as
    # success.
    if not registry.request_cancel(parsed_id):
        current = registry.get(parsed_id)
        if current is None or current.status != WorkspaceOperationStatus.RUNNING:
            return _json_error(f"No cancellable backup operation for {agent_id}", 404)
        return _json_error("The operation can no longer be cancelled.", 409)
    return EmptyResponse()


@require_api_or_cookie_auth
@API_SPEC.validate(json=BackupRestoreRequest, resp=json_response_model(OperationHandleResponse, status_code=202))
def _handle_workspace_backup_restore(
    agent_id: str, snapshot_id: str
) -> tuple[OperationHandleResponse, int] | Response:
    """Dispatch an in-place restore of the workspace to one snapshot; return a handle to poll.

    Body: ``{"stop_chats"?, "update_after"?, "skip_safety_snapshot"?,
    "skip_chat_gate"?, "repository"?}`` (see :class:`BackupRestoreRequest`;
    the skip flags are only ever set by the explicit retry affordances the
    failure notice offers, and ``repository`` names one of the workspace's
    previous backup destinations to restore from). One tracked operation runs per workspace at a time;
    ``start_if_idle`` rejects a second dispatch (of any kind) with a 409
    rather than stacking.
    """
    context = _resolve_backup_route_context(agent_id)
    if isinstance(context, Response):
        return context
    parsed_id, paths, parent_cg = context
    if not has_canonical_env(paths, parsed_id):
        return _json_error(f"Backups are not configured for {agent_id}", 409, code="BACKUPS_NOT_CONFIGURED")
    state = get_state()
    facts_cache = _require_workspace_facts_cache(state)
    if isinstance(facts_cache, Response):
        return facts_cache
    body = request.get_json(silent=True, force=True) or {}
    archive_id = str(body.get("repository") or "") or None
    if archive_id is not None:
        try:
            archived_env = read_archived_env(paths, parsed_id, archive_id)
        except BackupProvisioningError as e:
            logger.warning("Previous backup storage {} of {} could not be read: {}", archive_id, parsed_id, e)
            return _json_error(str(e), 500)
        if archived_env is None:
            return _json_error(f"No previous backup storage {archive_id} exists for {agent_id}", 404)
    return _dispatch_backup_worker(
        parsed_id=parsed_id,
        parent_cg=parent_cg,
        registry=state.workspace_operation_registry,
        kind=WorkspaceOperationKind.BACKUP_RESTORE,
        target=backup_update_module.run_backup_restore_sequence,
        worker_kwargs={
            "paths": paths,
            "resolver": state.backend_resolver,
            "facts_cache": facts_cache,
            "snapshot_id": snapshot_id,
            "archive_id": archive_id,
            "is_stop_chats": bool(body.get("stop_chats", False)),
            "is_update_after": bool(body.get("update_after", True)),
            "is_skip_safety_snapshot": bool(body.get("skip_safety_snapshot", False)),
            "is_skip_chat_gate": bool(body.get("skip_chat_gate", False)),
            "workspace_version_ref": _resolve_workspace_version_ref(parsed_id),
            "workspace_routes": state.workspace_routes_client,
            "note_credentials_set": _backup_credentials_set_note(state.session_store, parsed_id),
        },
        operation_target=snapshot_id,
    )


# CLEANUP: remove this route, ``_handle_backup_service_disable`` and ``_handle_backup_verification_toggle``, with
# the commands behind them, once SECURITY_FLOOR_VERSION reaches the first template release in which a workspace
# sets up its own backups: the window names a destination to every such workspace, and writes its
# verification flag, through the workspace's own routes.
@require_window_auth_for_backup_changes
@API_SPEC.validate(
    json=BackupServiceConfigureRequest, resp=json_response_model(OperationHandleResponse, status_code=202)
)
def _handle_backup_service_configure(agent_id: str) -> tuple[OperationHandleResponse, int] | Response:
    """Enable backups on a workspace, or change where its backups go. Not available to an agent (409).

    Backups are changed in Imbue Studio's window, which names a destination to
    a workspace that sets up its own backups through the workspace's own route.
    This route is what the window calls for a workspace on a template from
    before that: when a canonical env already exists it is archived first
    (destination change; the old repository stays reachable through the
    archive), then the repository is initialized from this machine, the env
    written into the workspace, and the workspace's record told of it.
    Env-only -- never touches the repo, so no chat gate applies.
    """
    context = _resolve_backup_route_context(agent_id)
    if isinstance(context, Response):
        return context
    parsed_id, paths, parent_cg = context
    own_setup_refusal = _refusal_for_a_workspace_that_sets_up_its_own_backups(parsed_id)
    if own_setup_refusal is not None:
        return own_setup_refusal
    state = get_state()
    registry = state.workspace_operation_registry
    # Fast-path rejection before any validation work; the authoritative,
    # race-free claim is the start_if_idle below.
    existing = registry.get(parsed_id)
    if existing is not None and existing.status == WorkspaceOperationStatus.RUNNING:
        return _operation_conflict_error(existing)

    body = request.get_json(silent=True, force=True) or {}
    try:
        backup_provider = BackupProvider(str(body.get("backup_provider", "")))
    except ValueError:
        return _json_error("Invalid backup_provider", 400, code=_BACKUP_CHOICE_INVALID_CODE)
    if backup_provider is BackupProvider.CONFIGURE_LATER:
        return _json_error(
            "Pick a real backup provider (imbue_cloud or api_key)", 400, code=_BACKUP_CHOICE_INVALID_CODE
        )

    display_info = state.backend_resolver.get_agent_display_info(parsed_id)
    if display_info is None:
        return _json_error(f"Workspace {agent_id} has no discovered host", 502, code="WORKSPACE_MACHINE_NOT_FOUND")
    account = state.session_store.get_account_for_workspace(str(parsed_id)) if state.session_store else None
    account_email = str(account.email) if account is not None else ""

    api_key_env = str(body.get("api_key_env", ""))
    backup_request, error_message = build_backup_request_or_error(
        backup_provider=backup_provider,
        api_key_env=api_key_env,
        account_email=account_email,
    )
    if backup_request is None or error_message is not None:
        return _json_error(
            error_message or "Invalid backup configuration",
            400,
            code=_backup_configure_refusal_code(backup_provider, api_key_env, account_email),
        )

    return _dispatch_backup_configure(
        parsed_id=parsed_id,
        paths=paths,
        parent_cg=parent_cg,
        backup_request=backup_request,
        account_user_id=str(account.user_id) if account is not None else None,
        account_email=account_email,
    )


def _dispatch_backup_configure(
    *,
    parsed_id: AgentId,
    paths: InstallationPaths,
    parent_cg: ConcurrencyGroup,
    backup_request: BackupSetupRequest,
    # The workspace's account, for the quota evictor; None when it has none.
    account_user_id: str | None,
    account_email: str,
) -> tuple[OperationHandleResponse, int] | Response:
    """Claim the workspace's operation slot and spawn the configure worker that ends it."""
    state = get_state()
    registry = state.workspace_operation_registry
    is_destination_change = has_canonical_env(paths, parsed_id)
    if not registry.start_if_idle(
        parsed_id, WorkspaceOperationKind.BACKUP_CONFIGURE, datetime.now(timezone.utc), None
    ):
        return _operation_conflict_error(registry.get(parsed_id))
    registry.append_log(
        parsed_id, "Changing the backup destination..." if is_destination_change else "Enabling backups..."
    )

    # A quota-limited account frees space by evicting the oldest destroyed
    # workspace's backup (something the reapers would delete anyway) and
    # retrying, so enabling backups self-heals quota pressure.
    session_store = state.session_store
    record_store = session_store.record_store if session_store is not None else None
    quota_evictor = (
        make_quota_evictor(
            record_store=record_store,
            paths=paths,
            imbue_cloud_cli=state.imbue_cloud_cli,
            user_id=account_user_id,
            account_email=account_email,
        )
        if account_user_id is not None and record_store is not None and state.imbue_cloud_cli is not None
        else None
    )

    try:
        parent_cg.start_new_thread(
            target=backup_update_module.run_backup_configure_sequence,
            kwargs={
                "agent_id": parsed_id,
                "agent_address": build_agent_address(parsed_id, state.backend_resolver),
                "request": backup_request,
                "imbue_cloud_cli": state.imbue_cloud_cli,
                "paths": paths,
                "parent_cg": parent_cg,
                "registry": registry,
                "is_destination_change": is_destination_change,
                "note_credentials_set": _backup_credentials_set_note(session_store, parsed_id),
                "quota_evictor": quota_evictor,
                "workspace_routes": state.workspace_routes_client,
            },
            name=f"backup-configure-{parsed_id}",
            daemon=True,
            is_checked=False,
            on_failure=backup_update_module.BackupWorkerFailureHandler(
                workspace_agent_id=parsed_id, registry=registry
            ),
        )
    except (OSError, RuntimeError, ConcurrencyGroupError) as exc:
        logger.warning("Failed to spawn backup configure worker for {}: {}", parsed_id, exc)
        message = f"Could not start the backup configure worker: {exc}"
        registry.fail(parsed_id, message)
        return _json_error(message, 503)
    return OperationHandleResponse(operation_id=str(parsed_id), kind="backup_configure"), 202


def _backup_credentials_set_note(
    session_store: MultiAccountSessionStore | None, agent_id: AgentId
) -> Callable[[], None]:
    """What a backup worker calls to tell the workspace's record of the credentials it installed."""
    return lambda: _note_backup_credentials_set(session_store, agent_id)


def _note_backup_credentials_set(session_store: MultiAccountSessionStore | None, agent_id: AgentId) -> None:
    if session_store is not None:
        session_store.set_backup_credentials_in_record(str(agent_id))


def _note_backup_credentials_archived(session_store: MultiAccountSessionStore | None, agent_id: AgentId) -> None:
    if session_store is not None:
        session_store.archive_backup_credentials_in_record(str(agent_id))


@require_window_auth_for_backup_changes
@API_SPEC.validate(resp=json_response_model(OperationHandleResponse, status_code=202))
def _handle_backup_service_disable(agent_id: str) -> tuple[OperationHandleResponse, int] | Response:
    """Turn a workspace's backups off; return a handle to poll. Not available to an agent (409).

    Backups are changed in Imbue Studio's window, which turns them off through
    the workspace's own route for a workspace that sets up its own backups.
    This route is what the window calls for a workspace on a template from
    before that: it archives the canonical env on the Imbue Studio side (old
    snapshots stay reachable through the archive), rotates the workspace's
    ``restic.env`` aside so the backup service goes idle, and tells the
    workspace's record, which keeps the credentials in its archive. Env-only --
    no chat gate, and no master password is needed to turn backups off. The
    verification check will afterwards report NOT_CONFIGURED, which is accurate.
    """
    context = _resolve_backup_route_context(agent_id)
    if isinstance(context, Response):
        return context
    parsed_id, paths, parent_cg = context
    own_setup_refusal = _refusal_for_a_workspace_that_sets_up_its_own_backups(parsed_id)
    if own_setup_refusal is not None:
        return own_setup_refusal
    state = get_state()
    registry = state.workspace_operation_registry
    if not registry.start_if_idle(
        parsed_id, WorkspaceOperationKind.BACKUP_CONFIGURE, datetime.now(timezone.utc), None
    ):
        return _operation_conflict_error(registry.get(parsed_id))
    registry.append_log(parsed_id, "Disabling backups...")
    session_store = state.session_store
    try:
        parent_cg.start_new_thread(
            target=backup_update_module.run_backup_disable_sequence,
            kwargs={
                "agent_id": parsed_id,
                "agent_address": build_agent_address(parsed_id, state.backend_resolver),
                "paths": paths,
                "parent_cg": parent_cg,
                "registry": registry,
                "workspace_routes": state.workspace_routes_client,
                "note_credentials_archived": lambda: _note_backup_credentials_archived(session_store, parsed_id),
            },
            name=f"backup-disable-{parsed_id}",
            daemon=True,
            is_checked=False,
            on_failure=backup_update_module.BackupWorkerFailureHandler(
                workspace_agent_id=parsed_id, registry=registry
            ),
        )
    except (OSError, RuntimeError, ConcurrencyGroupError) as exc:
        logger.warning("Failed to spawn backup disable worker for {}: {}", parsed_id, exc)
        message = f"Could not start the backup disable worker: {exc}"
        registry.fail(parsed_id, message)
        return _json_error(message, 503)
    return OperationHandleResponse(operation_id=str(parsed_id), kind="backup_configure"), 202


@require_window_auth_for_backup_changes
@API_SPEC.validate(json=BackupVerificationToggleRequest, resp=json_response_model(EmptyResponse))
def _handle_backup_verification_toggle(agent_id: str) -> EmptyResponse | Response:
    """Enable/disable backup verification (checks + badge) for one workspace. Not available to an agent (409).

    Backups are changed in Imbue Studio's window, which writes the flag through
    the workspace's own route where the workspace serves it. This route is what
    the window calls for a workspace on a template from before the routes, and
    for one it cannot reach, whose flag is written once it runs again.
    """
    parsed_id = AgentId(agent_id)
    state = get_state()
    if parsed_id not in state.backend_resolver.list_known_workspace_ids():
        return _json_error(f"Unknown workspace {agent_id}", 404)
    paths = state.api_v1_paths
    if paths is None:
        return _json_error("Backup management is unavailable in this configuration", 503)
    body = request.get_json(silent=True, force=True) or {}
    if "enabled" not in body:
        return _json_error("'enabled' is required", 400)
    facts_cache = _require_workspace_facts_cache(state)
    if isinstance(facts_cache, Response):
        return facts_cache
    # Refused before the flag is cached: a cached flag is one the sync scheduler would go on to write.
    if is_workspace_too_new(state.workspace_routes_client, parsed_id):
        return make_newer_workspace_response()
    # Cached at once (every reader answers from it), written into the workspace's own
    # backup.toml now when it is reachable, else queued for the sync scheduler's next pass.
    set_backup_verification_enabled(
        facts_cache,
        parsed_id,
        bool(body.get("enabled")),
        mngr_caller=state.mngr_caller,
        backend_resolver=state.backend_resolver,
        workspace_routes=state.workspace_routes_client,
    )
    return EmptyResponse()


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(BackupOperationStatusResponse))
def _handle_backup_operation_status(operation_id: str) -> BackupOperationStatusResponse | Response:
    """Report the status of a backup update/configure/restore operation (the id is the workspace agent id)."""
    parsed_id = AgentId(operation_id)
    record = get_state().workspace_operation_registry.get(parsed_id)
    if record is None or record.kind not in (
        WorkspaceOperationKind.BACKUP_UPDATE,
        WorkspaceOperationKind.BACKUP_CONFIGURE,
        WorkspaceOperationKind.BACKUP_RESTORE,
    ):
        return _json_error(f"Unknown operation {operation_id}", 404)
    blocked_chats: tuple[str, ...] = ()
    if record.error is not None and record.error.startswith(backup_update_module.BLOCKED_BY_RUNNING_CHATS_PREFIX):
        names = record.error[len(backup_update_module.BLOCKED_BY_RUNNING_CHATS_PREFIX) :]
        blocked_chats = tuple(name for name in names.split(",") if name)
    # Cancellation is only honest while a chat-gated operation is still
    # waiting; once its worker claims the point of no return (begin_mutation)
    # the UI must stop offering Cancel.
    is_cancellable = (
        record.status == WorkspaceOperationStatus.RUNNING
        and not record.is_mutating
        and record.kind in (WorkspaceOperationKind.BACKUP_UPDATE, WorkspaceOperationKind.BACKUP_RESTORE)
    )
    return BackupOperationStatusResponse(
        operation_id=operation_id,
        kind=record.kind.value.lower(),
        status=str(record.status),
        is_done=record.status == WorkspaceOperationStatus.DONE,
        error=record.error,
        warning=record.warning,
        is_update_suggested=record.is_update_suggested,
        failure_reason=record.failure_reason,
        services_down=record.services_down,
        service_config_error=record.service_config_error,
        blocked_chats=blocked_chats,
        is_cancellable=is_cancellable,
        snapshot_id=record.target,
    )


@require_api_or_cookie_auth
def _handle_backup_operation_logs(operation_id: str) -> Response:
    """Stream a backup operation's stored registry log (full history + live tail) as server-sent events."""
    parsed_id = AgentId(operation_id)
    registry = get_state().workspace_operation_registry
    if registry.get(parsed_id) is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    return make_streaming_response(
        _stream_workspace_operation_logs(registry, parsed_id), media_type="text/event-stream", headers=_SSE_HEADERS
    )


def _sse(payload: dict[str, object]) -> str:
    """Format one server-sent-event ``data:`` frame."""
    return f"data: {json.dumps(payload)}\n\n"


# Emitted at the start of a log replay whose earliest lines the create-attempt-log
# buffer's cap has dropped, so the reader knows the history is partial.
_CREATE_ATTEMPT_LOG_TRUNCATION_MARKER: Final[str] = (
    f"[Imbue Studio] (earlier output omitted: only the most recent {CREATE_ATTEMPT_LOG_REPLAY_MAX_LINES} log lines are kept)"
)


def _stream_create_operation_logs(log_sink: CreateAttemptLogSink) -> Iterator[str]:
    """Yield SSE frames replaying, then tailing, a create attempt's log buffer.

    The sink is indexed and replayable, so every stream starts from index 0 --
    a page re-entering a creating row (or a second window) sees the retained
    history before the live tail. When the buffer's cap has dropped the
    earliest lines, a truncation marker frame precedes the replay. Emits one
    ``{"log": ...}`` frame per line, a keepalive while idle, and a final
    ``{"done": true}`` frame once the create attempt ends. Exits promptly if the
    desktop client is shutting down.
    """
    shutdown_event = get_state().shutdown_event
    from_index = 0
    while not shutdown_event.is_set():
        chunk = log_sink.read_chunk(from_index, timeout_seconds=1.0)
        if chunk.is_truncated:
            yield _sse({"log": _CREATE_ATTEMPT_LOG_TRUNCATION_MARKER})
        for line in chunk.lines:
            yield _sse({"log": line})
        from_index = chunk.next_index
        if chunk.is_done and not chunk.lines:
            yield _sse({"done": True})
            return
        if not chunk.lines:
            yield ": keepalive\n\n"


def _stream_workspace_operation_logs(
    registry: WorkspaceOperationRegistryInterface, parsed_id: AgentId
) -> Iterator[str]:
    """Yield SSE frames tailing a workspace operation's stored registry log.

    Serves the restart and backup update/configure/restore log routes alike
    (any operation tracked by the workspace-operation registry). The log is
    stored on the operation rather than in a consume-once queue, so every
    stream replays the full history from index 0 before tailing live lines --
    a page attaching mid-operation (or a second window) sees the same
    complete output.
    """
    shutdown_event = get_state().shutdown_event
    from_index = 0
    while not shutdown_event.is_set():
        chunk = registry.read_log_chunk(parsed_id, from_index, timeout_seconds=1.0)
        if chunk is None:
            yield _sse({"done": True})
            return
        for line in chunk.lines:
            yield _sse({"log": line})
        from_index = chunk.next_index
        if chunk.is_terminal and not chunk.lines:
            yield _sse({"done": True})
            return
        if not chunk.lines:
            yield ": keepalive\n\n"


def _stream_destroy_operation_logs(agent_id: AgentId, paths: InstallationPaths) -> Iterator[str]:
    """Yield SSE frames tailing a destroy operation's on-disk log to completion.

    Polls the log file from the last offset, emitting new content as ``{"log":
    ...}`` frames, and stops once the destroy record reaches a terminal status
    (with a final ``{"done": true}`` frame). Exits promptly on shutdown.
    """
    shutdown_event = get_state().shutdown_event
    backend_resolver = get_state().backend_resolver
    offset = 0
    while not shutdown_event.is_set():
        try:
            content_bytes, offset = destroying.read_log_chunk(agent_id, paths, offset)
        except FileNotFoundError:
            content_bytes = b""
        if content_bytes:
            yield _sse({"log": content_bytes.decode("utf-8", errors="replace")})
        is_host_still_active = destroying.is_host_still_active(backend_resolver, paths, agent_id)
        record = destroying.read_destroying(agent_id, paths, is_host_still_active)
        if record is not None and record.status != destroying.DestroyingStatus.RUNNING:
            # Flush any final bytes written between the last read and termination.
            try:
                tail_bytes, offset = destroying.read_log_chunk(agent_id, paths, offset)
            except FileNotFoundError:
                tail_bytes = b""
            if tail_bytes:
                yield _sse({"log": tail_bytes.decode("utf-8", errors="replace")})
            yield _sse({"done": True, "status": str(record.status)})
            return
        yield ": keepalive\n\n"
        # Wait out the poll interval on the shutdown event (not time.sleep) so a
        # shutdown wakes us immediately and the loop stays responsive.
        shutdown_event.wait(timeout=_DESTROY_LOG_POLL_SECONDS)


@require_api_or_cookie_auth
def _handle_create_operation_logs(operation_id: str) -> Response:
    """Stream a create operation's replayable log buffer (history + live tail) as server-sent events."""
    agent_creator: AgentCreator | None = get_state().agent_creator
    log_sink = agent_creator.get_log_sink(CreateAttemptId(operation_id)) if agent_creator is not None else None
    if log_sink is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    return make_streaming_response(
        _stream_create_operation_logs(log_sink), media_type="text/event-stream", headers=_SSE_HEADERS
    )


@require_api_or_cookie_auth
def _handle_destroy_operation_logs(operation_id: str) -> Response:
    """Tail a destroy operation's on-disk log to completion as server-sent events."""
    parsed_id = AgentId(operation_id)
    paths: InstallationPaths | None = get_state().api_v1_paths
    if paths is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    is_host_still_active = destroying.is_host_still_active(get_state().backend_resolver, paths, parsed_id)
    if destroying.read_destroying(parsed_id, paths, is_host_still_active) is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    return make_streaming_response(
        _stream_destroy_operation_logs(parsed_id, paths), media_type="text/event-stream", headers=_SSE_HEADERS
    )


@require_api_or_cookie_auth
def _handle_restart_operation_logs(operation_id: str) -> Response:
    """Stream a host-recovery operation's stored registry log (full history + live tail) as server-sent events."""
    parsed_id = AgentId(operation_id)
    registry = get_state().workspace_operation_registry
    if registry.get(parsed_id) is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    return make_streaming_response(
        _stream_workspace_operation_logs(registry, parsed_id), media_type="text/event-stream", headers=_SSE_HEADERS
    )


# SSH access route

_SSH_GRANT_WRITE_ATTEMPTS: Final[int] = 3


@require_api_or_cookie_auth
@API_SPEC.validate(json=EstablishSshRequest, resp=json_response_model(SshConnectionResponse))
def _handle_establish_ssh(agent_id: str) -> SshConnectionResponse | Response:
    """Authorize temporary SSH access into a workspace and return its connection info.

    Body: ``{"public_key": "<openssh public key>", "requester_workspace_id":
    "<caller's own id>"}``. The caller's private key never leaves the caller.
    The hub reads the target's ``authorized_keys`` back over ``mngr exec``,
    prunes any expired grant lines Imbue Studio owns, drops any still-valid grant the
    same requester already holds (so a re-request refreshes rather than stacks),
    appends the new (TTL-tagged) public key, writes the result back in one
    rewrite, and returns SSH connection info. Pruning on every grant means
    repeated requests never let stale or duplicate grant lines pile up.

    The returned endpoint depends on where the target lives. A *remote* target
    (Modal/AWS/Vultr/imbue_cloud) is reachable from anywhere, so its real
    ``user``/``host``/``port`` are returned and the caller connects directly. A
    *local* target (Docker/Lima) publishes its sshd only on the hub's own
    loopback, which a peer (or remote) workspace cannot reach, so the hub brokers
    a reverse tunnel into the *caller's* container and returns
    ``host="127.0.0.1"`` with the loopback port assigned inside that container;
    the caller connects there with the same key. The target must be online;
    reading or writing the key on a stopped target fails at the ``mngr exec``
    step (502), as does brokering a tunnel into an unreachable caller.
    """
    parsed_id = AgentId(agent_id)
    backend_resolver = get_state().backend_resolver
    if parsed_id not in backend_resolver.list_known_workspace_ids():
        return _json_error(f"Unknown workspace {agent_id}", 404)
    parent_cg = get_state().root_concurrency_group
    if parent_cg is None:
        return _json_error("SSH access not configured", 501)
    if is_workspace_too_new(get_state().workspace_routes_client, parsed_id):
        return make_newer_workspace_response()

    # Body shape (``public_key`` + ``requester_workspace_id`` present, strings) is
    # enforced by the spectree model; the empty-after-strip check below is semantic.
    body = request.get_json(silent=True, force=True) or {}
    public_key = str(body.get("public_key", ""))
    requester_workspace_id = str(body.get("requester_workspace_id", "")).strip()
    if not requester_workspace_id:
        return _json_error("'requester_workspace_id' is required", 400)

    # The hub must have an SSH endpoint it can reach for the target. Discovery
    # provides one for every real provider (a remote address for remote hosts; a
    # ``127.0.0.1:<published port>`` loopback for local Docker/Lima); only the
    # bare local provider, which Imbue Studio workspaces never use, lacks one.
    ssh_info = backend_resolver.get_ssh_info(parsed_id)
    if ssh_info is None:
        return _json_error("Target machine has no SSH endpoint that this desktop client can resolve", 501)

    now = datetime.now(timezone.utc)
    try:
        expires_at = now + workspace_ssh.DEFAULT_SSH_GRANT_TTL
        authorized_line = workspace_ssh.build_authorized_keys_line(
            public_key=public_key,
            requester_workspace_id=requester_workspace_id,
            expires_at=expires_at,
        )
    except workspace_ssh.SshGrantError as e:
        return _json_error(str(e), 400)

    mngr_binary = get_state().mngr_binary

    # Read the target's current authorized_keys (absent file -> empty), prune any
    # expired grant lines Imbue Studio owns, append the new grant, and write the whole
    # body back in one rewrite. Read + write are two mngr exec round-trips; the
    # prune logic lives in workspace_ssh so it stays unit-tested.
    #
    # ``mngr exec`` takes the command as a single trailing COMMAND argument
    # (its CLI is ``mngr exec [AGENTS]... COMMAND``) and runs it in a shell with
    # the agent's env sourced, so ``~`` expands and the redirection works. We
    # must NOT pass ``-- bash -c <script>``: the extra ``bash``/``-c`` tokens are
    # parsed as additional agent names (``-c`` fails agent-name validation) and
    # the whole call errors out.
    #
    # The read is captured with ``--format json`` and the command's own stdout is
    # pulled out of the structured envelope. In its default (human) format
    # ``mngr exec`` appends a ``Command succeeded on agent <name>`` status line to
    # stdout after the command's output; reading that raw would write the status
    # line straight back into the target's authorized_keys -- and, because the
    # prune step only drops grant lines Imbue Studio owns, it would accumulate another
    # copy on every re-grant. The JSON envelope keeps the captured body clean.
    target_address = build_agent_address(parsed_id, backend_resolver)
    read_argv = [
        mngr_binary,
        "exec",
        target_address,
        "cat ~/.ssh/authorized_keys 2>/dev/null || true",
        "--format",
        "json",
    ]
    # The write only lands while the file still reads as it did; another writer
    # in between (the share gateway, removing the lines an earlier release wrote
    # for visiting agents) means a re-read.
    for _attempt in range(_SSH_GRANT_WRITE_ATTEMPTS):
        try:
            read_returncode, read_stdout, read_stderr = _run_mngr_blocking(read_argv, parent_cg)
        except (OSError, ConcurrencyGroupError) as e:
            return _json_error(f"Could not read the target's authorized_keys: {e}", 502)
        if read_returncode != 0:
            # The response carries a capped copy; log the whole of it here so the
            # untruncated output survives locally regardless of what the caller sees.
            logger.warning(
                "mngr exec failed reading authorized_keys for {} (rc={}); stdout={} stderr={}",
                parsed_id,
                read_returncode,
                read_stdout.strip(),
                read_stderr.strip(),
            )
            return _json_error(
                f"Could not read the target's authorized_keys: {_describe_mngr_exec_failure(read_stdout, read_stderr)}",
                502,
            )
        try:
            read_result = json.loads(read_stdout)
            existing_authorized_keys = str(read_result["results"][0]["stdout"])
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
            logger.warning("Could not parse the target's authorized_keys read for {}: {}", parsed_id, e)
            return _json_error(f"Could not parse the target's authorized_keys read: {e}", 502)

        new_authorized_keys = workspace_ssh.compose_pruned_authorized_keys(
            existing_authorized_keys, authorized_line, requester_workspace_id=requester_workspace_id, now=now
        )
        write_script = workspace_ssh.build_authorized_keys_write_script(existing_authorized_keys, new_authorized_keys)
        # Single trailing COMMAND arg (see the read above) -- mngr exec runs it in a
        # shell. ``--format json`` here is for the failure path only (the write has no
        # output worth capturing): it puts the per-agent reason somewhere
        # ``_describe_mngr_exec_failure`` can find it, the same as the read.
        write_argv = [mngr_binary, "exec", target_address, write_script, "--format", "json"]
        try:
            write_returncode, write_stdout, write_stderr = _run_mngr_blocking(write_argv, parent_cg)
        except (OSError, ConcurrencyGroupError) as e:
            return _json_error(f"Could not authorize SSH key on the target: {e}", 502)
        if write_returncode == 0:
            break
        # A command that exits non-zero rides the envelope's result entry (its stderr
        # carries the guard's marker); ``failed_agents`` is for an exec that never ran.
        if workspace_ssh.AUTHORIZED_KEYS_CHANGED_MARKER in (extract_exec_failure_detail(write_stdout) or ""):
            logger.info("authorized_keys on {} changed since it was read; reading it again", parsed_id)
            continue
        write_failure = _describe_mngr_exec_failure(write_stdout, write_stderr)
        logger.warning(
            "mngr exec failed authorizing an SSH key on {} (rc={}); stdout={} stderr={}",
            parsed_id,
            write_returncode,
            write_stdout.strip(),
            write_stderr.strip(),
        )
        return _json_error(f"Could not authorize SSH key on the target: {write_failure}", 502)
    else:
        return _json_error(
            "Could not authorize SSH key on the target: its authorized_keys kept changing while the key was added",
            502,
        )

    # Decide how the caller reaches the target. A routable (remote) target is
    # connected to directly. A local target's sshd is on the hub's loopback, so
    # broker a reverse tunnel into the caller's container and hand back the
    # loopback endpoint the caller connects to instead.
    if workspace_ssh_tunnel.is_loopback_host(ssh_info.host):
        caller_ssh = backend_resolver.get_ssh_info(AgentId(requester_workspace_id))
        if caller_ssh is None:
            return _json_error(
                "Cannot broker SSH to a local target: the requesting machine has no "
                "hub-reachable SSH endpoint (is it online and known to this desktop client?).",
                502,
            )
        try:
            broker_port = workspace_ssh_tunnel.broker_reverse_tunnel_into_caller(
                get_state().ssh_tunnel_manager,
                caller_ssh=caller_ssh,
                target_ssh=ssh_info,
                target_agent_id=str(parsed_id),
            )
        except workspace_ssh_tunnel.WorkspaceSshTunnelError as e:
            return _json_error(f"Could not broker an SSH tunnel into the requesting workspace: {e}", 502)
        connection = workspace_ssh.SshConnectionInfo(
            user=ssh_info.user, host="127.0.0.1", port=broker_port, expires_at=expires_at
        )
    else:
        connection = workspace_ssh.SshConnectionInfo(
            user=ssh_info.user, host=ssh_info.host, port=ssh_info.port, expires_at=expires_at
        )
    return SshConnectionResponse(
        agent_id=str(parsed_id),
        user=connection.user,
        host=connection.host,
        port=connection.port,
        expires_at=connection.expires_at.isoformat(),
    )


# Remote execution route

UNKNOWN_DEVICE_CODE: Final[str] = "unknown_device"
EXECUTION_UNAVAILABLE_CODE: Final[str] = "execution_unavailable"
_NDJSON_HEADERS: Final[dict[str, str]] = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


@require_api_or_local_socket_auth
@API_SPEC.validate(json=RemoteExecutionRequest)
def _handle_remote_execution(device_id: str) -> Response:
    """Run one command on this computer, as the user, and stream what it prints.

    The most dangerous thing an agent can be allowed to do, so three gates stand
    in front of it: the per-workspace remote-execution grant the gateway enforces
    before the request reaches us, this device's master switch (Settings > This
    computer, off by default and re-read on every call, so turning it off stops
    every workspace at once), and the device id in the path, which must be this
    install's own so a misrouted request fails closed instead of running on the
    wrong computer. The browser UI is refused outright (``agents_only``).

    The program is the ``program`` query parameter (the one thing a program
    grant pins, since the gateway checks the URL and never the body) and must
    be given exactly once; the body is ``{"args": [...], "cwd"?: "...",
    "timeout_seconds"?: N}``. The answer is an ``application/x-ndjson``
    stream: ``stdout``/``stderr`` lines,
    ``keepalive`` lines while the command is silent, and one final ``exit``
    line (``code`` null when the timeout killed it). A dropped connection kills
    the command. Every command is recorded under ``events/remote_execution``.
    """
    state = get_state()
    try:
        parsed_device_id = DeviceId(device_id)
    except InvalidRandomIdError:
        return _json_error(f"Unknown device {device_id}", 404, code=UNKNOWN_DEVICE_CODE)
    if not state.device_id or str(parsed_device_id) != state.device_id:
        return _json_error(
            f"Unknown device {device_id}: this computer is {state.device_id or 'unidentified'}",
            404,
            code=UNKNOWN_DEVICE_CODE,
        )
    if not is_agent_command_execution_allowed():
        return _json_error(
            "Agents are not allowed to run commands on this computer. The user can change that under "
            "Settings > This computer in Imbue Studio.",
            403,
            code=REMOTE_EXECUTION_DISABLED_CODE,
        )
    body = RemoteExecutionRequest.model_validate(request.get_json(silent=True, force=True) or {})
    parent_cg = state.root_concurrency_group
    paths = state.api_v1_paths
    if parent_cg is None or paths is None:
        return _json_error("Running commands is not configured on this desktop", 503, code=EXECUTION_UNAVAILABLE_CODE)
    # The gateway matched the grant against the query string it saw; a repeated
    # parameter could make it and us read different values, so exactly one.
    programs = request.args.getlist(REMOTE_EXECUTION_PROGRAM_QUERY_PARAMETER)
    if len(programs) != 1:
        return _json_field_error(
            f"'{REMOTE_EXECUTION_PROGRAM_QUERY_PARAMETER}' must be given exactly once as a query parameter",
            REMOTE_EXECUTION_PROGRAM_QUERY_PARAMETER,
            code=RemoteCommandRequestCode.INVALID_PROGRAM,
        )
    try:
        run = resolve_remote_command(programs[0], body, Path.home())
    except RemoteCommandRequestError as e:
        return _json_field_error(str(e), e.field, code=e.code)
    environment = dict(os.environ)
    if state.login_shell_path is not None:
        environment["PATH"] = state.login_shell_path.read()
    execution = RemoteCommandExecution(
        run=run,
        attribution=_remote_command_attribution(state.backend_resolver),
        log=RemoteCommandLog(events_path=paths.data_dir / REMOTE_EXECUTION_EVENTS_RELATIVE_PATH),
        concurrency_group=parent_cg,
        environment=environment,
    )
    logger.info(
        "Running a command on this computer for {}: {}", execution.attribution.claimed_agent_id, run.command[0]
    )
    return make_streaming_response(
        execution.stream_events(), media_type="application/x-ndjson", headers=_NDJSON_HEADERS
    )


def _remote_command_attribution(backend_resolver: BackendResolverInterface) -> RemoteCommandAttribution:
    """Who is asking, from the self-declared agent label alone; recorded for the log, never consulted for access."""
    claimed_agent_id = agent_label_from_environ(request.environ)
    workspace_id: str | None = None
    if claimed_agent_id is not None:
        try:
            labelled_agent = AgentId(claimed_agent_id)
        except InvalidRandomIdError:
            labelled_agent = None
        if labelled_agent is not None and labelled_agent in backend_resolver.list_known_agent_ids():
            workspace_id = str(_workspace_agent_id_for_agent(labelled_agent, backend_resolver))
    return RemoteCommandAttribution(
        claimed_agent_id=claimed_agent_id,
        workspace_id=workspace_id,
        transport=transport_for_environ(request.environ),
    )


# Bug report route


@require_api_or_cookie_auth
@API_SPEC.validate(json=BugReportRequest, resp=json_response_model(OkResponse))
def _handle_bug_report(agent_id: str) -> OkResponse | Response:
    """Ask the desktop app to open the report-a-bug modal pre-filled, on behalf of an in-workspace agent.

    The agent does not submit to Sentry itself: a human gates every send. This route hands the agent's
    description to the desktop app, which pops the report modal -- pre-filled with that description and
    scoped to the caller's own workspace (the path ``agent_id``, which the gateway has already
    authorized) -- in the window showing that workspace. The user then reviews, picks what to attach, and
    submits through the same ``/help/report`` path as a manual report.
    """
    # ``description`` presence/type is enforced by the spectree model; the
    # whitespace-only rejection below is value-semantic.
    body = request.get_json(silent=True, force=True) or {}
    description = str(body.get("description", "")).strip()
    if not description:
        return _json_error("'description' field is required and must be a non-empty string", 400)

    publisher = get_state().ui_publisher
    if publisher is not None:
        publisher.publish_one_shot(UiOpenHelpMessage(description=description, workspace_agent_id=agent_id))
    # The agent never submits to Sentry itself, so no report event is written here (the
    # response carries no ``event_id``); the human-reviewed send flows through ``/help/report``.
    return OkResponse(ok=True)


# Workspace view refresh route


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(OkResponse))
def _handle_workspace_refresh(agent_id: str) -> OkResponse:
    """Rebuild the displayed view of a workspace, on behalf of an in-workspace agent.

    An agent that changes the workspace's own interface -- typically followed by a
    ``mngr start --restart system-services`` -- leaves any open view running the
    pre-change frontend against the restarted backend. A restart that completes
    quickly never trips the system-interface health tracker's STUCK threshold, so
    the tracker's recovery edge -- the other producer of this frame -- never
    fires and nothing rebuilds the view on the agent's behalf. This route is the
    agent's explicit request for that reload.

    Takes no body: the path ``agent_id`` (which the gateway has already authorized)
    is the whole request. It names the *workspace*, so a sub-agent asking for a
    refresh addresses its workspace's primary agent id rather than its own.

    Fire-and-forget by design, mirroring the broadcaster's own contract: a
    workspace with no window open has nothing to refresh, and the agent's caller
    must not fail because the user happens to have the workspace closed. The
    response is ``ok`` either way.
    """
    publisher = get_state().ui_publisher
    if publisher is not None:
        publisher.publish_one_shot(UiWorkspaceRefreshMessage(agent_id=agent_id))
    return OkResponse(ok=True)


# Folder-sync state route


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(AgentFolderSyncsResponse))
def _handle_agent_folder_syncs(agent_id: str) -> AgentFolderSyncsResponse | Response:
    """This desktop's folder syncs with a workspace, on behalf of an agent in it.

    ``agent_id`` may be any agent of the workspace -- a chat, a service's
    ``MNGR_AGENT_ID`` -- and is resolved to the workspace's primary agent, which
    is what every sync is filed under. Answered from this process alone, like
    the Permissions pane's poll it shares its rows with: a running sync reports
    itself through its ``mngr pair`` subprocess, and a stopped one is
    remembered on disk.
    """
    state = get_state()
    backend_resolver = state.backend_resolver
    resolved_id = backend_resolver.resolve_agent_id(AgentId(agent_id))
    if resolved_id not in backend_resolver.list_known_agent_ids():
        return _json_error(f"Unknown agent {agent_id}", 404)
    manager = state.folder_sync_manager
    if manager is None:
        return AgentFolderSyncsResponse(device_id=state.device_id, syncs=())
    workspace_agent_id = workspace_agent_id_for_agent(str(resolved_id), backend_resolver)
    return AgentFolderSyncsResponse(
        device_id=manager.device_id,
        syncs=tuple(
            sync
            for sync in (_agent_folder_sync(row) for row in folder_sync_rows(manager, workspace_agent_id))
            if sync is not None
        ),
    )


def _agent_folder_sync(row: UiFolderSyncRow) -> AgentFolderSync | None:
    """One row of the pane's poll as an agent reads it, or None for a folder never synced."""
    sync = row.sync
    if sync is None:
        return None
    is_counted = sync.bytes_total > 0
    return AgentFolderSync(
        local_path=row.path,
        workspace_path=sync.workspace_path or None,
        activity=sync.activity,
        state=sync.state,
        message=sync.message or None,
        bytes_done=sync.bytes_done if is_counted else None,
        bytes_total=sync.bytes_total if is_counted else None,
        direction=sync.direction,
        conflict=sync.conflict,
    )


# Workspace settings update route


@require_api_or_cookie_auth
@API_SPEC.validate(json=PatchWorkspaceRequest)
def _handle_patch_workspace(agent_id: str) -> Response:
    """Partially update a workspace's settings (color, account association, timezone).

    JSON body may carry any of: ``color`` (a hex string, normalized + written via
    ``mngr label``); ``account_id`` (a string to associate, or ``null`` / empty
    string to disassociate); ``timezone`` (an IANA zone the user chose, or
    ``null`` to follow this computer's zone). Only the keys present in the body
    are applied. Returns 200 with the applied fields (``agent_id`` plus each of
    ``color`` / ``account_id`` / ``timezone`` that was set, with
    ``account_email`` beside an associated account and
    ``is_timezone_chosen_by_user`` beside a timezone).
    """
    parsed_id = AgentId(agent_id)
    # The spectree model validates the (all-optional) body shape; only keys present
    # in the raw body are applied, so an empty body is a no-op.
    body = request.get_json(silent=True, force=True) or {}

    state = get_state()
    backend_resolver = state.backend_resolver
    applied: dict[str, object] = {"agent_id": str(parsed_id)}

    if "color" in body:
        # The colour is a label ``mngr`` writes inside the workspace's machine.
        if is_workspace_too_new(state.workspace_routes_client, parsed_id):
            return make_newer_workspace_response()
        try:
            applied["color"] = workspace_settings.set_workspace_color(
                parsed_id,
                str(body.get("color", "")),
                backend_resolver,
                state.mngr_binary,
                state.mngr_host_dir,
                state.root_concurrency_group,
                state.workspace_color_writes,
                state.session_store,
            )
        except workspace_settings.WorkspaceColorError as exc:
            return _json_error(exc.code, exc.status_code)

    if "account_id" in body:
        account_value = body.get("account_id")
        is_disassociate = account_value is None or (isinstance(account_value, str) and not account_value.strip())
        # Unlinking clears the share materials inside the workspace, which must not be left behind by an unlink.
        if is_disassociate and is_workspace_too_new(state.workspace_routes_client, parsed_id):
            return make_newer_workspace_response()
        try:
            if is_disassociate:
                workspace_settings.disassociate_workspace_account(
                    parsed_id, backend_resolver, state.session_store, state.connection_store, state.imbue_cloud_cli
                )
                applied["account_id"] = None
            else:
                account_id = str(account_value).strip()
                account = workspace_settings.associate_workspace_account(
                    parsed_id, account_id, backend_resolver, state.session_store, state.connection_store
                )
                # Echo the *resolved* id (the input may have been an email) plus the
                # email, so the caller can confirm exactly which account was bound.
                applied["account_id"] = account.user_id
                applied["account_email"] = account.email
        except workspace_settings.WorkspaceAssociationError as exc:
            return _json_error(str(exc), exc.status_code)
        # The workspace now belongs to another account, so its profile snapshot is stale;
        # the next sync pass (kicked here) re-materializes it with the new account's values
        # (spec section 8.2) without holding this request on an exec.
        if state.workspace_profile_writer is not None:
            state.workspace_profile_writer.mark_profile_stale(parsed_id)
            if state.sync_scheduler is not None:
                state.sync_scheduler.kick()

    if "timezone" in body:
        timezone_result = _apply_workspace_timezone_change(parsed_id, body.get("timezone"), state)
        if isinstance(timezone_result, Response):
            return timezone_result
        applied["timezone"] = timezone_result.effective_timezone
        applied["is_timezone_chosen_by_user"] = timezone_result.is_chosen_by_user

    return _json_response(applied)


def _apply_workspace_timezone_change(
    agent_id: AgentId, requested_zone: object, state: DesktopClientState
) -> WorkspaceTimezoneFacts | Response:
    """Set a workspace's zone: a named zone as the user's choice, or (null) this computer's zone as inherited."""
    if agent_id not in state.backend_resolver.list_known_workspace_ids():
        return _json_error(f"Unknown workspace {agent_id}", 404)
    is_chosen_by_user = requested_zone is not None
    zone_name = validate_iana_timezone(requested_zone) if is_chosen_by_user else read_host_timezone()
    if not zone_name:
        return (
            _json_error(f"{requested_zone!r} is not an IANA timezone", 400)
            if is_chosen_by_user
            else _json_error("This computer's timezone could not be determined", 409)
        )
    try:
        return set_workspace_timezone(
            agent_id,
            zone_name,
            is_chosen_by_user,
            state.mngr_caller or get_default_mngr_caller(),
            state.backend_resolver,
        )
    except WorkspaceTimezoneUnknownZoneError as exc:
        return _json_error(str(exc), 400)
    except WorkspaceTimezoneUnreachableError as exc:
        return _json_error(f"{str(exc).rstrip('.')}. Start the workspace, then try again.", 409)
    except WorkspaceTimezoneError as exc:
        return _json_error(str(exc), 502)


@require_api_or_cookie_auth
@API_SPEC.validate(json=AccountKeybindingsPutRequest, resp=json_response_model(AccountKeybindingsResponse))
def _handle_put_account_keybindings(agent_id: str) -> AccountKeybindingsResponse | Response:
    """Save keybindings to the workspace's owning account (spec section 9.2).

    The one account-keyed setting a workspace may change. The body replaces the
    account's stored keybindings whole (a save is a full replica push, so the
    later of two computers' saves wins); every chord must already be in the
    canonical grammar. The push to the connector and the snapshot rewrite ride
    the next sync pass rather than holding this request on the network.
    """
    parsed_id = AgentId(agent_id)
    state = get_state()
    if parsed_id not in state.backend_resolver.list_known_workspace_ids():
        return _json_error(f"Unknown workspace {agent_id}", 404)
    settings_store = state.account_settings_store
    if settings_store is None:
        return _json_error("Account settings storage is unavailable in this configuration", 503)
    body = request.get_json(silent=True, force=True) or {}
    raw_keybindings = body.get("keybindings")
    problem = describe_keybindings_value_problem(raw_keybindings)
    if problem is not None:
        return _json_error(problem, 400)
    # The account comes from the association itself: a workspace with none has no
    # account to write to, and the device pseudo-account would never sync.
    owning_account_id = (
        state.session_store.get_owner_user_id_for_workspace(str(parsed_id))
        if state.session_store is not None
        else None
    )
    if owning_account_id is None:
        return _json_error(f"Workspace {agent_id} is not associated with an account", 409)
    try:
        settings_store.apply_settings_values(owning_account_id, {"keybindings": raw_keybindings})
    except SettingsRecordTooNewError:
        return _json_error(
            f"These settings were saved by a newer version of Imbue Studio "
            f"(format {settings_store.get_stored_settings_format(owning_account_id)}) and can only be changed there",
            409,
        )
    except SettingValueError as e:
        logger.warning("Refused a keybindings save onto a settings record that would not read: {}", e)
        return _json_error(SETTINGS_UNREADABLE_SENTENCE, 409)
    if state.workspace_profile_writer is not None:
        state.workspace_profile_writer.mark_profile_stale(parsed_id)
    if state.sync_scheduler is not None:
        state.sync_scheduler.kick()
    # The front end writes the snapshot into every workspace that serves the profile route, and hears that the
    # account's settings moved from the frame this publishes.
    if state.ui_publisher is not None:
        state.ui_publisher.notify_change()
    applied = resolve_keybindings(load_settings_context(state.minds_config, settings_store, owning_account_id))
    return AccountKeybindingsResponse(account_id=owning_account_id, keybindings=applied)


# Workspace operation dismissal


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(EmptyResponse))
def _handle_dismiss_destroy_operation(operation_id: str) -> EmptyResponse:
    """Dismiss a finished destroy operation card (replaces ``/api/destroying/<id>/dismiss``).

    Removes the on-disk destroy record (the id is the workspace ``AgentId``).
    Idempotent: an unknown id, or a missing data dir, is a no-op. Always 200 ``{}``.
    """
    paths: InstallationPaths | None = get_state().api_v1_paths
    if paths is not None:
        destroying.delete_destroying(AgentId(operation_id), paths)
    return EmptyResponse()


# CreateAttempt-row discard / dismiss routes
#
# These act on pending-create-attempt records (the interrupted / failed rows in the
# workspace list), keyed by create attempt id. Discard is the interrupted row's
# "clean up" action: it destroys the create attempt's leftover half-built host (when
# one exists, found through the create-attempt-id host label) via a detached
# subprocess whose output streams to the create attempt detail page -- the same
# pattern as a workspace destroy -- and deletes the record once the destroy
# reports DONE. Dismiss is the failed row's cheap path: it just deletes the
# record (a create that failed before its machine was made had its host torn
# down by mngr's own create-failure cleanup, and one that failed after it left
# a workspace, which a dismiss keeps).


def _mngr_env_for_create_attempts() -> dict[str, str]:
    env = dict(os.environ)
    env["MNGR_HOST_DIR"] = str(get_state().mngr_host_dir)
    return env


def _notify_workspace_list_changed() -> None:
    """Wake the chrome SSE so a dismissed / discarded row disappears promptly."""
    backend_resolver = get_state().backend_resolver
    if isinstance(backend_resolver, MngrCliBackendResolver):
        backend_resolver.notify_change()


def _cleanup_discarded_create_attempt(create_attempt_id: str, paths: InstallationPaths) -> None:
    """Delete a discarded create attempt's pending record, in-memory twin, and discard dir."""
    agent_creator: AgentCreator | None = get_state().agent_creator
    if agent_creator is not None and agent_creator.pending_create_attempt_store is not None:
        agent_creator.pending_create_attempt_store.delete_record(create_attempt_id)
    if agent_creator is not None:
        agent_creator.forget_create_attempt(CreateAttemptId(create_attempt_id))
    create_attempt_discard.delete_discard(create_attempt_id, paths)
    _notify_workspace_list_changed()


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(OperationHandleResponse, status_code=202))
def _handle_create_attempt_discard(create_attempt_id: str) -> tuple[OperationHandleResponse, int] | Response:
    """Discard a dead (interrupted / failed) create attempt; return an operation handle to poll.

    Destroys the create attempt's leftover half-built host when one exists (looked
    up by the ``create-attempt-id`` host label on the record's provider), streaming
    the destroy output at ``/operations/create-attempt-discard/<id>/logs``; a
    create attempt with no leftover host completes immediately. The pending record
    is deleted only once the discard reports DONE -- a failed destroy keeps
    the row (with the error log) so the discard can be retried.

    A create that failed once ``mngr create`` had made its machine (its record
    names the machine) left a workspace, on any provider, not a leftover. That
    workspace is destroyed as any workspace is: the machine is released, and its
    record is marked destroyed once the machine is gone. The attempt's record is
    deleted at once, so the first status read answers 404, which the page reads
    as done, and the home page shows the workspace's removal from there.
    """
    state = get_state()
    agent_creator: AgentCreator | None = state.agent_creator
    paths: InstallationPaths | None = state.api_v1_paths
    parent_cg = state.root_concurrency_group
    if (
        agent_creator is None
        or agent_creator.pending_create_attempt_store is None
        or paths is None
        or parent_cg is None
    ):
        return _json_error("CreateAttempt management not configured", 501)
    record = agent_creator.pending_create_attempt_store.read_record(create_attempt_id)
    if record is None:
        return _json_error(f"Unknown create attempt {create_attempt_id}", 404)
    if create_attempt_id in agent_creator.live_in_flight_create_attempt_ids():
        return _json_error("This create attempt is still in progress and cannot be discarded.", 409)
    if record.state is PendingCreateAttemptState.DONE:
        # A DONE record means the create finished: the workspace's real host
        # exists (still carrying the create-attempt-id label), so a discard would
        # destroy a healthy workspace. The discovery sweep owns DONE records.
        return _json_error("This create attempt already completed and cannot be discarded.", 409)

    # Idempotent: reuse an already-running discard rather than spawning a second.
    existing = create_attempt_discard.read_discard(create_attempt_id, paths)
    if existing is not None and existing.status is create_attempt_discard.CreateAttemptDiscardStatus.RUNNING:
        return OperationHandleResponse(operation_id=create_attempt_id, kind="create_attempt_discard"), 202

    if record.agent_id is not None and record.host_id is not None:
        refusal = _refusal_to_destroy_a_record_too_new(AgentId(record.agent_id))
        if refusal is not None:
            return refusal
        _start_destroy_of_workspace(
            AgentId(record.agent_id), HostId(record.host_id), record.provider_instance_name or None, paths
        )
        _cleanup_discarded_create_attempt(create_attempt_id, paths)
        return OperationHandleResponse(operation_id=create_attempt_id, kind="create_attempt_discard"), 202

    leftover = None
    if record.provider_instance_name in WORKSPACE_ID_LABELED_PROVIDER_NAMES:
        try:
            hosts = list_provider_hosts(
                parent_cg,
                state.mngr_binary,
                _mngr_env_for_create_attempts(),
                record.provider_instance_name,
                timeout_seconds=_CREATE_ATTEMPT_DISCARD_HOST_LIST_TIMEOUT_SECONDS,
            )
        except MngrCommandError as e:
            return _json_error(f"Could not check for a leftover host: {e}", 502)
        leftover = find_host_by_create_attempt_id_label(hosts, create_attempt_id)
    if leftover is None:
        create_attempt_discard.start_discard_without_host(
            create_attempt_id, paths, "No leftover host to clean up; removing the record."
        )
    else:
        create_attempt_discard.start_discard_of_host(
            create_attempt_id,
            paths,
            host_id=leftover.id,
            provider_name=leftover.provider,
            env=_mngr_env_for_create_attempts(),
            mngr_binary=state.mngr_binary,
        )
    return OperationHandleResponse(operation_id=create_attempt_id, kind="create_attempt_discard"), 202


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(CreateAttemptDiscardStatusResponse))
def _handle_create_attempt_discard_status(operation_id: str) -> CreateAttemptDiscardStatusResponse | Response:
    """Report a create attempt discard's status; a DONE observation also finalizes the cleanup.

    Finalization (deleting the pending record, its in-memory twin, and the
    discard dir) happens on the first status read that sees DONE, so the row
    disappears exactly when the page learns the discard finished. Later reads
    of a finalized discard return 404, which the page treats as done.
    """
    paths: InstallationPaths | None = get_state().api_v1_paths
    if paths is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    record = create_attempt_discard.read_discard(operation_id, paths)
    if record is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    if record.status is create_attempt_discard.CreateAttemptDiscardStatus.DONE:
        _cleanup_discarded_create_attempt(operation_id, paths)
    failure_log = ""
    if record.status is create_attempt_discard.CreateAttemptDiscardStatus.FAILED:
        try:
            failure_log_bytes, _ = create_attempt_discard.read_discard_log_chunk(operation_id, paths, 0)
        except FileNotFoundError:
            logger.debug("Discard {} failed without writing any output", operation_id)
            failure_log_bytes = b""
        failure_log = failure_log_bytes.decode("utf-8", errors="replace")
    return CreateAttemptDiscardStatusResponse(
        operation_id=operation_id,
        kind="create_attempt_discard",
        status=str(record.status),
        is_done=record.status is create_attempt_discard.CreateAttemptDiscardStatus.DONE,
        log=failure_log,
    )


def _stream_create_attempt_discard_logs(create_attempt_id: str, paths: InstallationPaths) -> Iterator[str]:
    """Yield SSE frames tailing a create attempt discard's on-disk log to completion.

    Same shape as the destroy log stream: replays the log from the start,
    tails new content, and ends with ``{"done": true, "status": ...}`` once
    the discard leaves RUNNING (or its record is finalized away).
    """
    shutdown_event = get_state().shutdown_event
    offset = 0
    while not shutdown_event.is_set():
        try:
            content_bytes, offset = create_attempt_discard.read_discard_log_chunk(create_attempt_id, paths, offset)
        except FileNotFoundError:
            content_bytes = b""
        if content_bytes:
            yield _sse({"log": content_bytes.decode("utf-8", errors="replace")})
        record = create_attempt_discard.read_discard(create_attempt_id, paths)
        if record is None:
            # Finalized (or dismissed) while streaming: the record cleanup ran.
            yield _sse({"done": True, "status": str(create_attempt_discard.CreateAttemptDiscardStatus.DONE)})
            return
        if record.status is not create_attempt_discard.CreateAttemptDiscardStatus.RUNNING:
            # Flush any final bytes written between the last read and termination.
            try:
                tail_bytes, offset = create_attempt_discard.read_discard_log_chunk(create_attempt_id, paths, offset)
            except FileNotFoundError:
                tail_bytes = b""
            if tail_bytes:
                yield _sse({"log": tail_bytes.decode("utf-8", errors="replace")})
            yield _sse({"done": True, "status": str(record.status)})
            return
        yield ": keepalive\n\n"
        shutdown_event.wait(timeout=_DESTROY_LOG_POLL_SECONDS)


@require_api_or_cookie_auth
def _handle_create_attempt_discard_logs(operation_id: str) -> Response:
    """Tail a create attempt discard's on-disk log to completion as server-sent events."""
    paths: InstallationPaths | None = get_state().api_v1_paths
    if paths is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    if create_attempt_discard.read_discard(operation_id, paths) is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    return make_streaming_response(
        _stream_create_attempt_discard_logs(operation_id, paths), media_type="text/event-stream", headers=_SSE_HEADERS
    )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(EmptyResponse))
def _handle_dismiss_create_attempt(create_attempt_id: str) -> EmptyResponse | Response:
    """Dismiss a dead create attempt row: delete its record without touching any host.

    The failed row's action. A create that ``mngr create`` failed left no host
    (mngr's own create-failure teardown removed it). One that failed after its
    machine was made left a workspace, with its record, which a dismissal keeps
    and a discard destroys. Refused for a live create attempt. Idempotent: an
    unknown id is a no-op 200.
    """
    agent_creator: AgentCreator | None = get_state().agent_creator
    if agent_creator is not None and create_attempt_id in agent_creator.live_in_flight_create_attempt_ids():
        return _json_error("This create attempt is still in progress and cannot be dismissed.", 409)
    if agent_creator is not None and agent_creator.pending_create_attempt_store is not None:
        agent_creator.pending_create_attempt_store.delete_record(create_attempt_id)
    if agent_creator is not None:
        agent_creator.forget_create_attempt(CreateAttemptId(create_attempt_id))
    paths: InstallationPaths | None = get_state().api_v1_paths
    if paths is not None:
        create_attempt_discard.delete_discard(create_attempt_id, paths)
    _notify_workspace_list_changed()
    return EmptyResponse()


# Machine sharing routes


def _grants_document_from_request(body: MachineSharingRequest) -> SharingGrantsDocument:
    return SharingGrantsDocument(workspace=body.workspace, services=dict(body.services))


def _optional_str(document: dict[str, object], key: str) -> str | None:
    value = document.get(key)
    return value if isinstance(value, str) else None


def _sharing_document_to_response(document: dict[str, object]) -> MachineSharingResponse:
    raw_grants = document.get("grants")
    # None means the grants read did not land (unknown, NOT empty) -- pass it
    # through so the client can refuse to edit an unseen policy.
    grants: SharingGrantsDocument | None
    if raw_grants is None:
        grants = None
    else:
        grants = (
            SharingGrantsDocument.model_validate(raw_grants)
            if isinstance(raw_grants, dict)
            else SharingGrantsDocument()
        )
    grants_synced = document.get("grants_synced")
    return MachineSharingResponse(
        host_id=str(document.get("host_id", "")),
        enabled=bool(document.get("enabled", False)),
        workspace_domain=_optional_str(document, "workspace_domain"),
        url=_optional_str(document, "url"),
        region=_optional_str(document, "region"),
        last_tunnel_login_at=_optional_str(document, "last_tunnel_login_at"),
        cert_not_after=_optional_str(document, "cert_not_after"),
        service_labels=_service_labels(document),
        grants=grants,
        identities=_identities(document),
        grants_synced=grants_synced if isinstance(grants_synced, bool) else None,
        migrated_domain_from=_optional_str(document, "migrated_domain_from"),
        publication_unknown_reason=_optional_str(document, "publication_unknown_reason"),
        invitation_outcomes=_invitation_outcomes(document),
        is_connector_pending=document.get("is_connector_pending") is True,
    )


def _invitation_outcomes(document: dict[str, object]) -> tuple[InvitationOutcomeEntryResponse, ...] | None:
    raw_outcomes = document.get("invitation_outcomes")
    if not isinstance(raw_outcomes, list):
        return None
    return tuple(
        InvitationOutcomeEntryResponse.model_validate(entry) for entry in raw_outcomes if isinstance(entry, dict)
    )


def _identities(document: dict[str, object]) -> dict[str, IdentityRecordResponse]:
    raw_identities = document.get("identities")
    if not isinstance(raw_identities, dict):
        return {}
    return {
        str(user_id): IdentityRecordResponse.model_validate(record)
        for user_id, record in raw_identities.items()
        if isinstance(record, dict)
    }


def _service_labels(document: dict[str, object]) -> dict[str, str]:
    raw_labels = document.get("service_labels")
    if not isinstance(raw_labels, dict):
        return {}
    return {str(name): str(label) for name, label in raw_labels.items() if label}


def _sharing_error_response(exc: SharingError) -> Response:
    """A failed sharing operation's answer (a 502, or a full share quota's 403): its full account and its reason."""
    if isinstance(exc, ShareQuotaExceededError):
        return _share_quota_exceeded_response(exc)
    if exc.reason is SharingFailureReason.NEWER_WORKSPACE:
        return _newer_workspace_sharing_response()
    return _json_response({"error": str(exc), "reason": exc.reason}, status_code=502)


def _newer_workspace_sharing_response() -> Response:
    """The sharing refusal for a workspace too new for this build: the shared 409, with the reason the panel reads."""
    return make_newer_workspace_response(reason=str(SharingFailureReason.NEWER_WORKSPACE))


def _unknown_sharing_workspace_response(workspace_id: str) -> Response:
    return _json_response(
        {"error": f"Unknown workspace {workspace_id}", "reason": SharingFailureReason.WORKSPACE_UNKNOWN},
        status_code=404,
    )


def _sharing_host_for_workspace(workspace_id: str) -> str | None:
    """The current machine of the workspace named by ``workspace_id``, or None.

    Sharing operations act on the workspace but execute against its current
    machine (materials are injected into the container; the connector's
    compat addressing is host-keyed). A legacy host id is accepted as the
    coordinate too, resolving to itself.
    """
    if workspace_id.startswith("host-"):
        return workspace_id
    try:
        parsed_id = AgentId(workspace_id)
    except InvalidRandomIdError:
        return None
    info = get_state().backend_resolver.get_agent_display_info(parsed_id)
    if info is None or not str(info.host_id).startswith("host-"):
        return None
    return str(info.host_id)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(MachineSharingResponse))
def _handle_workspace_sharing_get(workspace_id: str) -> MachineSharingResponse | Response:
    """Return the workspace's sharing document: status + the grants in force."""
    host_id = _sharing_host_for_workspace(workspace_id)
    if host_id is None:
        return _unknown_sharing_workspace_response(workspace_id)
    return _machine_sharing_get_core(host_id)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(MachineSharingResponse))
def _handle_workspace_sharing_local_get(workspace_id: str) -> MachineSharingResponse | Response:
    """Return the workspace's sharing document as far as it can be told without Imbue Cloud.

    What the share panel draws from while the full read, which waits on the
    connector, is still out.
    """
    host_id = _sharing_host_for_workspace(workspace_id)
    if host_id is None:
        return _unknown_sharing_workspace_response(workspace_id)
    state = get_state()
    try:
        document = get_local_sharing(
            host_id,
            state.backend_resolver,
            state.imbue_cloud_cli,
            state.session_store,
            state.identity_cache,
            state.workspace_routes_client,
            state.share_state_reader,
        )
    except SharingError as exc:
        return _sharing_error_response(exc)
    return _sharing_document_to_response(document)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(MachineSharingResponse))
def _handle_workspace_sharing_put(workspace_id: str) -> MachineSharingResponse | Response:
    """Publish a workspace: give it an address on the internet. No body; it admits nobody by itself."""
    host_id = _sharing_host_for_workspace(workspace_id)
    if host_id is None:
        return _unknown_sharing_workspace_response(workspace_id)
    return _publish_workspace_core(host_id)


@require_api_or_cookie_auth
@API_SPEC.validate(json=WorkspaceGrantsRequest, resp=json_response_model(MachineSharingResponse))
def _handle_workspace_sharing_grants_put(workspace_id: str) -> MachineSharingResponse | Response:
    """Replace a workspace's grants document, published or not. Body: ``{"grants": <document>}``."""
    host_id = _sharing_host_for_workspace(workspace_id)
    if host_id is None:
        return _unknown_sharing_workspace_response(workspace_id)
    # The envelope is validated by the spectree model on the route; only the
    # document it carries is read out here.
    grants = SharingGrantsDocument.model_validate((request.get_json(silent=True, force=True) or {}).get("grants"))
    return _save_grants_core(host_id, grants)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(MachineSharingResponse))
def _handle_workspace_sharing_delete(workspace_id: str) -> MachineSharingResponse | Response:
    """Unpublish a workspace (revokes the relay token; live visitors are cut). The grant list is kept."""
    host_id = _sharing_host_for_workspace(workspace_id)
    if host_id is None:
        return _unknown_sharing_workspace_response(workspace_id)
    return _unpublish_workspace_core(host_id)


def _is_sharing_coordinate(workspace_id: str) -> bool:
    """Whether ``workspace_id`` names a workspace as the share panel knows it: its id, or its host's legacy one."""
    try:
        if workspace_id.startswith(f"{HostId.PREFIX}-"):
            HostId(workspace_id)
        else:
            AgentId(workspace_id)
    except InvalidRandomIdError:
        return False
    return True


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(SavedShareLinkResponse))
def _handle_workspace_sharing_saved_link_get(workspace_id: str) -> SavedShareLinkResponse | Response:
    """The share link this computer last saw the workspace's share confirmed at; null when it keeps none.

    Answered from this computer alone, without the workspace or Imbue Cloud, so the share panel can draw the
    link at once while its read of the share is still out.
    """
    if not _is_sharing_coordinate(workspace_id):
        return _unknown_sharing_workspace_response(workspace_id)
    store = get_state().saved_share_link_store
    return SavedShareLinkResponse(link=store.read(workspace_id) if store is not None else None)


@require_api_or_cookie_auth
@API_SPEC.validate(json=SavedShareLinkRequest, resp=json_response_model(SavedShareLinkResponse))
def _handle_workspace_sharing_saved_link_put(workspace_id: str) -> SavedShareLinkResponse | Response:
    """Keep a share link for the workspace, or forget the kept one. Body: ``{"link": <link> | null}``."""
    if not _is_sharing_coordinate(workspace_id):
        return _unknown_sharing_workspace_response(workspace_id)
    store = get_state().saved_share_link_store
    if store is None:
        return _json_response({"error": "This app keeps no share links"}, status_code=503)
    body = SavedShareLinkRequest.model_validate(request.get_json(silent=True, force=True) or {})
    try:
        store.write(workspace_id, body.link)
    except SavedShareLinkStoreError as exc:
        logger.warning("Could not keep the share link for workspace {}: {}", workspace_id, exc)
        return _json_response({"error": str(exc)}, status_code=500)
    return SavedShareLinkResponse(link=body.link)


def _email_not_verified_response(exc: ImbueCloudEmailNotVerifiedCliError) -> Response:
    """The 409 for a send the connector refused until the account's email is verified."""
    return _json_response({"error": "email_not_verified", "message": str(exc), "email": exc.email}, status_code=409)


@require_api_or_cookie_auth
@API_SPEC.validate(json=InviteGranteeRequest, resp=json_response_model(InvitationResultResponse))
def _handle_workspace_sharing_invite(workspace_id: str) -> InvitationResultResponse | Response:
    """Invite one grant's grantee; answers the granter-visible outcome, or 409 with the connector's refusal code."""
    host_id = _sharing_host_for_workspace(workspace_id)
    if host_id is None:
        return _unknown_sharing_workspace_response(workspace_id)
    body = InviteGranteeRequest.model_validate(request.get_json(silent=True, force=True) or {})
    if (body.user_id is None) == (body.email is None):
        return _json_error("Exactly one of user_id and email is required", 400)
    state = get_state()
    try:
        with state.machine_sharing_locks.get_lock(host_id):
            result = invite_grantee_for_workspace(host_id, body.user_id, body.email, body.app, state.backend_resolver)
    except ImbueCloudShareRefusedCliError as exc:
        return _json_response({"error": exc.code, "message": str(exc)}, status_code=409)
    except ImbueCloudEmailNotVerifiedCliError as exc:
        return _email_not_verified_response(exc)
    except SharingError as exc:
        return _sharing_error_response(exc)
    return InvitationResultResponse(outcome=result.outcome, invited_at=result.invited_at)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(InvitationOutcomesResponse))
def _handle_workspace_sharing_invitation_outcomes(workspace_id: str) -> InvitationOutcomesResponse | Response:
    """What the granter may learn about each open user or email grant: invited, could not invite, or joined."""
    host_id = _sharing_host_for_workspace(workspace_id)
    if host_id is None:
        return _unknown_sharing_workspace_response(workspace_id)
    state = get_state()
    try:
        entries = list_invitation_outcomes_for_workspace(host_id, state.backend_resolver)
    except ImbueCloudShareRefusedCliError as exc:
        return _json_response({"error": exc.code, "message": str(exc)}, status_code=409)
    except SharingError as exc:
        return _sharing_error_response(exc)
    return InvitationOutcomesResponse(
        outcomes=tuple(
            InvitationOutcomeEntryResponse(
                kind=entry.kind,
                value=entry.value,
                app=entry.app,
                outcome=entry.outcome,
                invited_at=entry.invited_at,
                joined_at=entry.joined_at,
                last_visited_at=entry.last_visited_at,
            )
            for entry in entries
        )
    )


@require_api_or_cookie_auth
@API_SPEC.validate(json=MobileAccessLinkRequest, resp=json_response_model(MobileAccessLinkResponse))
def _handle_workspace_sharing_mobile_access_link(workspace_id: str) -> MobileAccessLinkResponse | Response:
    """Email the signed-in account the link to its own published workspace, or to one app of it; answers how the request ended."""
    host_id = _sharing_host_for_workspace(workspace_id)
    if host_id is None:
        return _unknown_sharing_workspace_response(workspace_id)
    body = MobileAccessLinkRequest.model_validate(request.get_json(silent=True, force=True) or {})
    state = get_state()
    try:
        with state.machine_sharing_locks.get_lock(host_id):
            result = send_mobile_access_link_for_workspace(host_id, body.app, state.backend_resolver)
    except ImbueCloudShareRefusedCliError as exc:
        return _json_response({"error": exc.code, "message": str(exc)}, status_code=409)
    except ImbueCloudEmailNotVerifiedCliError as exc:
        return _email_not_verified_response(exc)
    except SharingError as exc:
        return _sharing_error_response(exc)
    return MobileAccessLinkResponse(
        outcome=result.outcome, recipient_email=result.recipient_email, sent_at=result.sent_at
    )


# Visiting agents (specs/studio-agent-access/spec.md): outside coding agents
# invited into one workspace. Everything is decided and kept inside the
# workspace by its agent-access CLI; these routes run it over mngr exec with
# the signed-in account as the granter.


VISITING_AGENT_SHARE_NOT_SET_UP_MESSAGE: Final[str] = (
    "The workspace is published, but its share is not set up inside it, so an agent could not reach it. "
    "Turn sharing off and on again, then invite the agent."
)


def _visiting_agents_mngr_caller() -> MngrCaller:
    state = get_state()
    return state.mngr_caller if state.mngr_caller is not None else get_default_mngr_caller()


def _visiting_agents_failure(exc: VisitingAgentsError) -> Response:
    """The response for a CLI run that failed for a reason other than a refusal."""
    if isinstance(exc, VisitingAgentsUnsupportedError):
        return _sharing_refusal_response(str(exc), SharingFailureReason.AGENTS_UNSUPPORTED, 409)
    return _json_error(str(exc), 502)


def _sharing_refusal_response(message: str, reason: SharingFailureReason, status_code: int) -> Response:
    """A sharing refusal: its full account, and the reason the share panel or page words its own sentence from."""
    return _json_response({"error": message, "reason": reason}, status_code=status_code)


def _visiting_agent_entry(agent: VisitingAgent) -> VisitingAgentEntryResponse:
    return VisitingAgentEntryResponse.model_validate(agent, from_attributes=True)


def _visiting_agent_pending_invite(invite: PendingVisitingAgentInvite) -> VisitingAgentPendingInviteResponse:
    return VisitingAgentPendingInviteResponse.model_validate(invite, from_attributes=True)


def _visiting_agents_workspace(workspace_id: str) -> tuple[str, AgentId] | Response:
    """The ``(host id, agent id)`` a visiting-agent route acts on, or the 404 for a coordinate nothing resolves.

    The coordinate is the workspace id or, as for every sharing route, a legacy
    ``host-<hex>`` id; the CLI runs through the machine's agent either way.
    """
    host_id = _sharing_host_for_workspace(workspace_id)
    if host_id is None:
        return _unknown_sharing_workspace_response(workspace_id)
    state = get_state()
    try:
        agent_id = resolve_agent_for_host(state.backend_resolver, host_id, state.session_store)
    except SharingError as exc:
        return _sharing_refusal_response(str(exc), exc.reason, 404)
    # Every visiting-agent route runs the workspace's own CLI inside it.
    if is_workspace_too_new(state.workspace_routes_client, agent_id):
        return _newer_workspace_sharing_response()
    return host_id, agent_id


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(VisitingAgentsResponse))
def _handle_workspace_visiting_agents_get(workspace_id: str) -> VisitingAgentsResponse | Response:
    """List the workspace's visiting agents, as its agent-access CLI reports them."""
    resolved = _visiting_agents_workspace(workspace_id)
    if isinstance(resolved, Response):
        return resolved
    _, parsed_id = resolved
    try:
        listing = list_visiting_agents(
            build_agent_address(parsed_id, get_state().backend_resolver), _visiting_agents_mngr_caller()
        )
    except VisitingAgentsError as exc:
        return _visiting_agents_failure(exc)
    return VisitingAgentsResponse(
        agents=tuple(_visiting_agent_entry(agent) for agent in listing.agents), operations=listing.operations
    )


@require_api_or_cookie_auth
@API_SPEC.validate(json=VisitingAgentInviteRequest, resp=json_response_model(VisitingAgentInviteResponse))
def _handle_workspace_visiting_agents_invite(workspace_id: str) -> VisitingAgentInviteResponse | Response:
    """Mint a one-time code for a visiting agent, publishing the workspace first when it is not published.

    The granter is the account associated with the workspace; publishing needs
    one too, so a workspace with no account is refused rather than invited into.
    """
    resolved = _visiting_agents_workspace(workspace_id)
    if isinstance(resolved, Response):
        return resolved
    host_id, parsed_id = resolved
    state = get_state()
    owner = owner_account_for_workspace(state.session_store, parsed_id)
    if owner is None:
        return _sharing_refusal_response(
            "This workspace is not associated with a signed-in account, so nobody can invite an agent",
            SharingFailureReason.NOT_LINKED,
            409,
        )
    body = VisitingAgentInviteRequest.model_validate(request.get_json(silent=True, force=True) or {})

    # Publishing admits nobody by itself; it is what makes the workspace reachable for the agent to join.
    if get_active_share(host_id, state.backend_resolver, state.imbue_cloud_cli, state.session_store) is None:
        published = _publish_workspace_core(host_id)
        if isinstance(published, Response):
            return published

    try:
        invite = mint_visiting_agent_invite(
            build_agent_address(parsed_id, state.backend_resolver),
            _visiting_agents_mngr_caller(),
            granter_user_id=str(owner.user_id),
            scope=body.scope,
            expires_in_days=body.expires_in_days,
            name_hint=body.name_hint,
        )
    except VisitingAgentsRefusedError as exc:
        return _sharing_refusal_response(str(exc), SharingFailureReason.AGENT_INVITE_REFUSED, 400)
    except VisitingAgentsError as exc:
        return _visiting_agents_failure(exc)
    # The connector can hold a share whose materials never reached the workspace
    # (the create landed, the injection did not); the CLI then has no auth origin
    # to put in the instructions, and publishing again is a no-op for that share.
    if not invite.is_published:
        return _sharing_refusal_response(
            VISITING_AGENT_SHARE_NOT_SET_UP_MESSAGE, SharingFailureReason.SHARE_NOT_SET_UP, 502
        )
    return VisitingAgentInviteResponse(
        invite_id=invite.invite_id,
        code=invite.code,
        expires_at=invite.expires_at,
        scope=invite.scope if isinstance(invite.scope, str) else list(invite.scope),
        auth_origin=invite.auth_origin,
        instructions=invite.instructions,
    )


def _visiting_agents_owner_workspace(workspace_id: str) -> tuple[AgentId, str] | Response:
    """The ``(agent id, owner's user id)`` a route that acts as the workspace's owner needs, or its refusal."""
    resolved = _visiting_agents_workspace(workspace_id)
    if isinstance(resolved, Response):
        return resolved
    _, parsed_id = resolved
    owner = owner_account_for_workspace(get_state().session_store, parsed_id)
    if owner is None:
        return _sharing_refusal_response(
            "This workspace is not associated with a signed-in account", SharingFailureReason.NOT_LINKED, 409
        )
    return parsed_id, str(owner.user_id)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(VisitingAgentPendingInvitesResponse))
def _handle_workspace_visiting_agent_invites_get(workspace_id: str) -> VisitingAgentPendingInvitesResponse | Response:
    """List the invites still waiting to be joined with, as the workspace's agent-access CLI reports them.

    Offered for a workspace whose agent list names ``invites.read``.
    """
    resolved = _visiting_agents_workspace(workspace_id)
    if isinstance(resolved, Response):
        return resolved
    _, parsed_id = resolved
    try:
        invites = list_visiting_agent_invites(
            build_agent_address(parsed_id, get_state().backend_resolver), _visiting_agents_mngr_caller()
        )
    except VisitingAgentsError as exc:
        return _visiting_agents_failure(exc)
    return VisitingAgentPendingInvitesResponse(
        invites=tuple(_visiting_agent_pending_invite(invite) for invite in invites)
    )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(VisitingAgentInviteCancelResponse))
def _handle_workspace_visiting_agent_invite_delete(
    workspace_id: str, invite_id: str
) -> VisitingAgentInviteCancelResponse | Response:
    """Cancel one waiting invite as the workspace's owner, so its code no longer joins.

    Offered for a workspace whose agent list names ``invites.cancel``.
    """
    resolved = _visiting_agents_owner_workspace(workspace_id)
    if isinstance(resolved, Response):
        return resolved
    parsed_id, owner_user_id = resolved
    if not is_visiting_agent_invite_id(invite_id):
        return _json_error(f"Not a visiting agent invite id: {invite_id}", 400)
    try:
        cancelled = cancel_visiting_agent_invite(
            build_agent_address(parsed_id, get_state().backend_resolver),
            _visiting_agents_mngr_caller(),
            invite_id=invite_id,
            canceller_user_id=owner_user_id,
        )
    except VisitingAgentsRefusedError as exc:
        return _sharing_refusal_response(str(exc), SharingFailureReason.AGENT_INVITE_GONE, 404)
    except VisitingAgentsError as exc:
        return _visiting_agents_failure(exc)
    return VisitingAgentInviteCancelResponse(cancelled=cancelled)


@require_api_or_cookie_auth
@API_SPEC.validate(json=VisitingAgentEditRequest, resp=json_response_model(VisitingAgentEditResponse))
def _handle_workspace_visiting_agent_patch(workspace_id: str, agent_id: str) -> VisitingAgentEditResponse | Response:
    """Add apps to and remove apps from a visiting agent that has named apps, as the workspace's owner.

    The agent keeps its access token, and the change holds from its next
    request. Removing its last app removes the agent. An agent with the whole
    workspace is refused: it can only be revoked. Offered for a workspace whose
    agent list names ``grants.apps.write``.
    """
    resolved = _visiting_agents_owner_workspace(workspace_id)
    if isinstance(resolved, Response):
        return resolved
    parsed_id, owner_user_id = resolved
    if not is_visiting_agent_id(agent_id):
        return _json_error(f"Not a visiting agent id: {agent_id}", 400)
    body = VisitingAgentEditRequest.model_validate(request.get_json(silent=True, force=True) or {})
    try:
        edited = edit_visiting_agent_apps(
            build_agent_address(parsed_id, get_state().backend_resolver),
            _visiting_agents_mngr_caller(),
            agent_id=agent_id,
            editor_user_id=owner_user_id,
            add_apps=body.add_apps,
            remove_apps=body.remove_apps,
        )
    except VisitingAgentsRefusedError as exc:
        return _sharing_refusal_response(str(exc), SharingFailureReason.AGENT_EDIT_REFUSED, 409)
    except VisitingAgentsError as exc:
        return _visiting_agents_failure(exc)
    return VisitingAgentEditResponse(
        agent=None if edited.agent is None else _visiting_agent_entry(edited.agent), revoked=edited.revoked
    )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(VisitingAgentRevokeResponse))
def _handle_workspace_visiting_agent_delete(
    workspace_id: str, agent_id: str
) -> VisitingAgentRevokeResponse | Response:
    """Revoke one visiting agent as the workspace's owner (the owner may revoke any)."""
    resolved = _visiting_agents_owner_workspace(workspace_id)
    if isinstance(resolved, Response):
        return resolved
    parsed_id, owner_user_id = resolved
    if not is_visiting_agent_id(agent_id):
        return _json_error(f"Not a visiting agent id: {agent_id}", 400)
    try:
        revoked = revoke_visiting_agent(
            build_agent_address(parsed_id, get_state().backend_resolver),
            _visiting_agents_mngr_caller(),
            agent_id=agent_id,
            revoker_user_id=owner_user_id,
        )
    except VisitingAgentsRefusedError as exc:
        return _sharing_refusal_response(str(exc), SharingFailureReason.AGENT_GONE, 404)
    except VisitingAgentsError as exc:
        return _visiting_agents_failure(exc)
    return VisitingAgentRevokeResponse(revoked=revoked)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(SharingReadinessResponse))
def _handle_workspace_sharing_readiness(workspace_id: str) -> SharingReadinessResponse | Response:
    """Probe whether the workspace's shared hostname is live end to end yet."""
    host_id = _sharing_host_for_workspace(workspace_id)
    if host_id is None:
        return _unknown_sharing_workspace_response(workspace_id)
    return _machine_sharing_readiness_core(host_id)


def _machine_sharing_get_core(host_id: str) -> MachineSharingResponse | Response:
    state = get_state()
    try:
        # Serialized with the writes: a read that repairs a stale-domain share
        # rotates the relay token and rewrites share.env exactly like an enable.
        lock_asked_at = time.monotonic()
        with state.machine_sharing_locks.get_lock(host_id):
            logger.debug(
                "Waited {:.1f}s for the sharing lock of {} before reading its sharing document",
                time.monotonic() - lock_asked_at,
                host_id,
            )
            document = get_sharing(
                host_id,
                state.backend_resolver,
                state.imbue_cloud_cli,
                state.session_store,
                state.identity_cache,
                state.client_env_config,
                state.forward_identity,
                state.machine_operator,
                state.workspace_routes_client,
                state.share_state_reader,
                None,
            )
    except SharingError as exc:
        # A failed repair may still have moved the share on the connector, so
        # the readiness poll must not keep serving the old domain from its cache.
        state.invalidate_sharing_caches(host_id)
        return _sharing_error_response(exc)
    if document.get("migrated_domain_from") is not None:
        state.invalidate_sharing_caches(host_id)
    return _sharing_document_to_response(document)


# CLEANUP: retire the host-keyed /machines/<host_id>/sharing routes below once
# nothing constructs them (the SPA ships with this server and already calls the
# workspace-keyed routes; only external API-token scripts could still use these).
@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(MachineSharingResponse))
def _handle_machine_sharing_get(host_id: str) -> MachineSharingResponse | Response:
    """Return the machine's sharing document: status + the grants in force (compat shim)."""
    return _machine_sharing_get_core(host_id)


def _publish_workspace_core(host_id: str) -> MachineSharingResponse | Response:
    state = get_state()
    try:
        # Serialized per machine: the desktop-side JS only serializes writes
        # within one pane, so two panes/windows acting on one machine would
        # otherwise interleave.
        with state.machine_sharing_locks.get_lock(host_id):
            try:
                document = publish_workspace(host_id=host_id, backend_resolver=state.backend_resolver)
            finally:
                # The share state may have changed even on failure (the
                # connector create can succeed before the injection fails), so
                # the readiness poll must not keep serving a stale lookup.
                state.invalidate_sharing_caches(host_id)
    except SharingError as exc:
        return _sharing_error_response(exc)
    return _sharing_document_to_response(document)


def _share_quota_exceeded_response(exc: ShareQuotaExceededError) -> Response:
    """The publish refusal a full share quota earns: 403 with the code the share panel links from.

    The remedy is on the shared-workspaces page (a leaked share holds the
    slot), so the body names it rather than inviting a retry.
    """
    body: dict[str, object] = {
        "error": str(exc),
        "reason": exc.reason,
        "code": "quota_exceeded",
        "shared_workspaces_path": SHARED_WORKSPACES_PAGE_PATH,
    }
    if exc.limit is not None:
        body["limit"] = exc.limit
    if exc.current is not None:
        body["current"] = exc.current
    return _json_response(body, status_code=403)


def _save_grants_core(host_id: str, grants: SharingGrantsDocument) -> MachineSharingResponse | Response:
    state = get_state()
    try:
        # Serialized per machine, like the publish.
        with state.machine_sharing_locks.get_lock(host_id):
            document = save_grants(host_id=host_id, grants=grants, backend_resolver=state.backend_resolver)
    except GrantsRefusedError as exc:
        return _grant_refusal_response(exc.refusals)
    except SharingError as exc:
        return _sharing_error_response(exc)
    return _sharing_document_to_response(document)


def _grant_refusal_response(refusals: Sequence[GrantRefusal]) -> Response:
    """The body naming every entry a grants save refused.

    400 rather than 422: spectree reserves 422 for its own request-schema
    validation errors, and this is a value the schema cannot express.
    """
    return _json_response(
        {"error": "grant_refused", "refusals": [refusal.model_dump(mode="json") for refusal in refusals]},
        status_code=400,
    )


def _machine_sharing_put_core(host_id: str) -> MachineSharingResponse | Response:
    """The compat shim's old contract: one operation that publishes and stores one document."""
    body = MachineSharingRequest.model_validate(request.get_json(silent=True, force=True) or {})
    grants = _grants_document_from_request(body)
    state = get_state()
    try:
        with state.machine_sharing_locks.get_lock(host_id):
            try:
                document = publish_workspace_with_grants(
                    host_id=host_id, grants=grants, backend_resolver=state.backend_resolver
                )
            finally:
                # The share state may have changed even on failure (the
                # connector create can succeed before the injection fails), so
                # the readiness poll must not keep serving a stale lookup.
                state.invalidate_sharing_caches(host_id)
    except GrantsRefusedError as exc:
        return _grant_refusal_response(exc.refusals)
    except SharingError as exc:
        return _sharing_error_response(exc)
    return _sharing_document_to_response(document)


@require_api_or_cookie_auth
@API_SPEC.validate(json=MachineSharingRequest, resp=json_response_model(MachineSharingResponse))
def _handle_machine_sharing_put(host_id: str) -> MachineSharingResponse | Response:
    """Publish a machine and save the grants document in the body (compat shim)."""
    return _machine_sharing_put_core(host_id)


def _unpublish_workspace_core(host_id: str) -> MachineSharingResponse | Response:
    state = get_state()
    try:
        # Same per-machine serialization as the publish: an unpublish racing a
        # grants write must not interleave with its materials removal.
        with state.machine_sharing_locks.get_lock(host_id):
            try:
                state_after_clear = unpublish_workspace(
                    host_id,
                    state.backend_resolver,
                    state.imbue_cloud_cli,
                    state.session_store,
                    state.forward_identity,
                    state.machine_operator,
                    state.workspace_routes_client,
                    state.share_state_reader,
                )
                # The grants document outlives the publication, so the reply
                # carries it: the panel keeps showing the list while off.
                document = get_sharing(
                    host_id,
                    state.backend_resolver,
                    state.imbue_cloud_cli,
                    state.session_store,
                    state.identity_cache,
                    state.client_env_config,
                    state.forward_identity,
                    state.machine_operator,
                    state.workspace_routes_client,
                    state.share_state_reader,
                    state_after_clear,
                )
            finally:
                state.invalidate_sharing_caches(host_id)
    except SharingError as exc:
        return _sharing_error_response(exc)
    return _sharing_document_to_response(document)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(MachineSharingResponse))
def _handle_machine_sharing_delete(host_id: str) -> MachineSharingResponse | Response:
    """Unpublish a machine (revokes the relay token; live visitors are cut) (compat shim)."""
    return _unpublish_workspace_core(host_id)


def _machine_sharing_readiness_core(host_id: str) -> SharingReadinessResponse:
    """Probe whether the workspace's shared hostname is live end to end yet.

    The domain to probe comes from the connector's share record for this
    machine, never from caller input. Besides the end-to-end ``ready`` bit,
    the response carries the connector's per-step provisioning signals
    (certificate issuance, tunnel liveness stamp) so the UI can show which
    step a still-provisioning share is on, and the current origin label per
    share target, from which the UI builds every link.
    """
    state = get_state()
    with get_profiler().span("sharing.readiness", host_id=host_id, is_ready=False) as span:
        http_client = state.http_client
        if http_client is None:
            return SharingReadinessResponse(ready=False)
        # Only the connector-side share status is needed here (the full sharing
        # document would also exec into the workspace for grants each poll), and
        # it rides the short-TTL cache: the poll fires every ~2 seconds while the
        # only per-tick question -- is the hostname live yet? -- is answered by
        # the TLS probe below, not by re-running a multi-second `shares status`
        # subprocess for a domain that never changes.
        span.add_args(is_share_cached=state.active_share_cache.get(host_id) is not None)
        share = get_active_share_cached(
            host_id, state.backend_resolver, state.imbue_cloud_cli, state.session_store, state.active_share_cache
        )
        if share is None or not share.workspace_domain:
            return SharingReadinessResponse(ready=False)
        # Probe the shell's routable label origin, not the bare machine domain
        # (which does not route on a share). Not-ready until the shell label is known.
        service_labels = resolve_share_target_labels_for_host(state.backend_resolver, state.session_store, host_id)
        shell_label = service_labels.get(WHOLE_MACHINE_SERVICE)
        probe_host = f"{shell_label}.{share.workspace_domain}" if shell_label else None
        is_ready = probe_host is not None and probe_share_readiness(http_client, probe_host)
        span.add_args(is_ready=is_ready)
        # The labels ride every poll so a share panel opened before the workspace's
        # registrations reached this client learns them without re-fetching anything.
        if is_ready:
            return SharingReadinessResponse(
                ready=True,
                cert_not_after=share.cert_not_after,
                last_tunnel_login_at=share.last_tunnel_login_at,
                service_labels=service_labels,
            )
        # Not live yet: ask the workspace's own gateway how the bring-up is going,
        # so a failing or halted provisioning is explained instead of spinning.
        span.add_args(is_gateway_cached=state.gateway_status_cache.get(host_id) is not None)
        gateway_status = get_share_gateway_status_cached(
            host_id,
            state.backend_resolver,
            state.imbue_cloud_cli,
            state.session_store,
            state.gateway_status_cache,
            state.workspace_routes_client,
        )
        return SharingReadinessResponse(
            ready=False,
            cert_not_after=share.cert_not_after,
            last_tunnel_login_at=share.last_tunnel_login_at,
            service_labels=service_labels,
            gateway_state=gateway_status.state if gateway_status is not None else None,
            gateway_error=(gateway_status.last_error or None) if gateway_status is not None else None,
            gateway_is_support_needed=gateway_status.is_support_needed if gateway_status is not None else None,
            gateway_failed_attempt_count=(
                int(gateway_status.failed_attempt_count) if gateway_status is not None else None
            ),
            gateway_next_retry_at=gateway_status.next_retry_at if gateway_status is not None else None,
        )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(SharingReadinessResponse))
def _handle_machine_sharing_readiness(host_id: str) -> SharingReadinessResponse:
    """Probe whether the machine's shared hostname is live end to end yet (compat shim)."""
    return _machine_sharing_readiness_core(host_id)


# Desktop namespace routes (cookie-or-bearer; no agent verb)
#
# These manage install-scoped app state (provider config, host/state-container
# lifecycle). They mint no ``minds-workspaces`` verb, so agents are blocked at
# the gateway (deny-all baseline) while the desktop UI reaches them by cookie.


def _cloud_account_summary(view: ConnectionView) -> CloudAccountSummary:
    """Build the wire model for one connection."""
    backend = connection_backend_from_name(view.backend)
    return CloudAccountSummary(
        name=view.instance_name,
        alias=view.alias,
        backend=view.backend,
        region=view.region,
        identifier=view.identifier,
        owner_user_id=view.owner_user_id,
        is_region_pinned=backend is not None and is_region_pinned_for_backend(backend),
        credential_source=view.credential_source,
    )


def _masked_identifier(value: str) -> str:
    """A display-safe hint for a key-like identifier: its ends, never the middle."""
    return f"{value[:4]}…{value[-4:]}" if len(value) >= 12 else value


class _ParsedConnectionRequest(FrozenModel):
    """The typed half of a cloud-connection registration body, after the per-backend checks."""

    backend: ConnectionBackend
    region: str
    identifier: str
    # None for a local-profile connection, whose block names a login instead of carrying keys.
    credentials: ConnectionCredentials | None
    credential_source: ConnectionCredentialSource = ConnectionCredentialSource.PASTED
    # The placement fields a local-profile connection carries (aws_profile; the Azure
    # tenant_id and subscription_id; modal_profile), empty for pasted keys.
    profile_placement: dict[str, str] = Field(default_factory=dict)
    modal_user_id: str | None = None


def _parse_credential_source(
    body: Mapping[str, Any], backend: ConnectionBackend
) -> ConnectionCredentialSource | Response:
    """The body's credential source (pasted when absent); 400 for an unknown one or a backend without a local form."""
    raw = body.get("credential_source")
    if raw is None or str(raw).strip() == "":
        return ConnectionCredentialSource.PASTED
    source = credential_source_from_name(str(raw).strip())
    if source is None:
        supported = ", ".join(credential_source_name(candidate) for candidate in ConnectionCredentialSource)
        return _json_field_error(f"Credential source {raw!r} is not supported ({supported}).", "credential_source")
    if source is ConnectionCredentialSource.LOCAL_PROFILE and not is_local_profile_supported_for_backend(backend):
        return _json_field_error(
            f"A {mngr_backend_name(backend)} connection cannot use a local profile; paste its credentials.",
            "credential_source",
        )
    return source


def _parse_aws_profile_request(body: Mapping[str, Any], region: str) -> _ParsedConnectionRequest | Response:
    aws_profile = str(body.get("aws_profile", "")).strip()
    if not aws_profile:
        return _json_field_error("The name of an AWS profile from ~/.aws/config is required.", "aws_profile")
    return _ParsedConnectionRequest(
        backend=ConnectionBackend.AWS,
        region=region,
        identifier=f"profile {aws_profile}",
        credentials=None,
        credential_source=ConnectionCredentialSource.LOCAL_PROFILE,
        profile_placement={"aws_profile": aws_profile},
    )


def _parse_azure_cli_login_request(body: Mapping[str, Any], region: str) -> _ParsedConnectionRequest | Response:
    subscription_id = str(body.get("azure_subscription_id", "")).strip()
    tenant_id = str(body.get("azure_tenant_id", "")).strip()
    if not (subscription_id and tenant_id):
        return _json_field_error(
            "The subscription id and tenant id of the az login to use are both required.", "azure_subscription_id"
        )
    return _ParsedConnectionRequest(
        backend=ConnectionBackend.AZURE,
        region=region,
        identifier=f"subscription {_masked_identifier(subscription_id)}",
        credentials=None,
        credential_source=ConnectionCredentialSource.LOCAL_PROFILE,
        profile_placement={"tenant_id": tenant_id, "subscription_id": subscription_id},
    )


def _parse_modal_user_id(body: Mapping[str, Any]) -> str | None | Response:
    """The body's optional ``modal_user_id`` (the Modal environment), None when absent; a 400 for a malformed one."""
    raw_modal_user_id = body.get("modal_user_id")
    modal_user_id = str(raw_modal_user_id).strip() if raw_modal_user_id is not None else ""
    if modal_user_id and MODAL_USER_ID_RE.match(modal_user_id) is None:
        return _json_field_error(
            "modal_user_id must be 1-48 characters of letters, digits, '_' or '-', starting with a letter or digit.",
            "modal_user_id",
        )
    return modal_user_id or None


def _parse_modal_profile_request(body: Mapping[str, Any]) -> _ParsedConnectionRequest | Response:
    modal_profile = str(body.get("modal_profile", "")).strip()
    if not modal_profile:
        return _json_field_error("The name of a Modal profile from ~/.modal.toml is required.", "modal_profile")
    modal_user_id = _parse_modal_user_id(body)
    if isinstance(modal_user_id, Response):
        return modal_user_id
    return _ParsedConnectionRequest(
        backend=ConnectionBackend.MODAL,
        region="",
        identifier=f"profile {modal_profile}",
        credentials=None,
        credential_source=ConnectionCredentialSource.LOCAL_PROFILE,
        profile_placement={"modal_profile": modal_profile},
        modal_user_id=modal_user_id,
    )


def _parse_connection_backend(raw_backend: object) -> ConnectionBackend | Response:
    """The body's backend as the typed enum; a 400 response on ``backend`` for any other value."""
    backend_name = str(raw_backend if raw_backend is not None else "").strip().lower()
    backend = connection_backend_from_name(backend_name)
    if backend is None:
        supported = ", ".join(mngr_backend_name(supported_backend) for supported_backend in ConnectionBackend)
        return _json_field_error(f"Backend {backend_name!r} is not supported ({supported}).", "backend")
    return backend


def _parse_aws_connection_request(body: Mapping[str, Any], region: str) -> _ParsedConnectionRequest | Response:
    access_key_id = str(body.get("aws_access_key_id", "")).strip()
    secret_access_key = str(body.get("aws_secret_access_key", "")).strip()
    if not access_key_id or not secret_access_key:
        return _json_field_error("An AWS access key id and secret access key are required.", "aws_access_key_id")
    return _ParsedConnectionRequest(
        backend=ConnectionBackend.AWS,
        region=region,
        identifier=_masked_identifier(access_key_id),
        credentials=ConnectionCredentials(
            aws_access_key_id=access_key_id, aws_secret_access_key=SecretStr(secret_access_key)
        ),
    )


def _parse_gcp_connection_request(body: Mapping[str, Any], region: str) -> _ParsedConnectionRequest | Response:
    key_json = str(body.get("gcp_service_account_key_json", "")).strip()
    if not key_json:
        return _json_field_error("The service-account key JSON is required.", "gcp_service_account_key_json")
    # Cheap structural check so an obviously-wrong paste (an API key, an
    # OAuth client blob) fails here rather than mid-prepare.
    try:
        key_info = json.loads(key_json)
    except json.JSONDecodeError as e:
        logger.warning("Rejected pasted GCP key: not valid JSON: {}", e)
        return _json_field_error(
            "That is not valid JSON. Paste the full contents of the downloaded key file.",
            "gcp_service_account_key_json",
        )
    if not isinstance(key_info, dict) or key_info.get("type") != "service_account":
        return _json_field_error(
            "That JSON is not a service-account key (expected 'type': 'service_account').",
            "gcp_service_account_key_json",
        )
    return _ParsedConnectionRequest(
        backend=ConnectionBackend.GCP,
        region=region,
        identifier=str(key_info.get("client_email", "")),
        credentials=ConnectionCredentials(service_account_key_json=SecretStr(key_json)),
    )


def _parse_azure_connection_request(body: Mapping[str, Any], region: str) -> _ParsedConnectionRequest | Response:
    subscription_id = str(body.get("azure_subscription_id", "")).strip()
    tenant_id = str(body.get("azure_tenant_id", "")).strip()
    client_id = str(body.get("azure_client_id", "")).strip()
    client_secret = str(body.get("azure_client_secret", "")).strip()
    if not (subscription_id and tenant_id and client_id and client_secret):
        return _json_field_error(
            "Subscription id, tenant id, client id, and client secret are all required.",
            "azure_subscription_id",
        )
    return _ParsedConnectionRequest(
        backend=ConnectionBackend.AZURE,
        region=region,
        identifier=client_id,
        credentials=ConnectionCredentials(
            subscription_id=subscription_id,
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=SecretStr(client_secret),
        ),
    )


def _parse_modal_connection_request(body: Mapping[str, Any]) -> _ParsedConnectionRequest | Response:
    token_id = str(body.get("modal_token_id", "")).strip()
    token_secret = str(body.get("modal_token_secret", "")).strip()
    if not token_id or not token_secret:
        return _json_field_error("A Modal token id and token secret are required.", "modal_token_id")
    modal_user_id = _parse_modal_user_id(body)
    if isinstance(modal_user_id, Response):
        return modal_user_id
    return _ParsedConnectionRequest(
        backend=ConnectionBackend.MODAL,
        region="",
        identifier=_masked_identifier(token_id),
        credentials=ConnectionCredentials(token_id=token_id, token_secret=SecretStr(token_secret)),
        modal_user_id=modal_user_id,
    )


def _parse_connection_request(body: Mapping[str, Any]) -> _ParsedConnectionRequest | Response:
    """Validate the per-backend placement and credential fields; a 400 response names the offending field."""
    backend = _parse_connection_backend(body.get("backend"))
    if isinstance(backend, Response):
        return backend
    region = str(body.get("region", "")).strip()
    if is_region_pinned_for_backend(backend) and not region:
        return _json_field_error("A region (or zone) is required.", "region")
    return _parse_connection_credentials(backend, body, region)


def _parse_connection_credentials(
    backend: ConnectionBackend, body: Mapping[str, Any], region: str
) -> _ParsedConnectionRequest | Response:
    """Validate the backend's credential fields (pasted keys, or the local login named); a 400 names the offending field."""
    source = _parse_credential_source(body, backend)
    if isinstance(source, Response):
        return source
    if source is ConnectionCredentialSource.LOCAL_PROFILE:
        match backend:
            case ConnectionBackend.AWS:
                return _parse_aws_profile_request(body, region)
            case ConnectionBackend.AZURE:
                return _parse_azure_cli_login_request(body, region)
            case ConnectionBackend.MODAL:
                return _parse_modal_profile_request(body)
            case ConnectionBackend.GCP:
                return _json_field_error("A gcp connection cannot use a local profile.", "credential_source")
            case _ as unreachable:
                assert_never(unreachable)
    match backend:
        case ConnectionBackend.AWS:
            return _parse_aws_connection_request(body, region)
        case ConnectionBackend.GCP:
            return _parse_gcp_connection_request(body, region)
        case ConnectionBackend.AZURE:
            return _parse_azure_connection_request(body, region)
        case ConnectionBackend.MODAL:
            return _parse_modal_connection_request(body)
        case _ as unreachable:
            assert_never(unreachable)


def _placement_for_connection(parsed: _ParsedConnectionRequest, connection_id: ConnectionId) -> dict[str, Any]:
    """The backend's placement defaults for the connection metadata, in the shape the materializer reads back.

    A local-profile connection's login (``aws_profile``, the Azure ``tenant_id``
    and ``subscription_id``, ``modal_profile``) rides the placement, since it is
    not a secret and a locked device must still be able to render it.
    """
    match parsed.backend:
        case ConnectionBackend.AWS:
            return AwsPlacement(
                default_region=parsed.region,
                default_instance_type=DEFAULT_AWS_INSTANCE_TYPE,
                aws_profile=parsed.profile_placement.get("aws_profile"),
            ).model_dump(exclude_none=True)
        case ConnectionBackend.GCP:
            # GCE is zonal: the form's "region" value for GCP is a zone.
            return GcpPlacement(default_zone=parsed.region, default_machine_type=DEFAULT_GCP_MACHINE_TYPE).model_dump()
        case ConnectionBackend.AZURE:
            # Azure's scaffolding (resource group / vnet / NSG) is region-locked,
            # so each connection is pinned to its region for life and gets its
            # own resource group, minted once from the connection id.
            return AzurePlacement(
                default_region=parsed.region,
                default_vm_size=DEFAULT_AZURE_VM_SIZE,
                resource_group=azure_resource_group_for_connection(connection_id, parsed.region),
                tenant_id=parsed.profile_placement.get("tenant_id"),
                subscription_id=parsed.profile_placement.get("subscription_id"),
            ).model_dump(exclude_none=True)
        case ConnectionBackend.MODAL:
            return ModalPlacement(
                user_id=parsed.modal_user_id, modal_profile=parsed.profile_placement.get("modal_profile")
            ).model_dump(exclude_none=True)
        case _ as unreachable:
            assert_never(unreachable)


# The placement keys that name a local-profile connection's login, per backend; an
# update that switches credential source swaps exactly these and keeps the rest.
_PROFILE_PLACEMENT_KEYS_BY_BACKEND: Final[Mapping[ConnectionBackend, tuple[str, ...]]] = {
    ConnectionBackend.AWS: ("aws_profile",),
    ConnectionBackend.GCP: (),
    ConnectionBackend.AZURE: ("tenant_id", "subscription_id"),
    ConnectionBackend.MODAL: ("modal_profile",),
}


@pure
def _updated_placement(existing_placement: Mapping[str, Any], parsed: _ParsedConnectionRequest) -> dict[str, Any]:
    """The connection's placement after an update: the pinned fields as they were, the login fields as the body names them."""
    placement = {
        key: value
        for key, value in existing_placement.items()
        if key not in _PROFILE_PLACEMENT_KEYS_BY_BACKEND[parsed.backend]
    }
    placement.update(parsed.profile_placement)
    return placement


# The ``code`` values the connection routes answer with, so the add-connection
# modal can tell the failures apart (their statuses alone are ambiguous).
CONNECTION_ERROR_CODE_MASTER_PASSWORD_REQUIRED: Final[str] = "master_password_required"
CONNECTION_ERROR_CODE_CONNECTION_IN_USE: Final[str] = "connection_in_use"
CONNECTION_ERROR_CODE_REMOVED_ELSEWHERE: Final[str] = "connection_removed_elsewhere"
CONNECTION_ERROR_CODE_CONNECTION_TOO_NEW: Final[str] = "connection_too_new"
CONNECTION_ERROR_CODE_CREDENTIALS_REJECTED: Final[str] = "credentials_rejected"
CONNECTION_ERROR_CODE_SYNC_FAILED: Final[str] = "sync_failed"
CONNECTION_ERROR_CODE_ACCOUNT_LISTING_FAILED: Final[str] = "account_listing_failed"

CREATE_IN_FLIGHT_ON_CONNECTION_MESSAGE: Final[str] = (
    "A workspace is still being created on this connection; wait for it to finish."
)
UPDATE_IN_FLIGHT_ON_CONNECTION_MESSAGE: Final[str] = (
    "This connection's credentials are being updated; wait for the update to finish."
)
REGISTRATION_IN_FLIGHT_ON_CONNECTION_MESSAGE: Final[str] = (
    "This connection's credentials are still being validated; wait for the setup to finish."
)

_ACCOUNT_LISTING_FAILED_MESSAGE: Final[str] = (
    "Could not read the signed-in accounts to set up the connection; try again."
)


def _connection_still_hosts_workspaces_message(workspace_count: int) -> str:
    """The 409 message for a removal refused because workspaces still run on the connection."""
    if workspace_count == 1:
        return "A workspace is still on this connection. Remove it first, then try again."
    return f"{workspace_count} workspaces are still on this connection. Remove them first, then try again."


def _running_connection_operation_message(registry: ConnectionOperationRegistry, instance_name: str) -> str | None:
    """The 409 message for a registration or update still running on the connection, or None when none is.

    The row exists from the moment the add or update route answered 202, and
    its worker still has to read it back, settle it, or roll it back: a removal
    or a second update meanwhile would be undone by that.
    """
    operation = registry.get(instance_name)
    if operation is None or operation.status is not ConnectionOperationStatus.RUNNING:
        return None
    if operation.kind is ConnectionOperationKind.ADD:
        return REGISTRATION_IN_FLIGHT_ON_CONNECTION_MESSAGE
    return UPDATE_IN_FLIGHT_ON_CONNECTION_MESSAGE


def _resolve_connection_owner(raw_owner: object) -> tuple[str, str | None] | Response:
    """``(owner user id, account email)`` for a registration body's ``owner``; the local profile has no email.

    The owner is always named: the window adding the connection passes its own
    account, and there is no install-wide default to fall back on.
    """
    owner_user_id = str(raw_owner).strip() if raw_owner is not None else ""
    if owner_user_id == LOCAL_PROFILE_USER_ID:
        return LOCAL_PROFILE_USER_ID, None
    if not owner_user_id:
        return _json_field_error(
            "Name the account that owns this connection, or add it to the local account (owner 'local').", "owner"
        )
    state = get_state()
    session = state.session_store.get_session(owner_user_id) if state.session_store is not None else None
    if session is None and state.session_store is not None and state.session_store.is_last_identity_read_failed:
        # A failed listing reads like no accounts; answering "signed out" would blame the user.
        return _json_error(_ACCOUNT_LISTING_FAILED_MESSAGE, 503, CONNECTION_ERROR_CODE_ACCOUNT_LISTING_FAILED)
    if session is None:
        return _json_field_error(f"Unknown or signed-out account {owner_user_id!r}.", "owner")
    return owner_user_id, str(session.email)


def _discard_connection(
    connection_store: ConnectionStore,
    owner_user_id: str,
    account_email: str | None,
    connection_id: ConnectionId,
    *,
    is_push_attempted: bool,
    materializer: ProviderSettingsMaterializer | None,
) -> None:
    """Drop a half-registered connection and its provider block again (see ``ConnectionStore.remove_connection``)."""
    connection_store.remove_connection(
        owner_user_id, account_email, str(connection_id), is_push_attempted=is_push_attempted
    )
    _materialize_with(materializer)


def _configured_connection_store() -> ConnectionStore | Response:
    """The connection store, or a 503 unless connections, the materializer, and the session store are all wired."""
    state = get_state()
    if state.connection_store is None or state.provider_materializer is None or state.session_store is None:
        return _json_error("Cloud connections are not configured in this app instance.", 503)
    return state.connection_store


def _materialize_provider_settings() -> ProviderMaterializationOutcome:
    """Re-derive the provider blocks; SKIPPED when nothing was written (stores not wired, or the account listing failed)."""
    return _materialize_with(get_state().provider_materializer)


def _materialize_with(materializer: ProviderSettingsMaterializer | None) -> ProviderMaterializationOutcome:
    """``_materialize_provider_settings`` for a worker thread, which holds no request context to read the state from."""
    if materializer is None:
        return ProviderMaterializationOutcome.SKIPPED
    return materializer.materialize()


def _validate_connection_credentials(
    parsed: _ParsedConnectionRequest,
    instance_name: str,
    parent_cg: ConcurrencyGroup | None,
    on_output: OutputCallback,
    tracker: OperationProgressTracker,
) -> None:
    """The first privileged call against the pasted credentials; raises ``MngrCommandError`` when they are unusable.

    The VPS clouds run their ``prepare`` (security group + state bucket) against
    the freshly-written instance; Modal has no prepare, so one listing on the
    instance stands in (a bad token fails it as not authorized). Every line the
    command prints goes to ``on_output``, which is how the dialog shows what the
    cloud is doing while the user waits, and the prepare's own progress stream
    drives ``tracker``, which is how the dialog's bar moves.
    """
    on_progress = TrackerEventSink(tracker=tracker)
    match parsed.backend:
        case ConnectionBackend.AWS:
            run_mngr_aws_prepare(
                parsed.region,
                provider_name=instance_name,
                on_output=on_output,
                parent_cg=parent_cg,
                on_progress=on_progress,
            )
        case ConnectionBackend.GCP | ConnectionBackend.AZURE:
            # gcp/azure prepare read placement + credentials from the connection
            # block itself, so only --provider is passed.
            run_mngr_provider_prepare(
                mngr_backend_name(parsed.backend),
                instance_name,
                on_output=on_output,
                parent_cg=parent_cg,
                on_progress=on_progress,
            )
        case ConnectionBackend.MODAL:
            # Modal's check is one listing, so it is the one step of its bar.
            modal_check = ProgressStep(step_id=MODAL_CHECK_STEP, label="Checking the token with Modal")
            tracker.announce_plan([modal_check], None)
            tracker.start_step(str(modal_check.step_id), modal_check.label, None, None)
            run_mngr_modal_connection_check(instance_name, on_output=on_output, parent_cg=parent_cg)
            tracker.complete_step(str(modal_check.step_id))
        case _ as unreachable:
            assert_never(unreachable)


# mngr's prefix for a warning on stderr. A validation command's warnings are about how the provider is
# configured (the SSH range it opens), never about why the cloud refused the credentials.
_MNGR_WARNING_LINE_PREFIX: Final[str] = "WARNING:"
# AWS answering that the access key pair is not one it knows.
_AWS_KEYS_NOT_ACCEPTED_PATTERN: Final[re.Pattern[str]] = re.compile(r"VPS API error 401: AuthFailure:")
# A cloud answering that the credentials lack a permission the setup needs, as GCP words it.
_MISSING_PERMISSION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"VPS API error 403: .*Required '(?P<permission>[^']+)' permission"
)


@pure
def _credentials_rejected_message(
    backend: ConnectionBackend,
    credential_source: ConnectionCredentialSource,
    # What the failed validation command reported: its description, then what it printed.
    command_failure: str,
) -> str:
    """What the dialog says when the cloud refused a connection's credentials, closing on nothing having been saved.

    A refusal this app recognizes gets a sentence that says what to do about it;
    any other keeps the command's own words. Neither carries the command's
    warnings, which the app's log keeps with the rest of what it printed.
    """
    failure = "\n".join(
        line for line in command_failure.splitlines() if not line.startswith(_MNGR_WARNING_LINE_PREFIX)
    )
    missing_permission = _MISSING_PERMISSION_PATTERN.search(failure)
    if (
        backend is ConnectionBackend.AWS
        and credential_source is ConnectionCredentialSource.PASTED
        and _AWS_KEYS_NOT_ACCEPTED_PATTERN.search(failure) is not None
    ):
        return (
            "AWS didn't accept these keys. Check the access key ID and the secret access key, then try again."
            "\n\nNothing was saved."
        )
    elif missing_permission is not None:
        return (
            f"These credentials can't set up {connection_backend_label(backend)} for Imbue Studio: they lack the "
            f"{missing_permission['permission']} permission. Grant it, or ask an administrator to run "
            f"`mngr {mngr_backend_name(backend)} prepare` once, then try again."
            "\n\nNothing was saved."
        )
    else:
        return f"Account setup failed: {failure}\n\nNothing was saved; fix the keys or permissions and try again."


@pure
def _credentials_rejected_failure(
    parsed: _ParsedConnectionRequest, exc: MngrCommandError
) -> ConnectionOperationFailure:
    """The outcome of a registration or update whose validation command failed."""
    return ConnectionOperationFailure(
        status_code=502,
        error=_credentials_rejected_message(parsed.backend, parsed.credential_source, str(exc)),
        code=CONNECTION_ERROR_CODE_CREDENTIALS_REJECTED,
    )


class _StderrOnlyOutput(MutableModel):
    """An output callback that forwards stderr lines only: the subprocess's stdout is machine output, not narrative."""

    sink: CreateAttemptLogSink = Field(frozen=True, description="The operation log the stderr lines land in")

    def __call__(self, line: str, is_stdout: bool) -> None:
        if not is_stdout:
            make_log_callback(self.sink)(line, is_stdout)


def _connection_log_callback(sink: CreateAttemptLogSink) -> OutputCallback:
    """The credential check's stderr, line by line, into the operation's log.

    Its stdout is machine protocol, not log: a prepare runs with ``--format
    jsonl``, so stdout carries its progress events (consumed upstream, where they
    drive the bar) and its terminal ``prepared`` or ``error`` record, and Modal's
    check prints a JSON listing. What mngr says about the work as it goes is
    logged to stderr, and that is what the dialog shows.
    """
    return _StderrOnlyOutput(sink=sink)


class _ConnectionWorkerFailureHandler(MutableModel):
    """Callable ``on_failure`` hook for a connection worker: a crash still ends the operation the dialog polls.

    The worker's own ``finally`` has already rolled the connection back and
    ended its log by the time this runs; the crash itself is logged by the
    thread machinery, so this only records the outcome.
    """

    registry: ConnectionOperationRegistry = Field(frozen=True, description="Where the operation is marked failed")
    operation_id: str = Field(frozen=True, description="The connection instance the worker was registering")
    verb: str = Field(frozen=True, description="'set up' or 'update', as the message reads")

    def __call__(self, exc: BaseException) -> None:
        self.registry.finish_failed(
            self.operation_id,
            ConnectionOperationFailure(status_code=500, error=f"Could not {self.verb} the connection: {exc}"),
        )


def _connection_summary_by_id(connection_store: ConnectionStore, connection_id: str) -> CloudAccountSummary | None:
    """The wire model of a connection just written, or None when it cannot be read back."""
    found = connection_store.find_active_connection(connection_id)
    if found is None:
        return None
    view = connection_store.view_for(*found)
    return None if view is None else _cloud_account_summary(view)


def _spawn_connection_worker(
    registry: ConnectionOperationRegistry,
    operation_id: str,
    concurrency_group: ConcurrencyGroup,
    target: Callable[..., None],
    kwargs: Mapping[str, object],
    verb: str,
) -> bool:
    """Start the operation's worker; a spawn that fails (a group shutting down) ends the operation as failed."""
    try:
        start_mngr_thread(
            concurrency_group=concurrency_group,
            target=target,
            kwargs=dict(kwargs),
            name=f"connection-{operation_id}",
            daemon=True,
            # The worker reports its outcome into the registry (its failure
            # handler covers a crash), so it must not poison the app's root group.
            is_checked=False,
            on_failure=_ConnectionWorkerFailureHandler(registry=registry, operation_id=operation_id, verb=verb),
        )
    except (ConcurrencyGroupError, ConcurrencyExceptionGroup, RuntimeError) as exc:
        logger.opt(exception=exc).error("Could not start the worker for connection operation {}", operation_id)
        registry.finish_failed(
            operation_id, ConnectionOperationFailure(status_code=503, error="Could not start the connection setup.")
        )
        return False
    return True


def _run_connection_registration(
    *,
    registry: ConnectionOperationRegistry,
    sink: CreateAttemptLogSink,
    connection_store: ConnectionStore,
    materializer: ProviderSettingsMaterializer | None,
    parent_cg: ConcurrencyGroup | None,
    parsed: _ParsedConnectionRequest,
    owner_user_id: str,
    account_email: str | None,
    connection_id: ConnectionId,
    instance_name: str,
) -> None:
    """The add route's work after its row and block exist: validate, push, read back; roll back on any failure.

    The row and its credential block must not outlive a registration that did
    not complete, whatever stopped it: the provider's own refusal (unusable
    credentials or permissions; keeping the block would make every `mngr list`
    fan out to it) or anything else (a closed concurrency group, no runnable
    mngr, a crashed push). The refusals and a failed push get their own codes;
    anything unexpected propagates to the thread's failure handler, which ends
    the operation the dialog is waiting on as a plain failure. The outcome is
    recorded only once the rollback is complete: the dialog (and the providers
    panel it returns to) must never read a finished operation while the row it
    discards is still on disk.
    """
    summary: CloudAccountSummary | None = None
    failure: ConnectionOperationFailure | None = None
    is_push_attempted = False
    try:
        try:
            _validate_connection_credentials(
                parsed,
                instance_name,
                parent_cg,
                _connection_log_callback(sink),
                registry.progress_tracker(instance_name),
            )
        except MngrCommandError as exc:
            logger.warning("Rejected a connection's credentials: {}", exc)
            failure = _credentials_rejected_failure(parsed, exc)
            return
        if account_email is not None:
            # Adding a synced connection requires connectivity, like associate.
            is_push_attempted = True
            try:
                connection_store.push_connection(owner_user_id, account_email, str(connection_id))
            except ConnectionRequiresMasterPasswordError as exc:
                failure = ConnectionOperationFailure(
                    status_code=409, error=str(exc), code=CONNECTION_ERROR_CODE_MASTER_PASSWORD_REQUIRED
                )
                return
            except WorkspaceSyncError as exc:
                logger.warning("Could not push a connection document to the account: {}", exc)
                failure = ConnectionOperationFailure(
                    status_code=502,
                    error=f"Could not sync the connection to your account: {exc}",
                    code=CONNECTION_ERROR_CODE_SYNC_FAILED,
                )
                return
        summary = _connection_summary_by_id(connection_store, str(connection_id))
        if summary is None:
            failure = ConnectionOperationFailure(
                status_code=500, error="The connection was set up but could not be read back."
            )
    finally:
        try:
            if summary is None:
                # A push that failed may still have reached the connector.
                _discard_connection(
                    connection_store,
                    owner_user_id,
                    account_email,
                    connection_id,
                    is_push_attempted=is_push_attempted,
                    materializer=materializer,
                )
        finally:
            sink.put(LOG_SENTINEL)
        if summary is not None:
            registry.finish_done(instance_name, summary)
        elif failure is not None:
            registry.finish_failed(instance_name, failure)
        else:
            # Something unexpected raised: the thread's failure handler records
            # it once the exception leaves this frame.
            logger.debug("Leaving the outcome of connection operation {} to the failure handler", instance_name)


@require_api_or_cookie_auth
@API_SPEC.validate(json=CloudAccountCreateRequest, resp=json_response_model(OperationHandleResponse, status_code=202))
def _handle_create_cloud_account() -> tuple[OperationHandleResponse, int] | Response:
    """Register a cloud connection: store it, materialize its block, then validate and push on a worker.

    ``owner`` picks the account the connection syncs under (or ``local`` for
    this device only; default: the default account). The refusals that need no
    cloud call (a bad body, an unknown owner, a locked account) answer at once;
    once the row and its block exist the route answers 202 with the instance
    name as the operation id, and the validation (the first privileged call
    against the pasted keys, streamed through the operation's log) and the push
    finish on a worker. A failure there removes the connection again, so a bad
    key never leaves a half-registered connection behind; the status route
    says what the cloud refused.
    """
    connection_store = _configured_connection_store()
    if isinstance(connection_store, Response):
        return connection_store
    body = request.get_json(silent=True, force=True) or {}
    alias = str(body.get("alias", "")).strip()
    if not alias:
        return _json_field_error("An alias is required.", "alias")
    parsed = _parse_connection_request(body)
    if isinstance(parsed, Response):
        return parsed
    owner = _resolve_connection_owner(body.get("owner"))
    if isinstance(owner, Response):
        return owner
    owner_user_id, account_email = owner
    if parsed.modal_user_id is not None and owner_user_id != LOCAL_PROFILE_USER_ID:
        # A synced connection must derive the same environment on every device
        # from its id; a named namespace is the evals harness's device-only need.
        return _json_field_error("modal_user_id is for this-device-only connections", "modal_user_id")

    connection_id = ConnectionId.generate()
    try:
        connection_store.add_connection(
            owner_user_id=owner_user_id,
            connection_id=connection_id,
            backend=parsed.backend,
            alias=alias,
            identifier=parsed.identifier,
            placement=_placement_for_connection(parsed, connection_id),
            credentials=parsed.credentials,
            credential_source=parsed.credential_source,
        )
    except ConnectionRequiresMasterPasswordError as exc:
        return _json_error(str(exc), 409, CONNECTION_ERROR_CODE_MASTER_PASSWORD_REQUIRED)
    if _materialize_provider_settings() is ProviderMaterializationOutcome.SKIPPED:
        # Without the block the validation below could only fail with an
        # unknown-provider error that blames the credentials; the row was never
        # pushed, so dropping it is local.
        connection_store.remove_connection(owner_user_id, account_email, str(connection_id))
        return _json_error(_ACCOUNT_LISTING_FAILED_MESSAGE, 503, CONNECTION_ERROR_CODE_ACCOUNT_LISTING_FAILED)
    state = get_state()
    instance_name = provider_instance_name_for_connection(parsed.backend, connection_id)
    worker_group = state.root_concurrency_group
    if worker_group is None:
        _discard_connection(
            connection_store,
            owner_user_id,
            account_email,
            connection_id,
            is_push_attempted=False,
            materializer=state.provider_materializer,
        )
        return _json_error("Cloud connections are not configured in this app instance.", 503)
    registry = state.connection_operations
    try:
        sink = registry.begin(instance_name, ConnectionOperationKind.ADD, mngr_backend_name(parsed.backend))
    except ConnectionOperationInProgressError as exc:
        # A fresh id never collides; this guards the registry's own invariant.
        _discard_connection(
            connection_store,
            owner_user_id,
            account_email,
            connection_id,
            is_push_attempted=False,
            materializer=state.provider_materializer,
        )
        return _json_error(str(exc), 409, CONNECTION_ERROR_CODE_CONNECTION_IN_USE)
    agent_creator: AgentCreator | None = state.agent_creator
    is_started = _spawn_connection_worker(
        registry,
        instance_name,
        worker_group,
        _run_connection_registration,
        {
            "registry": registry,
            "sink": sink,
            "connection_store": connection_store,
            "materializer": state.provider_materializer,
            "parent_cg": agent_creator.root_concurrency_group if agent_creator is not None else None,
            "parsed": parsed,
            "owner_user_id": owner_user_id,
            "account_email": account_email,
            "connection_id": connection_id,
            "instance_name": instance_name,
        },
        verb="set up",
    )
    if not is_started:
        sink.put(LOG_SENTINEL)
        _discard_connection(
            connection_store,
            owner_user_id,
            account_email,
            connection_id,
            is_push_attempted=False,
            materializer=state.provider_materializer,
        )
        return _json_error("Could not start the connection setup.", 503)
    return OperationHandleResponse(operation_id=instance_name, kind=ConnectionOperationKind.ADD.wire_kind), 202


def _settle_connection_update(
    connection_store: ConnectionStore,
    owner_user_id: str,
    connection_id: str,
    *,
    is_updated: bool,
    materializer: ProviderSettingsMaterializer | None,
) -> None:
    """End an in-place update: keep the new row, or put the previous one back; the blocks follow either way.

    A row that is gone was dropped by its account's signout (the one writer
    that does not refuse a row mid-update): there is nothing to settle, and the
    signout already materialized the blocks without it.
    """
    try:
        if is_updated:
            connection_store.clear_validation_rollback(owner_user_id, connection_id)
        else:
            connection_store.restore_validation_rollback(owner_user_id, connection_id)
    except ConnectionNotFoundError:
        logger.warning(
            "Connection {} of owner {} vanished while its credentials were being validated (its account signed out)",
            connection_id,
            owner_user_id[:8],
        )
    _materialize_with(materializer)


def _run_connection_update(
    *,
    registry: ConnectionOperationRegistry,
    sink: CreateAttemptLogSink,
    connection_store: ConnectionStore,
    materializer: ProviderSettingsMaterializer | None,
    parent_cg: ConcurrencyGroup | None,
    parsed: _ParsedConnectionRequest,
    owner_user_id: str,
    account_email: str | None,
    connection_id: str,
    instance_name: str,
) -> None:
    """The update route's work after the new row and block exist: validate, push, settle; any failure restores.

    As in the add worker, the outcome reaches the registry only once the row
    is settled (the new credentials kept, or the previous ones restored), so a
    status read never precedes the rollback it reports.
    """
    is_updated = False
    failure: ConnectionOperationFailure | None = None
    try:
        try:
            _validate_connection_credentials(
                parsed,
                instance_name,
                parent_cg,
                _connection_log_callback(sink),
                registry.progress_tracker(instance_name),
            )
        except MngrCommandError as exc:
            logger.warning("Rejected a connection's credentials: {}", exc)
            failure = _credentials_rejected_failure(parsed, exc)
            return
        if account_email is not None:
            try:
                connection_store.push_connection(owner_user_id, account_email, connection_id)
            except ConnectionRemovedElsewhereError as exc:
                failure = ConnectionOperationFailure(
                    status_code=409, error=f"{exc}.", code=CONNECTION_ERROR_CODE_REMOVED_ELSEWHERE
                )
                return
            except ConnectionNotFoundError:
                # The account signed out here meanwhile and its replica went with it.
                failure = ConnectionOperationFailure(status_code=409, error=CONNECTION_GONE_DURING_UPDATE_MESSAGE)
                return
            except ConnectionRequiresMasterPasswordError as exc:
                failure = ConnectionOperationFailure(
                    status_code=409, error=str(exc), code=CONNECTION_ERROR_CODE_MASTER_PASSWORD_REQUIRED
                )
                return
            except WorkspaceSyncError as exc:
                logger.warning("Could not push a connection document to the account: {}", exc)
                failure = ConnectionOperationFailure(
                    status_code=502,
                    error=f"Could not sync the connection to your account: {exc}",
                    code=CONNECTION_ERROR_CODE_SYNC_FAILED,
                )
                return
        is_updated = True
    finally:
        try:
            _settle_connection_update(
                connection_store, owner_user_id, connection_id, is_updated=is_updated, materializer=materializer
            )
        finally:
            sink.put(LOG_SENTINEL)
        if is_updated:
            summary = _connection_summary_by_id(connection_store, connection_id)
            if summary is None:
                registry.finish_failed(
                    instance_name,
                    ConnectionOperationFailure(status_code=409, error=CONNECTION_GONE_DURING_UPDATE_MESSAGE),
                )
            else:
                registry.finish_done(instance_name, summary)
        elif failure is not None:
            registry.finish_failed(instance_name, failure)
        else:
            logger.debug("Leaving the outcome of connection operation {} to the failure handler", instance_name)


CONNECTION_GONE_DURING_UPDATE_MESSAGE: Final[str] = (
    "This connection is no longer on this device: its account signed out while the new credentials were being "
    "validated."
)


@require_api_or_cookie_auth
@API_SPEC.validate(json=CloudAccountUpdateRequest, resp=json_response_model(OperationHandleResponse, status_code=202))
def _handle_update_cloud_account(account_name: str) -> tuple[OperationHandleResponse, int] | Response:
    """Replace a connection's credentials (and alias) in place, keeping its id, instance, owner, and placement.

    Mirrors the add route: the new row is stored with the previous one as its
    rollback and the block is re-materialized at once; then the route answers
    202 and a worker validates the credentials the way the add route does and
    pushes an account owner's document. A validation or push failure restores
    the previous row; so does a removal that landed on another device
    meanwhile (409 on the status route).
    """
    connection_store = _configured_connection_store()
    if isinstance(connection_store, Response):
        return connection_store
    found = connection_store.find_active_connection_by_instance_name(account_name)
    if found is None:
        return _json_error(f"Unknown cloud account {account_name!r}.", 404)
    owner_user_id, record = found
    view = connection_store.view_for(owner_user_id, record)
    if view is None:
        return _json_error(f"Unknown cloud account {account_name!r}.", 404)
    body = request.get_json(silent=True, force=True) or {}
    backend = _parse_connection_backend(body.get("backend"))
    if isinstance(backend, Response):
        return backend
    if mngr_backend_name(backend) != view.backend:
        return _json_field_error(
            f"This connection is a {view.backend} connection; its backend cannot be changed.", "backend"
        )
    raw_alias = body.get("alias")
    alias = (view.alias if raw_alias is None else str(raw_alias)).strip()
    if not alias:
        return _json_field_error("An alias is required.", "alias")
    # The pinned backends keep the placement the connection was added with, so
    # the region the validation runs against is the connection's own.
    parsed = _parse_connection_credentials(backend, body, view.region)
    if isinstance(parsed, Response):
        return parsed
    state = get_state()
    account_email = (
        state.session_store.get_account_email(owner_user_id)
        if state.session_store is not None and owner_user_id != LOCAL_PROFILE_USER_ID
        else None
    )
    if owner_user_id != LOCAL_PROFILE_USER_ID and account_email is None:
        return _json_error(f"The account owning {account_name!r} is not signed in here.", 409)
    registry = state.connection_operations
    in_flight_message = _running_connection_operation_message(registry, account_name)
    if in_flight_message is not None:
        return _json_error(in_flight_message, 409, CONNECTION_ERROR_CODE_CONNECTION_IN_USE)

    try:
        connection_store.update_connection(
            owner_user_id,
            record.doc_id,
            alias=alias,
            identifier=parsed.identifier,
            credentials=parsed.credentials,
            credential_source=parsed.credential_source,
            placement=_updated_placement(view.placement, parsed),
        )
    except ConnectionRequiresMasterPasswordError as exc:
        return _json_error(str(exc), 409, CONNECTION_ERROR_CODE_MASTER_PASSWORD_REQUIRED)
    except ConnectionUpdateInProgressError:
        return _json_error(UPDATE_IN_FLIGHT_ON_CONNECTION_MESSAGE, 409, CONNECTION_ERROR_CODE_CONNECTION_IN_USE)
    except ConnectionTooNewError as exc:
        return _json_error(str(exc), 409, CONNECTION_ERROR_CODE_CONNECTION_TOO_NEW)
    if _materialize_provider_settings() is ProviderMaterializationOutcome.SKIPPED:
        connection_store.restore_validation_rollback(owner_user_id, record.doc_id)
        return _json_error(_ACCOUNT_LISTING_FAILED_MESSAGE, 503, CONNECTION_ERROR_CODE_ACCOUNT_LISTING_FAILED)
    # Whatever stops the update (the provider's refusal, a failed push, a removal
    # that landed elsewhere, or anything unexpected) puts the previous row back.
    worker_group = state.root_concurrency_group
    if worker_group is None:
        _settle_connection_update(
            connection_store, owner_user_id, record.doc_id, is_updated=False, materializer=state.provider_materializer
        )
        return _json_error("Cloud connections are not configured in this app instance.", 503)
    try:
        sink = registry.begin(account_name, ConnectionOperationKind.UPDATE, mngr_backend_name(parsed.backend))
    except ConnectionOperationInProgressError:
        # An operation that began between the check above and the store write.
        _settle_connection_update(
            connection_store, owner_user_id, record.doc_id, is_updated=False, materializer=state.provider_materializer
        )
        in_flight_message = (
            _running_connection_operation_message(registry, account_name) or UPDATE_IN_FLIGHT_ON_CONNECTION_MESSAGE
        )
        return _json_error(in_flight_message, 409, CONNECTION_ERROR_CODE_CONNECTION_IN_USE)
    agent_creator: AgentCreator | None = state.agent_creator
    is_started = _spawn_connection_worker(
        registry,
        account_name,
        worker_group,
        _run_connection_update,
        {
            "registry": registry,
            "sink": sink,
            "connection_store": connection_store,
            "materializer": state.provider_materializer,
            "parent_cg": agent_creator.root_concurrency_group if agent_creator is not None else None,
            "parsed": parsed,
            "owner_user_id": owner_user_id,
            "account_email": account_email,
            "connection_id": record.doc_id,
            "instance_name": account_name,
        },
        verb="update",
    )
    if not is_started:
        sink.put(LOG_SENTINEL)
        _settle_connection_update(
            connection_store, owner_user_id, record.doc_id, is_updated=False, materializer=state.provider_materializer
        )
        return _json_error("Could not start the connection update.", 503)
    return OperationHandleResponse(operation_id=account_name, kind=ConnectionOperationKind.UPDATE.wire_kind), 202


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(CloudAccountOperationStatusResponse))
def _handle_cloud_account_operation_status(operation_id: str) -> CloudAccountOperationStatusResponse | Response:
    """Report a connection registration or credential update (the id is the connection's instance name)."""
    record = get_state().connection_operations.get(operation_id)
    if record is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    failure = record.failure
    return CloudAccountOperationStatusResponse(
        operation_id=operation_id,
        kind=record.kind.wire_kind,
        status=record.status.value,
        is_done=record.status is ConnectionOperationStatus.DONE,
        account=record.account,
        error=failure.error if failure is not None else None,
        code=failure.code if failure is not None else None,
        status_code=failure.status_code if failure is not None else None,
        progress=get_state().connection_operations.progress_snapshot(operation_id),
    )


@require_api_or_cookie_auth
def _handle_cloud_account_operation_logs(operation_id: str) -> Response:
    """Stream a connection operation's prepare output (history + live tail) as server-sent events."""
    log_sink = get_state().connection_operations.get_log_sink(operation_id)
    if log_sink is None:
        return _json_error(f"Unknown operation {operation_id}", 404)
    return make_streaming_response(
        _stream_create_operation_logs(log_sink), media_type="text/event-stream", headers=_SSE_HEADERS
    )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(LocalCredentialProfilesResponse))
def _handle_list_local_credential_profiles() -> LocalCredentialProfilesResponse | Response:
    """List the logins on this machine a connection of ``?backend=`` can name (read from the tools' own files)."""
    backend = _parse_connection_backend(request.args.get("backend"))
    if isinstance(backend, Response):
        return backend
    profiles = list_local_credential_profiles(backend)
    return LocalCredentialProfilesResponse(
        backend=mngr_backend_name(backend),
        profiles=tuple(
            LocalCredentialProfileResponse(
                name=profile.name,
                label=profile.label,
                region=profile.region,
                tenant_id=profile.tenant_id,
                subscription_id=profile.subscription_id,
                unusable_reason=profile.unusable_reason,
            )
            for profile in profiles
        ),
    )


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(OkResponse))
def _handle_recheck_cloud_account(account_name: str) -> OkResponse | Response:
    """Re-check a connection now by bouncing discovery (the "Check again" button after the user fixed it outside the app).

    Discovery re-checks a provider whose local login is missing on its own slow
    cadence; this is the user saying the login exists now, or that a failed
    check's fix is in. The bounce restarts the observe producer for every
    provider, which is the one lever there is.
    """
    connection_store = _configured_connection_store()
    if isinstance(connection_store, Response):
        return connection_store
    if connection_store.find_active_connection_by_instance_name(account_name) is None:
        return _json_error(f"Unknown cloud account {account_name!r}.", 404)
    bounce_latchkey_forward_supervisor(get_state().latchkey_forward_supervisor)
    return OkResponse(ok=True)


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(OkResponse))
def _handle_delete_cloud_account(account_name: str) -> OkResponse | Response:
    """Remove a connection from its owner (keys forgotten; cloud resources kept).

    Refuses (409) while any active workspace on the connection's instance
    exists in local discovery or in any account's workspace-record replica
    -- deleting the block would drop those workspaces off discovery on every
    device with no way to manage them -- while a workspace is still being
    created on it, since the create's later ``mngr`` calls need the block, and
    while its registration or an in-place credential update is still validating.
    """
    connection_store = _configured_connection_store()
    if isinstance(connection_store, Response):
        return connection_store
    found = connection_store.find_active_connection_by_instance_name(account_name)
    if found is None:
        return _json_error(f"Unknown cloud account {account_name!r}.", 404)
    owner_user_id, record = found
    state = get_state()
    # A workspace hosted here is in both local discovery and the owner's
    # records, so the two sources are unioned by workspace id, not summed.
    active_agent_ids = {
        str(agent_id)
        for agent_id in desktop_control.list_active_workspaces_for_provider(state.backend_resolver, account_name)
    }
    # Every account's replica, not only the owner's: a workspace on a local-profile
    # connection may be recorded under whichever account it was created with.
    record_store = state.session_store.record_store if state.session_store is not None else None
    if record_store is not None:
        active_agent_ids.update(
            workspace_record.agent_id
            for records in record_store.list_all_records().values()
            for workspace_record in records
            if workspace_record.state == RECORD_STATE_ACTIVE and workspace_record.provider_kind == account_name
        )
    if active_agent_ids:
        return _json_error(
            _connection_still_hosts_workspaces_message(len(active_agent_ids)),
            409,
            CONNECTION_ERROR_CODE_CONNECTION_IN_USE,
        )
    # A record is seeded only once `mngr create` returns, and a cloud create
    # runs for minutes, so the sources above cannot see a create in flight.
    agent_creator: AgentCreator | None = state.agent_creator
    if agent_creator is not None and agent_creator.live_in_flight_host_names(account_name):
        return _json_error(CREATE_IN_FLIGHT_ON_CONNECTION_MESSAGE, 409, CONNECTION_ERROR_CODE_CONNECTION_IN_USE)
    in_flight_message = _running_connection_operation_message(state.connection_operations, account_name)
    if in_flight_message is not None:
        return _json_error(in_flight_message, 409, CONNECTION_ERROR_CODE_CONNECTION_IN_USE)
    account_email = (
        state.session_store.get_account_email(owner_user_id)
        if state.session_store is not None and owner_user_id != LOCAL_PROFILE_USER_ID
        else None
    )
    try:
        connection_store.remove_connection(owner_user_id, account_email, record.doc_id)
    except ConnectionNotFoundError:
        return _json_error(f"Unknown cloud account {account_name!r}.", 404)
    except ConnectionUpdateInProgressError:
        return _json_error(UPDATE_IN_FLIGHT_ON_CONNECTION_MESSAGE, 409, CONNECTION_ERROR_CODE_CONNECTION_IN_USE)
    except ConnectionTooNewError as exc:
        return _json_error(str(exc), 409, CONNECTION_ERROR_CODE_CONNECTION_TOO_NEW)
    # The materializer restarts discovery when the block went away, so it stops
    # fanning out to the removed provider.
    _materialize_provider_settings()
    return OkResponse(ok=True)


@require_api_or_cookie_auth
def _handle_running_workspaces() -> Response:
    """Return the local (docker / lima) workspaces whose containers are currently running.

    Scoped to local workspaces because the sole caller is the quit-time shutdown
    prompt, and quitting the app is only a reason to stop the workspaces running
    on the user's own computer (see ``running_local_workspace_entries``).
    """
    running = desktop_control.running_local_workspace_entries(get_state().backend_resolver)
    logger.info("running-workspaces query (quit-time shutdown prompt): {}", running)
    return _json_response({"running": running})


@require_api_or_cookie_auth
def _handle_host_name_available() -> Response:
    """Report whether a workspace name is free (``GET .../desktop/host-name-available``).

    Read-only liveness check for the create form's Name field. Reads the
    discovery snapshot (resolver cache) -- no provider/subprocess call -- and
    answers whether ``name`` is already taken by an *active* workspace on the
    provider instance the selected ``launch_mode`` / ``account_id`` /
    ``cloud_account`` would target. Format validation is left to the client; an empty or malformed
    name reports available (only a valid name can collide, and the client
    surfaces its own format message). Cookie-only (desktop namespace): the
    browser create page is the sole caller.

    Query params: ``name`` (required), ``launch_mode``, ``account_id``,
    ``cloud_account``. Returns ``{"available": bool}``.
    """
    name = request.args.get("name", "").strip()
    if not name:
        return _json_response({"available": True})
    try:
        HostName(name)
    except InvalidName:
        return _json_response({"available": True})

    try:
        launch_mode = LaunchMode(str(request.args.get("launch_mode", LaunchMode.DOCKER.value)))
    except ValueError:
        launch_mode = LaunchMode.DOCKER
    account_id = request.args.get("account_id", "").strip()
    cloud_account = request.args.get("cloud_account", "").strip()

    # Imbue Cloud is per-account: its provider instance (``imbue_cloud_<user id>``)
    # is named from the account's user id.
    try:
        provider_instance_name = provider_instance_name_for_launch(
            launch_mode,
            imbue_cloud_user_id=account_id or None,
            cloud_account=cloud_account or None,
        )
    except MngrCommandError:
        # Not enough context to scope (imbue_cloud without an account, or a
        # remote cloud without a connection). The form blocks submit on those
        # separately, so report available rather than a spurious conflict.
        return _json_response({"available": True})

    taken = taken_host_names_on_provider(get_state().backend_resolver, provider_instance_name)
    # Live in-flight create attempts also hold their names: a cold Lima create is
    # invisible to the discovery snapshot until its agent exists at the very
    # end of the build, so the form must consult the in-flight set too.
    agent_creator = get_state().agent_creator
    if agent_creator is not None:
        taken |= agent_creator.live_in_flight_host_names(provider_instance_name)
    return _json_response({"available": name.casefold() not in taken})


@require_api_or_cookie_auth
def _handle_stop_hosts() -> Response:
    """Stop the hosts of the requested workspaces in one ``mngr stop --stop-host``.

    The target workspace agent ids come from repeated ``agent_id`` query params.
    Returns the requested workspaces still running after the attempt.
    """
    state = get_state()
    parent_cg = state.root_concurrency_group
    if parent_cg is None:
        return _json_error("Machine host control is unavailable in this configuration", 503)
    requested_ids = request.args.getlist("agent_id")
    still_running = desktop_control.stop_workspace_hosts(
        requested_ids,
        state.backend_resolver,
        state.mngr_binary,
        state.mngr_host_dir,
        parent_cg,
        health_tracker=state.system_interface_health_tracker,
    )
    return _json_response({"still_running": still_running})


@require_api_or_cookie_auth
@API_SPEC.validate(resp=json_response_model(StopStateContainerResponse))
def _handle_stop_state_container() -> StopStateContainerResponse | Response:
    """Stop this env's mngr Docker state container, to fully free local resources at quit."""
    state = get_state()
    parent_cg = state.root_concurrency_group
    if parent_cg is None:
        return StopStateContainerResponse(stopped=False)
    try:
        stopped = desktop_control.stop_state_container(state.mngr_host_dir, parent_cg)
    except DockerCleanupError as exc:
        logger.warning("Failed to stop the Docker state container at shutdown: {}", exc)
        return _json_error(f"Could not stop the Docker state container: {exc}", 500)
    return StopStateContainerResponse(stopped=stopped)


# Blueprint factory


def create_api_v1_blueprint() -> Blueprint:
    """Create the /api/v1/ blueprint with all REST API endpoints."""
    blueprint = Blueprint("api_v1", __name__, url_prefix="/api/v1")

    # A malformed workspace/operation id in any route's path -> 400, not a 500.
    blueprint.register_error_handler(InvalidRandomIdError, _handle_invalid_random_id)

    # Notifications (per-agent so the gateway's per-host permission file
    # can restrict each caller to its own agent ids).
    blueprint.add_url_rule("/agents/<agent_id>/notifications", view_func=_handle_notification, methods=["POST"])
    blueprint.add_url_rule(
        "/agents/<agent_id>/notifications/read", view_func=_handle_notification_read, methods=["POST"]
    )
    # The workspace Screen's connect-info (per-agent for the same reason).
    blueprint.add_url_rule(
        "/agents/<agent_id>/media-endpoints", view_func=_handle_agent_media_endpoints, methods=["GET"]
    )
    blueprint.add_url_rule("/agents/<agent_id>/ice-servers", view_func=_handle_agent_ice_servers, methods=["GET"])

    # This app's version. Baseline-granted to every agent (see
    # ``minds-app-version-read`` in ``mngr_latchkey.baseline_permissions``).
    blueprint.add_url_rule("/app/version", view_func=_handle_app_version, methods=["GET"])

    # Cross-workspace management (read surface). Gated by the
    # ``minds-workspaces`` detent scope at the gateway.
    blueprint.add_url_rule("/workspaces", view_func=_handle_list_workspaces, methods=["GET"])
    blueprint.add_url_rule("/workspaces/<agent_id>", view_func=_handle_get_workspace, methods=["GET"])
    # Gated by the must-ask ``minds-accounts-read`` permission (not in the agent baseline).
    blueprint.add_url_rule("/accounts", view_func=_handle_list_accounts, methods=["GET"])
    # Baseline-granted at the gateway (``minds-api-timezone-read``), so every agent can read it.
    blueprint.add_url_rule("/timezone", view_func=_handle_timezone, methods=["GET"])
    blueprint.add_url_rule("/remote-execution/<device_id>", view_func=_handle_remote_execution, methods=["POST"])
    blueprint.add_url_rule("/workspaces/<agent_id>/version", view_func=_handle_workspace_version, methods=["GET"])
    blueprint.add_url_rule("/workspaces/backups", view_func=_handle_workspaces_backups_stream, methods=["GET"])
    # The connections a create may target; workspace metadata, so it rides the read grant.
    blueprint.add_url_rule("/workspaces/cloud-accounts", view_func=_handle_list_cloud_accounts, methods=["GET"])
    blueprint.add_url_rule("/workspaces/<agent_id>/backups", view_func=_handle_workspace_backups, methods=["GET"])
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/backup-check", view_func=_handle_workspace_backup_check, methods=["GET"]
    )
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/backups/<snapshot_id>/export",
        view_func=_handle_workspace_backup_export,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/backups/<snapshot_id>/restore",
        view_func=_handle_workspace_backup_restore,
        methods=["POST"],
    )

    # Cross-workspace mutation (create / destroy / lifecycle) + operation polling.
    blueprint.add_url_rule("/workspaces", view_func=_handle_create_workspace, methods=["POST"])
    blueprint.add_url_rule("/workspaces/<agent_id>/destroy", view_func=_handle_destroy_workspace, methods=["POST"])
    blueprint.add_url_rule("/workspaces/<agent_id>/rename", view_func=_handle_workspace_rename, methods=["POST"])
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/start",
        view_func=_handle_workspace_start,
        endpoint="workspace_start",
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/stop",
        view_func=_handle_workspace_stop,
        endpoint="workspace_stop",
        methods=["POST"],
    )
    # Workspace recovery (start / restart). Gated by ``minds-workspaces-recover``
    # at the gateway.
    blueprint.add_url_rule("/workspaces/<agent_id>/restart", view_func=_handle_workspace_restart, methods=["POST"])
    # A machine resize ends in that same host recovery, so the recover verb's
    # catalog suffix (workspace_permissions.json) admits this path too.
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/machine-size",
        view_func=_handle_workspace_machine_size_change,
        methods=["POST"],
    )

    # Backup service verification + management. The per-workspace health read
    # (the ``/workspaces/<agent_id>/backup-check`` route above) rides the
    # ``minds-workspaces-read`` grant; the backup service's update and its cancel
    # are gated by ``minds-workspaces-backups-manage`` at the gateway. Configure,
    # disable and verification are the window's alone, and answer an agent 409.
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/backup-service/update",
        view_func=_handle_backup_service_update,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/backup-service/update/cancel",
        view_func=_handle_backup_service_update_cancel,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/backup-service/configure",
        view_func=_handle_backup_service_configure,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/backup-service/disable",
        view_func=_handle_backup_service_disable,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/backup-service/verification",
        view_func=_handle_backup_verification_toggle,
        methods=["POST"],
    )

    # Operation polling is type-segmented: ``/operations/<type>/<id>`` (type in
    # create | destroy | restart | backup). The caller always knows the type, so
    # each gets a dedicated handler + precise response model (no id-prefix
    # dispatch).
    blueprint.add_url_rule(
        "/workspaces/operations/create/<operation_id>",
        view_func=_handle_create_operation_status,
        endpoint="create_operation_status",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspaces/operations/destroy/<operation_id>",
        view_func=_handle_destroy_operation_status,
        endpoint="destroy_operation_status",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspaces/operations/restart/<operation_id>",
        view_func=_handle_restart_operation_status,
        endpoint="restart_operation_status",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspaces/operations/create/<operation_id>/logs",
        view_func=_handle_create_operation_logs,
        endpoint="create_operation_logs",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspaces/operations/destroy/<operation_id>/logs",
        view_func=_handle_destroy_operation_logs,
        endpoint="destroy_operation_logs",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspaces/operations/restart/<operation_id>/logs",
        view_func=_handle_restart_operation_logs,
        endpoint="restart_operation_logs",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspaces/operations/backup/<operation_id>",
        view_func=_handle_backup_operation_status,
        endpoint="backup_operation_status",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspaces/operations/backup/<operation_id>/logs",
        view_func=_handle_backup_operation_logs,
        endpoint="backup_operation_logs",
        methods=["GET"],
    )

    # CreateAttempt-row actions: discard (interrupted rows -- destroys the leftover
    # half-built host, then deletes the record) and dismiss (failed rows --
    # record-only deletion), plus the discard's status/logs operation resource.
    blueprint.add_url_rule(
        "/workspaces/create-attempts/<create_attempt_id>/discard",
        view_func=_handle_create_attempt_discard,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/workspaces/create-attempts/<create_attempt_id>",
        view_func=_handle_dismiss_create_attempt,
        methods=["DELETE"],
    )
    blueprint.add_url_rule(
        "/workspaces/operations/create-attempt-discard/<operation_id>",
        view_func=_handle_create_attempt_discard_status,
        endpoint="create_attempt_discard_status",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspaces/operations/create-attempt-discard/<operation_id>/logs",
        view_func=_handle_create_attempt_discard_logs,
        endpoint="create_attempt_discard_logs",
        methods=["GET"],
    )

    # Workspace settings update. Gated by ``minds-workspaces-update`` at the gateway.
    blueprint.add_url_rule(
        "/workspaces/<agent_id>",
        view_func=_handle_patch_workspace,
        endpoint="patch_workspace",
        methods=["PATCH"],
    )

    # Account keybindings write-back from inside a workspace. Gated by
    # ``minds-workspaces-account-settings`` at the gateway.
    blueprint.add_url_rule(
        "/workspaces/<agent_id>/account-settings/keybindings",
        view_func=_handle_put_account_keybindings,
        endpoint="put_account_keybindings",
        methods=["PUT"],
    )

    # Operation dismissal. Only a destroy operation has a dismissable on-disk
    # record; create/restart cards self-clear.
    blueprint.add_url_rule(
        "/workspaces/operations/destroy/<operation_id>",
        view_func=_handle_dismiss_destroy_operation,
        endpoint="dismiss_destroy_operation",
        methods=["DELETE"],
    )

    # Workspace sharing. Desktop-only surface (cookie or API auth); it lives
    # in its own ``workspace-sharing`` namespace -- NOT under ``/workspaces``,
    # whose routes the latchkey ``minds-workspaces-*`` verbs grant to agents
    # -- so agents stay deny-all at the gateway.
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>",
        view_func=_handle_workspace_sharing_get,
        endpoint="workspace_sharing_get",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/local",
        view_func=_handle_workspace_sharing_local_get,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/readiness",
        view_func=_handle_workspace_sharing_readiness,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/saved-link",
        view_func=_handle_workspace_sharing_saved_link_get,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/saved-link",
        view_func=_handle_workspace_sharing_saved_link_put,
        methods=["PUT"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>",
        view_func=_handle_workspace_sharing_put,
        endpoint="workspace_sharing_put",
        methods=["PUT"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>",
        view_func=_handle_workspace_sharing_delete,
        endpoint="workspace_sharing_delete",
        methods=["DELETE"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/grants",
        view_func=_handle_workspace_sharing_grants_put,
        endpoint="workspace_sharing_grants_put",
        methods=["PUT"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/invitations",
        view_func=_handle_workspace_sharing_invite,
        endpoint="workspace_sharing_invite",
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/invitation-outcomes",
        view_func=_handle_workspace_sharing_invitation_outcomes,
        endpoint="workspace_sharing_invitation_outcomes",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/mobile-access-link",
        view_func=_handle_workspace_sharing_mobile_access_link,
        endpoint="workspace_sharing_mobile_access_link",
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/agents",
        view_func=_handle_workspace_visiting_agents_get,
        endpoint="workspace_visiting_agents_get",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/agents/invites",
        view_func=_handle_workspace_visiting_agents_invite,
        endpoint="workspace_visiting_agents_invite",
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/agents/invites",
        view_func=_handle_workspace_visiting_agent_invites_get,
        endpoint="workspace_visiting_agent_invites_get",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/agents/invites/<invite_id>",
        view_func=_handle_workspace_visiting_agent_invite_delete,
        endpoint="workspace_visiting_agent_invite_delete",
        methods=["DELETE"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/agents/<agent_id>",
        view_func=_handle_workspace_visiting_agent_patch,
        endpoint="workspace_visiting_agent_patch",
        methods=["PATCH"],
    )
    blueprint.add_url_rule(
        "/workspace-sharing/<workspace_id>/agents/<agent_id>",
        view_func=_handle_workspace_visiting_agent_delete,
        endpoint="workspace_visiting_agent_delete",
        methods=["DELETE"],
    )

    # Machine sharing (compat shims for the routes above; agents likewise
    # deny-all -- no latchkey verb maps the machines namespace).
    blueprint.add_url_rule(
        "/machines/<host_id>/sharing",
        view_func=_handle_machine_sharing_get,
        endpoint="machine_sharing_get",
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/machines/<host_id>/sharing/readiness",
        view_func=_handle_machine_sharing_readiness,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/machines/<host_id>/sharing",
        view_func=_handle_machine_sharing_put,
        endpoint="machine_sharing_put",
        methods=["PUT"],
    )
    blueprint.add_url_rule(
        "/machines/<host_id>/sharing",
        view_func=_handle_machine_sharing_delete,
        endpoint="machine_sharing_delete",
        methods=["DELETE"],
    )

    # Account shares (the shared-workspaces page). Its own namespace, like
    # workspace-sharing: no agent verb maps it, so agents stay deny-all at the
    # gateway, while the ``minds-accounts-read`` grant stays the account list.
    blueprint.add_url_rule(
        "/account-shares/<account_id>/hosted", view_func=_handle_list_account_hosted_workspaces, methods=["GET"]
    )
    blueprint.add_url_rule(
        "/account-shares/<account_id>/<host_id>", view_func=_handle_remove_account_share, methods=["DELETE"]
    )

    # Desktop namespace (cookie-or-bearer; no agent verb, so deny-all at the gateway).
    # Cloud connections (pasted credentials + validation).
    blueprint.add_url_rule("/desktop/cloud-accounts", view_func=_handle_create_cloud_account, methods=["POST"])
    blueprint.add_url_rule(
        "/desktop/cloud-accounts/local-profiles",
        view_func=_handle_list_local_credential_profiles,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/desktop/cloud-accounts/<account_name>/recheck",
        view_func=_handle_recheck_cloud_account,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/desktop/cloud-accounts/<account_name>",
        view_func=_handle_update_cloud_account,
        methods=["PUT"],
    )
    blueprint.add_url_rule(
        "/desktop/cloud-accounts/<account_name>",
        view_func=_handle_delete_cloud_account,
        endpoint="delete_cloud_account",
        methods=["DELETE"],
    )
    blueprint.add_url_rule(
        "/desktop/cloud-accounts/operations/<operation_id>",
        view_func=_handle_cloud_account_operation_status,
        methods=["GET"],
    )
    blueprint.add_url_rule(
        "/desktop/cloud-accounts/operations/<operation_id>/logs",
        view_func=_handle_cloud_account_operation_logs,
        methods=["GET"],
    )
    blueprint.add_url_rule("/desktop/running-workspaces", view_func=_handle_running_workspaces, methods=["GET"])
    blueprint.add_url_rule("/desktop/host-name-available", view_func=_handle_host_name_available, methods=["GET"])
    blueprint.add_url_rule("/desktop/stop-hosts", view_func=_handle_stop_hosts, methods=["POST"])
    blueprint.add_url_rule("/desktop/state-container/stop", view_func=_handle_stop_state_container, methods=["POST"])

    # SSH access (establish): inject a public key + return connection info.
    blueprint.add_url_rule("/workspaces/<agent_id>/ssh", view_func=_handle_establish_ssh, methods=["POST"])

    # Bug reports (per-agent for the same gateway-permission reason; the agent_id
    # also scopes the report's workspace context).
    blueprint.add_url_rule("/agents/<agent_id>/report", view_func=_handle_bug_report, methods=["POST"])

    # Workspace view refresh (per-agent for the same gateway-permission reason; the
    # agent_id identifies which workspace's view to rebuild).
    blueprint.add_url_rule("/agents/<agent_id>/refresh", view_func=_handle_workspace_refresh, methods=["POST"])

    # Folder-sync state (per-agent for the same gateway-permission reason; the
    # agent_id names the workspace whose syncs to report).
    blueprint.add_url_rule("/agents/<agent_id>/folder-syncs", view_func=_handle_agent_folder_syncs, methods=["GET"])

    return blueprint
