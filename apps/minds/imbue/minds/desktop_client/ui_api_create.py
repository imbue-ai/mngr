"""/ui/api routes owned by tranche T1: Landing, Create, and Creating page data.

The SPA's create surface keeps the EXISTING ``POST /api/v1/workspaces`` front
door for submissions (it is the documented single create entry point for both
agents and the browser, returning the operation id the Creating page polls).
This module serves the page DATA that used to arrive embedded in server-side
renders:

- ``GET /ui/api/create/form-defaults?account=<id>`` -- everything the create
  form needs under the window's account (the account itself when it is signed
  in, providers, regions, machine sizes, cloud connections, suggested color),
  plus the ``?retry=<create_attempt_id>`` pre-fill from a pending record.
  ``?skip_local_probes=1`` leaves out the local-backend probes for a caller
  that only builds an Imbue Cloud create: ``local_prerequisites`` comes back
  empty, and ``local_launch_mode`` and Docker's CPU default no longer describe
  this machine.
- ``GET /ui/api/create/landing-extras?account=<id>`` -- landing-page facts
  that do not ride the ``workspaces`` channel message (destroy run/failed
  statuses, the window's account's locked state for the sync-unlock banner,
  and the discovery-completeness flag driving the empty-state choice).
- ``GET /ui/api/create/attempts/<create_attempt_id>`` -- the creation page's
  detail: the live in-flight attempt or the record-backed interrupted/failed
  view (both carrying the attempt's persisted request, its account, and
  whether it is its owner's first workspace), or "gone".
- ``POST /ui/api/create/attempts/<create_attempt_id>/welcome-chat`` -- asks for
  the attempt's workspace to be seeded with its welcome chat
  (``welcome_chat.py``): owed while the workspace is built and seeded when it is
  done, answering the chat's id once it is.
- ``POST /ui/api/create/attempts/<create_attempt_id>/welcome-chat/landing`` --
  logs how the cover over the attempt's new workspace came to lift.

Some small derivations here (suggested color, locked emails, destroy statuses)
mirror private helpers in ``app.py``; importing them would be circular
(``app.py`` imports the ``/ui`` blueprint, which imports this module), so the
logic is re-derived from the same underlying modules. When the legacy SSE
surface is deleted, those helpers should collapse into one shared home.
"""

import os
import platform
from collections.abc import Mapping
from collections.abc import Sequence
from enum import auto
from typing import Final
from typing import assert_never

from flask import Blueprint
from flask import Response
from flask import request
from loguru import logger
from pydantic import Field
from pydantic import ValidationError

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.ids import InvalidRandomIdError
from imbue.imbue_common.primitives import NonNegativeInt
from imbue.minds.desktop_client.agent_creator import AgentCreateAttemptStatus
from imbue.minds.desktop_client.agent_creator import is_doorway_available_for_launch
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.connections.account_lifecycle import account_panel_state
from imbue.minds.desktop_client.connections.account_lifecycle import is_connection_owner_eligible
from imbue.minds.desktop_client.connections.connection_store import ConnectionStore
from imbue.minds.desktop_client.connections.primitives import ConnectionBackend
from imbue.minds.desktop_client.connections.primitives import LOCAL_PROFILE_USER_ID
from imbue.minds.desktop_client.connections.primitives import is_local_profile_supported_for_backend
from imbue.minds.desktop_client.connections.primitives import is_region_pinned_for_backend
from imbue.minds.desktop_client.connections.primitives import mngr_backend_name
from imbue.minds.desktop_client.connections.primitives import provider_instance_name_for_synced_row
from imbue.minds.desktop_client.create_attempt_rows import OwnerActiveWorkspace
from imbue.minds.desktop_client.create_attempt_rows import derive_settling_create_owners
from imbue.minds.desktop_client.create_attempt_rows import is_first_workspace_of_owner
from imbue.minds.desktop_client.data_types import CreateAttemptQuotaRefusal
from imbue.minds.desktop_client.data_types import MachineSizeSelection
from imbue.minds.desktop_client.destroying import DestroyingRecord
from imbue.minds.desktop_client.destroying import DestroyingStatus
from imbue.minds.desktop_client.destroying import destroy_row_state
from imbue.minds.desktop_client.destroying import is_host_still_active
from imbue.minds.desktop_client.destroying import list_destroying
from imbue.minds.desktop_client.local_prerequisites import HostProbeInterface
from imbue.minds.desktop_client.local_prerequisites import LocalBackendKey
from imbue.minds.desktop_client.local_prerequisites import LocalBackendPrerequisite
from imbue.minds.desktop_client.local_prerequisites import docker_daemon_cpu_count
from imbue.minds.desktop_client.local_prerequisites import host_platform_from_system
from imbue.minds.desktop_client.local_prerequisites import local_launch_mode_for
from imbue.minds.desktop_client.local_prerequisites import probe_local_prerequisites
from imbue.minds.desktop_client.machine_size import DEFAULT_MACHINE_SIZE_BY_LAUNCH_MODE
from imbue.minds.desktop_client.machine_size import clamp_machine_size_to_cpu_count
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRecord
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptRequest
from imbue.minds.desktop_client.pending_create_attempts import PendingCreateAttemptState
from imbue.minds.desktop_client.provider_display import connection_backend_label
from imbue.minds.desktop_client.provider_display import connection_backend_label_for_name
from imbue.minds.desktop_client.provider_display import friendly_provider_label
from imbue.minds.desktop_client.region_preference import IMBUE_CLOUD_PROVIDER_KEY
from imbue.minds.desktop_client.region_preference import VULTR_PROVIDER_KEY
from imbue.minds.desktop_client.region_preference import known_regions_for_provider
from imbue.minds.desktop_client.region_preference import modal_region_choices
from imbue.minds.desktop_client.responses import make_json_error_response
from imbue.minds.desktop_client.responses import make_newer_workspace_response
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.session_store import get_owning_account_id_for_workspace
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.ui_account_scope import ACCOUNT_QUERY_PARAMETER
from imbue.minds.desktop_client.ui_auth import is_ui_request_authenticated
from imbue.minds.desktop_client.ui_models import AccountPanelState
from imbue.minds.desktop_client.workspace_color import DEFAULT_WORKSPACE_COLOR
from imbue.minds.desktop_client.workspace_color import pick_create_color
from imbue.minds.desktop_client.workspace_create import CONNECTION_ONLY_LAUNCH_MODES
from imbue.minds.desktop_client.workspace_create import CloudAccountOption
from imbue.minds.desktop_client.workspace_create import available_cloud_account_options
from imbue.minds.desktop_client.workspace_create import default_modal_region_choice
from imbue.minds.desktop_client.workspace_create import default_region_for_provider_with_config
from imbue.minds.desktop_client.workspace_defaults import default_workspace_git_url
from imbue.minds.desktop_client.workspace_defaults import default_workspace_template_ref
from imbue.minds.desktop_client.workspace_defaults import is_local_workspace_defaults_opt_in
from imbue.minds.desktop_client.workspace_record_store import RECORD_STATE_ACTIVE
from imbue.minds.primitives import BackupProvider
from imbue.minds.primitives import CONFIGURED_AWS_INSTANCE_TYPES
from imbue.minds.primitives import CONFIGURED_AWS_REGIONS
from imbue.minds.primitives import CONFIGURED_AZURE_REGIONS
from imbue.minds.primitives import CONFIGURED_AZURE_VM_SIZES
from imbue.minds.primitives import CONFIGURED_GCP_MACHINE_TYPES
from imbue.minds.primitives import CONFIGURED_GCP_ZONES
from imbue.minds.primitives import CreateAttemptId
from imbue.minds.primitives import DEFAULT_AWS_INSTANCE_TYPE
from imbue.minds.primitives import DEFAULT_AWS_REGION
from imbue.minds.primitives import DEFAULT_AZURE_REGION
from imbue.minds.primitives import DEFAULT_AZURE_VM_SIZE
from imbue.minds.primitives import DEFAULT_GCP_MACHINE_TYPE
from imbue.minds.primitives import DEFAULT_GCP_ZONE
from imbue.minds.primitives import DockerRuntime
from imbue.minds.primitives import LaunchMode
from imbue.minds.primitives import default_docker_runtime
from imbue.mngr.primitives import AgentId

RETRY_CONNECTION_REMOVED_REASON: Final[str] = "The connection this attempt used was removed, so it can't be retried."

# What a leftover failed removal is called when neither discovery nor the
# synced record still knows the workspace's name.
ORPHANED_DESTROY_FALLBACK_NAME: Final[str] = "Workspace that was being removed"


class CreateAccountOption(FrozenModel):
    """One signed-in account the create form can associate a workspace with."""

    user_id: str = Field(description="Account user id (the form's account_id value)")
    email: str = Field(description="Display email")
    state: AccountPanelState = Field(
        description="Signed in, or locked (its connections need the master password here)"
    )
    is_connection_owner_eligible: bool = Field(
        description="Whether a new synced connection can be added under this account here (unlocked, master password set)"
    )


class CreateRetryPrefill(FrozenModel):
    """Form pre-fill from an interrupted / failed create attempt's pending record."""

    git_url: str = Field(description="Repository URL")
    branch: str = Field(description="Branch")
    host_name: str = Field(description="Display name (or host-name slug) to pre-fill the Name field")
    launch_mode: str = Field(description="Compute launch mode value")
    docker_runtime: str = Field(description="Container runtime value")
    backup_provider: str = Field(description="Backup provider value")
    backup_api_key_env: str = Field(description="restic env block for the manual backup provider")
    region: str = Field(description="Chosen region, empty when not applicable")
    cloud_account: str = Field(description="Connection instance name the attempt targeted, empty for a plain mode")
    instance_type: str = Field(description="Chosen machine size, empty when not applicable")
    cpu_count: int | None = Field(default=None, description="Chosen CPU count, for the modes sized by numbers")
    memory_gb: int | None = Field(default=None, description="Chosen memory in GB, for the modes sized by numbers")
    disk_gb: int | None = Field(default=None, description="Chosen data disk in GB, for the modes sized by numbers")
    color: str = Field(description="Accent color of the interrupted attempt")
    unavailable_reason: str = Field(
        description=(
            "Why the attempt cannot be retried as recorded (its connection was removed), shown instead of "
            "applying the fields; empty when it can"
        )
    )


class ConnectionBackendOption(FrozenModel):
    """One cloud backend a connection can be added for, as the add-connection modal and the create form list it."""

    name: str = Field(description="The lowercase mngr backend name (aws, gcp, azure, modal)")
    label: str = Field(description="Display label")
    is_region_pinned: bool = Field(
        description="Whether the region is fixed when the connection is added (else the create form picks it)"
    )
    is_local_profile_supported: bool = Field(
        description="Whether a connection may name a login installed on this machine instead of pasting keys"
    )


def connection_backend_options() -> tuple[ConnectionBackendOption, ...]:
    return tuple(
        ConnectionBackendOption(
            name=mngr_backend_name(backend),
            label=connection_backend_label(backend),
            is_region_pinned=is_region_pinned_for_backend(backend),
            is_local_profile_supported=is_local_profile_supported_for_backend(backend),
        )
        for backend in ConnectionBackend
    )


class CreateFormDefaultsResponse(FrozenModel):
    """Everything the create form needs to render under one account (the SSR context, as JSON)."""

    account: CreateAccountOption | None = Field(
        description="The window's account, when it is signed in here; None on the device or a signed-out account"
    )
    launch_modes: tuple[str, ...] = Field(description="Selectable compute modes (connection-only modes excluded)")
    selected_launch_mode: str = Field(description="Pre-selected compute mode")
    docker_runtimes: tuple[str, ...] = Field(description="Container runtime options for the local Docker provider")
    selected_docker_runtime: str = Field(
        description="Pre-selected container runtime (runc unless MINDS_DOCKER_RUNTIME_DEFAULT overrides it)"
    )
    backup_providers: tuple[str, ...] = Field(description="Backup provider options")
    selected_backup_provider: str = Field(description="Pre-selected backup provider")
    region_options_by_launch_mode: dict[str, tuple[str, ...]] = Field(
        description="Region choices per compute mode (connection backends merged in)"
    )
    region_selected_by_launch_mode: dict[str, str] = Field(description="Pre-selected region per compute mode")
    instance_types_by_backend: dict[str, tuple[tuple[str, str], ...]] = Field(
        description="Machine-size (value, label) pairs per cloud backend"
    )
    default_instance_type_by_backend: dict[str, str] = Field(description="Default machine size per cloud backend")
    machine_size_defaults_by_launch_mode: dict[str, MachineSizeSelection] = Field(
        description=(
            "Default CPUs / memory / disk per compute mode that takes a typed size (CPUs and memory for "
            "DOCKER, LIMA, MODAL; the root disk for AWS, GCP, AZURE)"
        )
    )
    cloud_accounts: tuple[CloudAccountOption, ...] = Field(
        description="Cloud connections whose credentials are available on this device, every owner included"
    )
    connection_backends: tuple[ConnectionBackendOption, ...] = Field(
        description="The backends a connection can be added for, with their labels and region rule"
    )
    git_url: str = Field(description="Default template repository the form is seeded with")
    branch: str = Field(description="Default template ref paired with the default repository")
    color: str = Field(description="Suggested accent color for the new workspace")
    prefill: CreateRetryPrefill | None = Field(default=None, description="Retry pre-fill, when ?retry named a record")
    local_prerequisites: tuple[LocalBackendPrerequisite, ...] = Field(
        description="Per local backend: whether this machine can run it, and the command that installs what is missing"
    )
    local_launch_mode: str = Field(
        description="The compute mode the local preset selects: the first local backend that is ready here"
    )
    doorway_launch_modes: tuple[str, ...] = Field(
        default=(),
        description=(
            "The compute modes whose create may ask for the workspace's machine to run the doorway (`use_doorway`); "
            "empty where the env does not offer it, and in an app that has no doorway package to install"
        ),
    )
    is_doorway_on_by_default: bool = Field(
        default=False,
        description=(
            "Whether a create for one of those modes runs its machine on the doorway unless it says otherwise, "
            "which is where the form's switch starts"
        ),
    )
    is_first_run_local: bool = Field(
        default=False,
        description=(
            "Whether the first run's own create runs on this computer instead of Imbue Cloud: true for an operator "
            "launch on a local template worktree, which no pool host can clone"
        ),
    )


# Set by a developer whose pool has a slice baked from their template worktree: the first run's own create
# goes to Imbue Cloud even on a launch that opted into local workspace defaults.
FIRST_RUN_ON_CLOUD_ENV_VAR: Final[str] = "MINDS_DEV_FIRST_RUN_ON_CLOUD"


class OrphanedFailedDestroy(FrozenModel):
    """A failed destroy whose workspace no longer has a row of its own on the landing list."""

    agent_id: str = Field(description="The workspace agent id the destroy was for")
    name: str = Field(description="The workspace's display name")
    accent: str = Field(description="The workspace's accent color hex")


class LandingExtrasResponse(FrozenModel):
    """Landing-page facts that do not ride the ``workspaces`` channel message."""

    destroying_status_by_agent_id: dict[str, str] = Field(
        description="agent id -> running | confirming | failed destroys"
    )
    orphaned_failed_destroys: tuple[OrphanedFailedDestroy, ...] = Field(
        description="Failed destroys whose host is already gone, so no live row carries their status"
    )
    locked_account_emails: tuple[str, ...] = Field(
        description="The window's account when it has synced secrets but no local key here, else empty"
    )
    is_discovery_complete: bool = Field(description="Whether initial discovery has completed")
    has_restorable_workspaces: bool = Field(
        description="Whether the window's account has a workspace that is live or in the last-good topology"
    )


class CreateAttemptRequestSummary(FrozenModel):
    """The settings a create attempt was submitted with, as the creation page restates them."""

    display_name: str = Field(description="Human-readable workspace name")
    launch_mode: str = Field(description="Compute launch mode value")
    cloud_account: str = Field(description="Connection instance name (``<backend>_<hex>``), empty for a plain mode")
    cloud_account_alias: str = Field(
        description="The connection's display alias; empty for a plain mode or when the connection is gone"
    )
    cloud_account_backend_label: str = Field(
        description="The connection's backend display label; empty like the alias"
    )
    backup_provider: str = Field(description="Backup provider value")
    region: str = Field(description="Region, empty when the mode has none")
    instance_type: str = Field(description="Machine size, empty when the mode has none")
    cpu_count: int | None = Field(default=None, description="Chosen CPU count, for the modes sized by numbers")
    memory_gb: int | None = Field(default=None, description="Chosen memory in GB, for the modes sized by numbers")
    disk_gb: int | None = Field(default=None, description="Chosen data disk in GB, for the modes sized by numbers")
    repository: str = Field(description="Template repository URL or local path")
    branch: str = Field(description="Requested branch/tag, empty for the repo default")


class LiveCreateAttemptDetail(FrozenModel):
    """The creation page's live-attempt facts (status itself is polled from /api/v1)."""

    workspace_name: str = Field(description="Display name for the header")
    provider_label: str = Field(description="Friendly compute-provider label")
    is_remote: bool = Field(description="Whether the machine runs in the cloud")
    request: CreateAttemptRequestSummary = Field(description="The settings the attempt was submitted with")
    account_id: str = Field(description="The account the attempt was made under; empty for a create under no account")
    is_first_workspace: bool = Field(
        description="Whether the attempt's owner has no other active workspace on this install"
    )


class RecordCreateAttemptDetail(FrozenModel):
    """The record-backed detail for an attempt with no live thread behind it."""

    state: str = Field(description="interrupted | failed")
    workspace_name: str = Field(description="Display name for the header")
    error: str | None = Field(default=None, description="Persisted error message for failed records")
    error_kind: str | None = Field(default=None, description="Machine-readable failure classification")
    quota_refusal: CreateAttemptQuotaRefusal | None = Field(
        default=None, description="The Imbue Cloud plan limit that refused the create, when that is why it failed"
    )
    provider_remediation: str | None = Field(
        default=None,
        description="The next step the provider named when it could not be reached, when that is why it failed",
    )
    log_tail: tuple[str, ...] = Field(default=(), description="Persisted tail of the create log")
    provider_label: str = Field(default="", description="Friendly compute-provider label")
    request: CreateAttemptRequestSummary = Field(description="The settings the attempt was submitted with")
    retry_unavailable_reason: str = Field(
        description="Why the attempt cannot be retried as recorded (its connection was removed); empty when it can"
    )
    account_id: str = Field(description="The account the attempt was made under; empty for a create under no account")
    is_first_workspace: bool = Field(
        description="Whether the attempt's owner has no other active workspace on this install"
    )


class WelcomeChatResponse(FrozenModel):
    """Response for POST /ui/api/create/attempts/<id>/welcome-chat: the seeded chat's id."""

    chat_id: str = Field(
        description="The id of the workspace's welcome chat; empty while the seed is owed to a workspace being built"
    )


class WelcomeChatLanding(UpperCaseStrEnum):
    """How the cover over a new workspace came to say it is ready."""

    ON_SCREEN = auto()
    PROVIDER_CHOOSER_ON_SCREEN = auto()
    SEED_FAILED = auto()
    NO_CHAT_REPORT = auto()
    TIMED_OUT = auto()


class WelcomeChatLandingRequest(FrozenModel):
    """Body of POST /ui/api/create/attempts/<id>/welcome-chat/landing."""

    landing: WelcomeChatLanding = Field(description="How the cover came to say it is ready")
    waited_ms: NonNegativeInt = Field(
        description="From the page seeing the attempt done to the cover saying it is ready"
    )


class CreateAttemptDetailResponse(FrozenModel):
    """What the /creating/<id> page should show."""

    kind: str = Field(description="live | record | gone")
    live: LiveCreateAttemptDetail | None = Field(default=None, description="Set when kind is live")
    record: RecordCreateAttemptDetail | None = Field(default=None, description="Set when kind is record")


def _unauthenticated_response() -> Response:
    return Response('{"error": "authentication required"}', status=401, mimetype="application/json")


def _json_response(model: FrozenModel, status: int = 200) -> Response:
    return Response(model.model_dump_json(), status=status, mimetype="application/json")


def _suggested_create_color(backend_resolver: BackendResolverInterface) -> str:
    """The palette's least-worn entry, counting label-less workspaces as the default color."""
    workspace_colors = []
    for agent_id in backend_resolver.list_active_workspace_ids():
        stored = backend_resolver.get_workspace_color(agent_id)
        workspace_colors.append(stored if stored is not None else DEFAULT_WORKSPACE_COLOR)
    return pick_create_color(workspace_colors)


def _region_form_context() -> tuple[dict[str, tuple[str, ...]], dict[str, str]]:
    """Region options + pre-selected default per compute mode.

    The per-create backends (imbue_cloud, vultr, modal) get the picker's
    options and a geolocated default; the pinned backends' tables feed the
    add-connection form's region picker instead.
    """
    state = get_state()
    options: dict[str, tuple[str, ...]] = {}
    selected: dict[str, str] = {}
    for launch_mode, provider_key in (
        (LaunchMode.IMBUE_CLOUD, IMBUE_CLOUD_PROVIDER_KEY),
        (LaunchMode.VULTR, VULTR_PROVIDER_KEY),
    ):
        options[launch_mode.value] = tuple(known_regions_for_provider(provider_key))
        selected[launch_mode.value] = default_region_for_provider_with_config(
            provider_key, state.minds_config, state.geo_location_cache
        )
    # Modal's picker leads with "any" (no placement constraint, the cheapest) and
    # "nearest" (resolved at create time) ahead of its broad region names.
    options[LaunchMode.MODAL.value] = modal_region_choices()
    selected[LaunchMode.MODAL.value] = default_modal_region_choice(state.minds_config)
    options["AWS"] = tuple(CONFIGURED_AWS_REGIONS)
    selected["AWS"] = DEFAULT_AWS_REGION
    options["GCP"] = tuple(CONFIGURED_GCP_ZONES)
    selected["GCP"] = DEFAULT_GCP_ZONE
    options["AZURE"] = tuple(CONFIGURED_AZURE_REGIONS)
    selected["AZURE"] = DEFAULT_AZURE_REGION
    return options, selected


def _read_pending_record(create_attempt_id: str) -> PendingCreateAttemptRecord | None:
    if not create_attempt_id:
        return None
    agent_creator = get_state().agent_creator
    store = agent_creator.pending_create_attempt_store if agent_creator is not None else None
    return store.read_record(create_attempt_id) if store is not None else None


def _read_retry_prefill(
    retry_create_attempt_id: str,
    cloud_accounts: tuple[CloudAccountOption, ...],
) -> CreateRetryPrefill | None:
    """The ``?retry=<id>`` pre-fill from a pending record, when usable (not DONE).

    The attempt's account is not part of it: a retry opens in the window of
    the account the attempt was made under, and the form creates under that.
    """
    record = _read_pending_record(retry_create_attempt_id)
    if record is None or record.state is PendingCreateAttemptState.DONE:
        return None
    retry_request = record.request
    return CreateRetryPrefill(
        git_url=retry_request.repo_source,
        branch=retry_request.branch,
        host_name=retry_request.display_name or retry_request.host_name,
        launch_mode=retry_request.launch_mode.value,
        docker_runtime=retry_request.docker_runtime.value,
        backup_provider=retry_request.backup_provider.value,
        backup_api_key_env=retry_request.backup_api_key_env,
        region=retry_request.region or "",
        cloud_account=retry_request.cloud_account,
        instance_type=retry_request.instance_type or "",
        cpu_count=retry_request.cpu_count,
        memory_gb=retry_request.memory_gb,
        disk_gb=retry_request.disk_gb,
        color=retry_request.color or DEFAULT_WORKSPACE_COLOR,
        unavailable_reason=_retry_unavailable_reason(retry_request.cloud_account, cloud_accounts),
    )


def _retry_unavailable_reason(cloud_account: str, cloud_accounts: Sequence[CloudAccountOption]) -> str:
    """Why an attempt cannot be retried as recorded, or "" when it can.

    A failed create whose connection has since been removed cannot be retried
    as recorded, and the form does not fall back to another compute for it.
    """
    is_connection_gone = bool(cloud_account) and not any(account.name == cloud_account for account in cloud_accounts)
    return RETRY_CONNECTION_REMOVED_REASON if is_connection_gone else ""


def _window_account_option(
    account_id: str, session_store: MultiAccountSessionStore | None, connection_store: ConnectionStore | None
) -> CreateAccountOption | None:
    """The window's account as the create form takes it, or None when it is the device or not signed in here."""
    if account_id == LOCAL_PROFILE_USER_ID or session_store is None:
        return None
    account = session_store.get_session(account_id)
    if account is None:
        return None
    return CreateAccountOption(
        user_id=str(account.user_id),
        email=str(account.email),
        state=account_panel_state(session_store.record_store, str(account.user_id)),
        is_connection_owner_eligible=is_connection_owner_eligible(connection_store, str(account.user_id)),
    )


def _handle_create_form_defaults() -> Response:
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    state = get_state()
    session_store = state.session_store
    account = _window_account_option(
        request.args.get(ACCOUNT_QUERY_PARAMETER, LOCAL_PROFILE_USER_ID), session_store, state.connection_store
    )
    region_options, region_selected = _region_form_context()
    cloud_accounts = tuple(available_cloud_account_options(state.connection_store))
    is_local_probe_skipped = request.args.get("skip_local_probes", "") == "1"
    # The probe is injected so tests describe a machine rather than run docker;
    # an app built without one (a minimal test app, with no concurrency group
    # to run probes under) reports nothing rather than reaching for docker.
    if state.host_probe is not None:
        host_platform = host_platform_from_system(state.host_probe.platform_system())
        local_prerequisites = () if is_local_probe_skipped else probe_local_prerequisites(state.host_probe)
    else:
        host_platform = host_platform_from_system(platform.system())
        local_prerequisites = ()
    response = CreateFormDefaultsResponse(
        account=account,
        launch_modes=tuple(mode.value for mode in LaunchMode if mode not in CONNECTION_ONLY_LAUNCH_MODES),
        selected_launch_mode=LaunchMode.IMBUE_CLOUD.value,
        docker_runtimes=tuple(runtime.value for runtime in DockerRuntime),
        selected_docker_runtime=default_docker_runtime().value,
        backup_providers=tuple(provider.value for provider in BackupProvider),
        selected_backup_provider=BackupProvider.IMBUE_CLOUD.value,
        region_options_by_launch_mode=region_options,
        region_selected_by_launch_mode=region_selected,
        instance_types_by_backend={
            "AWS": tuple(CONFIGURED_AWS_INSTANCE_TYPES),
            "GCP": tuple(CONFIGURED_GCP_MACHINE_TYPES),
            "AZURE": tuple(CONFIGURED_AZURE_VM_SIZES),
        },
        default_instance_type_by_backend={
            "AWS": DEFAULT_AWS_INSTANCE_TYPE,
            "GCP": DEFAULT_GCP_MACHINE_TYPE,
            "AZURE": DEFAULT_AZURE_VM_SIZE,
        },
        machine_size_defaults_by_launch_mode=_machine_size_defaults_for_this_machine(
            state.host_probe, local_prerequisites
        ),
        cloud_accounts=cloud_accounts,
        connection_backends=connection_backend_options(),
        git_url=default_workspace_git_url(),
        branch=default_workspace_template_ref(),
        color=_suggested_create_color(state.backend_resolver),
        prefill=_read_retry_prefill(request.args.get("retry", ""), cloud_accounts),
        local_prerequisites=local_prerequisites,
        local_launch_mode=local_launch_mode_for(host_platform, local_prerequisites).value,
        doorway_launch_modes=(
            tuple(mode.value for mode in LaunchMode if is_doorway_available_for_launch(mode))
            if state.is_doorway_offered_here()
            else ()
        ),
        is_doorway_on_by_default=state.is_doorway_on_by_default_here(),
        is_first_run_local=is_local_workspace_defaults_opt_in() and os.environ.get(FIRST_RUN_ON_CLOUD_ENV_VAR) != "1",
    )
    return _json_response(response)


def _machine_size_defaults_for_this_machine(
    probe: HostProbeInterface | None, local_prerequisites: Sequence[LocalBackendPrerequisite]
) -> dict[str, MachineSizeSelection]:
    """The default size per mode that takes one, with Docker's CPU count lowered to what the local daemon can give.

    The form submits the default it shows, as an explicit ``--cpus`` cap that
    the docker provider does not clamp (only its own configured default is),
    and the daemon refuses a cap above its CPU count. The daemon is asked only
    once the prerequisite probe found it answering; when the count cannot be
    read the shipped default stands.
    """
    defaults = {
        launch_mode.value: default_size for launch_mode, default_size in DEFAULT_MACHINE_SIZE_BY_LAUNCH_MODE.items()
    }
    is_docker_available = any(
        prerequisite.key is LocalBackendKey.DOCKER and prerequisite.is_available
        for prerequisite in local_prerequisites
    )
    if probe is None or not is_docker_available:
        return defaults
    cpu_count = docker_daemon_cpu_count(probe)
    if cpu_count is not None:
        defaults[LaunchMode.DOCKER.value] = clamp_machine_size_to_cpu_count(
            defaults[LaunchMode.DOCKER.value], cpu_count
        )
    return defaults


def _destroying_statuses(records: Mapping[AgentId, DestroyingRecord]) -> dict[str, str]:
    """Read-only running/confirming/failed status per destroy record.

    The publisher's derive tick owns finalizing DONE records; this view only
    labels what exists right now (see :func:`destroy_row_state`).
    """
    return {str(agent_id): destroy_row_state(record.status) for agent_id, record in records.items()}


def _orphaned_failed_destroys(
    records: Mapping[AgentId, DestroyingRecord],
    backend_resolver: BackendResolverInterface,
    session_store: MultiAccountSessionStore | None,
) -> tuple[OrphanedFailedDestroy, ...]:
    """The failed destroys whose workspace is no longer active, named from discovery or the synced record.

    The record may already be tombstoned (this device retires a record once
    discovery stops listing its host), and still carries the name and color.

    A destroy can fail after its host already reads DESTROYED (a non-zero exit
    during cleanup); the landing list drops such a workspace, so without this
    the failure would have nowhere to show.
    """
    active_ids = set(backend_resolver.list_active_workspace_ids())
    orphans: list[OrphanedFailedDestroy] = []
    for agent_id, record in records.items():
        if record.status != DestroyingStatus.FAILED or agent_id in active_ids:
            continue
        found = (
            session_store.record_store.find_record_any_state(str(agent_id))
            if session_store is not None and session_store.record_store is not None
            else None
        )
        synced_record = found[1] if found is not None else None
        name = backend_resolver.get_workspace_name(agent_id) or (
            synced_record.display_name if synced_record is not None else ""
        )
        accent = backend_resolver.get_workspace_color(agent_id) or (
            synced_record.color if synced_record is not None else None
        )
        orphans.append(
            OrphanedFailedDestroy(
                agent_id=str(agent_id),
                name=name or ORPHANED_DESTROY_FALLBACK_NAME,
                accent=accent or DEFAULT_WORKSPACE_COLOR,
            )
        )
    return tuple(orphans)


def _handle_landing_extras() -> Response:
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    state = get_state()
    backend_resolver = state.backend_resolver
    session_store = state.session_store
    # The unlock banner is the window's: only the window's account is asked
    # about, and the device's local profile has no synced secrets to unlock.
    window_account_id = request.args.get(ACCOUNT_QUERY_PARAMETER, LOCAL_PROFILE_USER_ID)
    locked_emails: tuple[str, ...] = ()
    if (
        window_account_id != LOCAL_PROFILE_USER_ID
        and session_store is not None
        and session_store.record_store is not None
        and state.api_v1_paths is not None
    ):
        account = session_store.get_session(window_account_id)
        if account is not None and session_store.record_store.locked_account_user_ids([str(account.user_id)]):
            locked_emails = (str(account.email),)
    # A workspace not yet re-listed this session has no row, so its account is
    # read from its record's association, as its row's would be.
    has_restorable_workspaces = any(
        get_owning_account_id_for_workspace(session_store=session_store, workspace_any_id=str(agent_id))
        == window_account_id
        for agent_id in backend_resolver.list_restorable_workspace_ids()
    )
    paths = state.api_v1_paths
    records = (
        list_destroying(paths, lambda agent_id: is_host_still_active(backend_resolver, paths, agent_id))
        if paths is not None
        else {}
    )
    response = LandingExtrasResponse(
        destroying_status_by_agent_id=_destroying_statuses(records),
        orphaned_failed_destroys=_orphaned_failed_destroys(records, backend_resolver, session_store),
        locked_account_emails=locked_emails,
        is_discovery_complete=backend_resolver.has_completed_initial_discovery(),
        has_restorable_workspaces=has_restorable_workspaces,
    )
    return _json_response(response)


def _connection_display_fields(instance_name: str) -> tuple[str, str]:
    """``(alias, backend label)`` of the connection an attempt names, both empty when it names none or it is gone."""
    connection_store = get_state().connection_store
    if not instance_name or connection_store is None:
        return "", ""
    found = connection_store.find_active_connection_by_instance_name(instance_name)
    view = connection_store.view_for(*found) if found is not None else None
    if view is None:
        return "", ""
    return view.alias, connection_backend_label_for_name(view.backend)


def _request_summary(request_record: PendingCreateAttemptRequest) -> CreateAttemptRequestSummary:
    cloud_account_alias, cloud_account_backend_label = _connection_display_fields(request_record.cloud_account)
    return CreateAttemptRequestSummary(
        display_name=request_record.display_name or request_record.host_name,
        launch_mode=request_record.launch_mode.value,
        cloud_account=request_record.cloud_account,
        cloud_account_alias=cloud_account_alias,
        cloud_account_backend_label=cloud_account_backend_label,
        backup_provider=request_record.backup_provider.value,
        region=request_record.region,
        instance_type=request_record.instance_type,
        cpu_count=request_record.cpu_count,
        memory_gb=request_record.memory_gb,
        disk_gb=request_record.disk_gb,
        repository=request_record.repo_source,
        branch=request_record.branch,
    )


def _owner_active_workspaces(owner_account_id: str) -> tuple[OwnerActiveWorkspace, ...]:
    """The active workspaces this install associates with an owner (an account's user id, or the device's).

    The ones discovery lists under the owner, by the rule the workspace list
    names a row's account with, and for an account its active synced records,
    which also name its workspaces on other devices.
    """
    state = get_state()
    backend_resolver = state.backend_resolver
    session_store = state.session_store
    agent_creator = state.agent_creator
    store = agent_creator.pending_create_attempt_store if agent_creator is not None else None
    settling_owner_by_agent_id = derive_settling_create_owners(
        agent_creator.list_create_attempt_infos() if agent_creator is not None else (),
        store.list_records() if store is not None else (),
    )
    workspace_by_agent_id: dict[str, OwnerActiveWorkspace] = {}
    for agent_id in backend_resolver.list_active_workspace_ids():
        associated_account_id = (
            session_store.get_owner_user_id_for_workspace(str(agent_id)) if session_store is not None else None
        )
        settling_owner = settling_owner_by_agent_id.get(str(agent_id))
        workspace_owner_id = associated_account_id or (
            settling_owner.account_id if settling_owner is not None else LOCAL_PROFILE_USER_ID
        )
        if workspace_owner_id != owner_account_id:
            continue
        display_info = backend_resolver.get_agent_display_info(agent_id)
        workspace_by_agent_id[str(agent_id)] = OwnerActiveWorkspace(
            agent_id=str(agent_id),
            provider_instance_name=(display_info.provider_name or "") if display_info is not None else "",
            host_name=backend_resolver.get_host_name(agent_id) or "",
        )
    record_store = session_store.record_store if session_store is not None else None
    if owner_account_id != LOCAL_PROFILE_USER_ID and record_store is not None:
        for synced_record in record_store.list_records(owner_account_id):
            if synced_record.state != RECORD_STATE_ACTIVE or synced_record.agent_id in workspace_by_agent_id:
                continue
            workspace_by_agent_id[synced_record.agent_id] = OwnerActiveWorkspace(
                agent_id=synced_record.agent_id,
                provider_instance_name=provider_instance_name_for_synced_row(
                    owner_account_id, synced_record.provider_kind
                ),
                host_name=synced_record.display_name,
            )
    return tuple(workspace_by_agent_id.values())


def _handle_create_attempt_detail(create_attempt_id: str) -> Response:
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    agent_creator = get_state().agent_creator
    if agent_creator is None:
        return _json_response(CreateAttemptDetailResponse(kind="gone"))
    try:
        parsed_id = CreateAttemptId(create_attempt_id)
    except InvalidRandomIdError:
        return _json_response(CreateAttemptDetailResponse(kind="gone"))
    info = agent_creator.get_create_attempt_info(parsed_id)
    record = _read_pending_record(create_attempt_id)
    if info is not None:
        # The record is written before the create subprocess is spawned, so a
        # live attempt normally has one; a creator without a store (minimal
        # tests) falls back to the facts the live info carries.
        request_summary = (
            _request_summary(record.request)
            if record is not None
            else CreateAttemptRequestSummary(
                display_name=info.host_name or create_attempt_id,
                launch_mode=info.launch_mode.value,
                cloud_account="",
                cloud_account_alias="",
                cloud_account_backend_label="",
                backup_provider="",
                region="",
                instance_type="",
                repository="",
                branch="",
            )
        )
        live_account_id = record.request.account_id if record is not None else ""
        live = LiveCreateAttemptDetail(
            workspace_name=request_summary.display_name,
            provider_label=friendly_provider_label(record.provider_instance_name if record else None),
            is_remote=info.launch_mode is LaunchMode.IMBUE_CLOUD,
            request=request_summary,
            account_id=live_account_id,
            is_first_workspace=is_first_workspace_of_owner(
                _owner_active_workspaces(live_account_id or LOCAL_PROFILE_USER_ID),
                attempt_agent_id=str(info.agent_id) if info.agent_id is not None else None,
                attempt_provider_instance_name=info.provider_instance_name,
                attempt_host_name=info.host_name,
            ),
        )
        return _json_response(CreateAttemptDetailResponse(kind="live", live=live))
    if record is None or record.state is PendingCreateAttemptState.DONE:
        return _json_response(CreateAttemptDetailResponse(kind="gone"))
    record_detail = RecordCreateAttemptDetail(
        state="failed" if record.state is PendingCreateAttemptState.FAILED else "interrupted",
        workspace_name=record.request.display_name or record.request.host_name,
        error=record.error,
        error_kind=record.error_kind,
        quota_refusal=record.quota_refusal,
        provider_remediation=record.provider_remediation,
        log_tail=record.log_tail,
        provider_label=friendly_provider_label(record.provider_instance_name or None),
        request=_request_summary(record.request),
        retry_unavailable_reason=_retry_unavailable_reason(
            record.request.cloud_account, available_cloud_account_options(get_state().connection_store)
        ),
        account_id=record.request.account_id,
        is_first_workspace=is_first_workspace_of_owner(
            _owner_active_workspaces(record.request.account_id or LOCAL_PROFILE_USER_ID),
            attempt_agent_id=record.agent_id,
            attempt_provider_instance_name=record.provider_instance_name,
            attempt_host_name=record.request.host_name,
        ),
    )
    return _json_response(CreateAttemptDetailResponse(kind="record", record=record_detail))


def _done_workspace_agent_id(create_attempt_id: str) -> AgentId | None:
    """The agent id of a finished attempt's workspace: from the live thread, else its DONE record; None until then."""
    agent_creator = get_state().agent_creator
    try:
        parsed_id = CreateAttemptId(create_attempt_id)
    except InvalidRandomIdError:
        return None
    info = agent_creator.get_create_attempt_info(parsed_id) if agent_creator is not None else None
    if info is not None and info.status is AgentCreateAttemptStatus.DONE and info.agent_id is not None:
        return info.agent_id
    record = _read_pending_record(create_attempt_id)
    if record is not None and record.state is PendingCreateAttemptState.DONE and record.agent_id:
        return AgentId(record.agent_id)
    return None


def _is_attempt_in_flight(create_attempt_id: str) -> bool:
    """Whether the attempt is still being built by this app: live, and neither done nor failed."""
    agent_creator = get_state().agent_creator
    try:
        parsed_id = CreateAttemptId(create_attempt_id)
    except InvalidRandomIdError:
        return False
    info = agent_creator.get_create_attempt_info(parsed_id) if agent_creator is not None else None
    return info is not None and info.status not in (AgentCreateAttemptStatus.DONE, AgentCreateAttemptStatus.FAILED)


def _handle_seed_welcome_chat(create_attempt_id: str) -> Response:
    """Seed the attempt's workspace with its welcome chat.

    The request takes no body; the seed is the same for every workspace. While the attempt is
    still being built the seed is owed and runs the moment the attempt finishes, whether or not
    the page is still open: 202. Once the attempt is done the workspace is seeded now, or the
    seed already under way is waited on: 200 with the chat's id, or 502 with the script's own
    words when the workspace refused or could not be reached. 409 for an attempt that is neither
    (failed, gone, or unknown).
    """
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    seeder = get_state().welcome_chat_seeder
    if seeder is None:
        return make_json_error_response("This app does not seed welcome chats", 503)
    workspace_agent_id = _done_workspace_agent_id(create_attempt_id)
    if workspace_agent_id is None:
        if not _is_attempt_in_flight(create_attempt_id):
            return make_json_error_response("The attempt has no workspace to seed", 409)
        seeder.owe(CreateAttemptId(create_attempt_id))
        return _json_response(WelcomeChatResponse(chat_id=""), status=202)
    # The hand-off into the new workspace is timed from this line.
    logger.debug(
        "Received the creating page's welcome chat request for finished create attempt {} (workspace {})",
        create_attempt_id,
        workspace_agent_id,
    )
    outcome = seeder.seed(CreateAttemptId(create_attempt_id), workspace_agent_id)
    if outcome.is_refused_as_too_new:
        return make_newer_workspace_response()
    if not outcome.is_seeded:
        return make_json_error_response(
            "Couldn't open the welcome chat in the workspace.", 502, detail=outcome.failure_detail
        )
    return _json_response(WelcomeChatResponse(chat_id=outcome.chat_id))


def _handle_welcome_chat_landing(create_attempt_id: str) -> Response:
    """Log how the cover over the attempt's new workspace came to lift; a landing without the chat is a warning."""
    if not is_ui_request_authenticated():
        return _unauthenticated_response()
    try:
        parsed_id = CreateAttemptId(create_attempt_id)
    except InvalidRandomIdError:
        return make_json_error_response("Not a create attempt id", 400)
    try:
        body = WelcomeChatLandingRequest.model_validate(request.get_json(silent=True, force=True))
    except ValidationError as e:
        logger.debug("Rejected a malformed welcome-chat landing body: {}", e)
        return make_json_error_response("Invalid JSON body", 400)
    match body.landing:
        case WelcomeChatLanding.ON_SCREEN:
            logger.debug(
                "Landed in the new workspace of create attempt {} with its welcome chat on screen after {} ms",
                parsed_id,
                body.waited_ms,
            )
        case WelcomeChatLanding.PROVIDER_CHOOSER_ON_SCREEN:
            logger.debug(
                "Landed in the new workspace of create attempt {} with its provider chooser on screen after {} ms",
                parsed_id,
                body.waited_ms,
            )
        case WelcomeChatLanding.SEED_FAILED | WelcomeChatLanding.NO_CHAT_REPORT | WelcomeChatLanding.TIMED_OUT:
            logger.warning(
                "Landed in the new workspace of create attempt {} without seeing its welcome chat on screen ({}) after {} ms",
                parsed_id,
                body.landing,
                body.waited_ms,
            )
        case _ as unreachable:
            assert_never(unreachable)
    return Response(status=204)


def register_create_routes(blueprint: Blueprint) -> None:
    """Register this area's /ui/api routes on the shared /ui blueprint."""
    blueprint.add_url_rule(
        "/api/create/attempts/<create_attempt_id>/welcome-chat",
        view_func=_handle_seed_welcome_chat,
        methods=["POST"],
    )
    blueprint.add_url_rule(
        "/api/create/attempts/<create_attempt_id>/welcome-chat/landing",
        view_func=_handle_welcome_chat_landing,
        methods=["POST"],
    )
    blueprint.add_url_rule("/api/create/form-defaults", view_func=_handle_create_form_defaults)
    blueprint.add_url_rule("/api/create/landing-extras", view_func=_handle_landing_extras)
    blueprint.add_url_rule(
        "/api/create/attempts/<create_attempt_id>",
        view_func=_handle_create_attempt_detail,
        endpoint="ui_create_attempt_detail",
    )
